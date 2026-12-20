"""Conversation facade: every turn runs through the LangGraph engine.

``/chat`` calls ``run_conversation_turn``; ``ChatService.process_message`` delegates here too.
``ChatService`` provides the session, capability check, draft store and helper services.
(The legacy non-graph conversation path and its ``GRAPH_ORCHESTRATION_ENABLED`` flag were
removed on.)
"""

from __future__ import annotations

import json
import logging
import secrets
import time
from typing import Any

from menu_agent.domain.access import ActorContext
from menu_agent.services.chat_service import ChatService

from ..conversation import escalation
from ..conversation.builder import build_graph
from ..conversation.state import GraphDeps, actor_to_dict
from ..domain import preference_terms
from ..domain.state import OrderDraft
from ..integrations.search.catalogue_search import searching_as
from ..observability.run_trace import RunTraceRecorder, trace_root, turn_record
from ..prompts import group_choice, menu_choice, understanding
from ..services import sales_manager_sign_in
from ..services.customer_session import (
    SALES_MANAGER_EMAIL,
    SALES_MANAGER_ID,
    SALES_MANAGER_NAME,
)

logger = logging.getLogger(__name__)
PROMPT_IDS = {prompt.name: prompt.id for prompt in (understanding.PROMPT, group_choice.PROMPT, menu_choice.PROMPT)}


class GraphConversationEngine:
    def __init__(self, chat_service: ChatService) -> None:
        self.chat = chat_service
        self.deps = GraphDeps.from_chat_service(
            chat_service, getattr(chat_service, "_understanding_model", None)
        )
        self.graph = build_graph(self.deps)
        self.last_trace: list[dict[str, Any]] = []
        self.last_model_calls = 0
        self.last_turn_metadata: dict[str, Any] = {}

    def process_message(
        self,
        session_id: str,
        message: str,
        actor: ActorContext | None = None,
        session_capability: str | None = None,
        channel: dict[str, Any] | None = None,
        cso_edit: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """``cso_edit``: a CSO's edit of one order detail, read instead of the message."""
        current_actor = self.deps.sessions.authorize(session_id, actor, session_capability)
        legacy = self.deps.sessions.load(session_id)
        # Catering words the customer used (halal, vegetarian, lunch, ...) rank menus and dishes later,
        # with or without the vector service.
        legacy["recommendation_terms"] = preference_terms.updated_terms(legacy.get("recommendation_terms"), message)
        started = time.perf_counter()
        stage_before = legacy.get("stage")
        latest: dict[str, Any] = {"trace": []}
        try:
            # stream (not invoke) so a failing turn still leaves the nodes visited so far; recommendations
            # search the menus of this actor's scope (public or private)
            # a Sales Manager signed in on the order UI  is kept on the order,
            # for the hand-off email ("Ordered by") and the saved session; nobody signs in inside the chat
            if current_actor.is_verified_sales_manager:
                legacy[SALES_MANAGER_ID], legacy[SALES_MANAGER_NAME] = current_actor.actor_id, current_actor.name
            current_actor = _opening_sign_in(current_actor, legacy, message, channel)
            escalation.cso_marks(legacy, channel)  # a CSO's turn of the order is recorded on it
            with searching_as(current_actor):
                for latest in self.graph.stream(
                    {
                        "session_id": session_id,
                        "actor": actor_to_dict(current_actor),
                        "channel": dict(channel or {}),
                        "message": message,
                        "messages": [{"role": "customer", "text": message}],
                        "state_json_before": json.dumps(legacy, default=str, sort_keys=True),
                        "order": OrderDraft.from_legacy(legacy),
                        "trace": [],
                        **({"cso_edit": dict(cso_edit)} if cso_edit else {}),
                    },
                    stream_mode="values",
                ):
                    pass
            if "response" not in latest:
                raise RuntimeError("graph finished without a response")
        except Exception as error:
            self._record_run(session_id, latest.get("trace") or [], None, stage_before, None, type(error).__name__)
            raise
        result = latest
        after = result["order"].to_legacy()
        # why this WhatsApp turn calls a CSO in (allergy/halal, stuck, refused answers), or none
        invite = escalation.invite_for_turn(after, result, stage_before)
        if invite:
            result["response"]["cso_invite"] = invite
        self.deps.sessions.write_back(session_id, after)
        self.last_trace = result["trace"]
        self.last_model_calls = result.get("model_calls", 0)
        self.last_turn_metadata = turn_metadata(result, (time.perf_counter() - started) * 1000)
        logger.info("graph_turn %s", json.dumps(self.last_turn_metadata, sort_keys=True))
        self._record_run(session_id, result["trace"], self.last_turn_metadata, stage_before,
                         result["order"].stage, None)
        return result["response"]

    def _record_run(self, session_id, trace, metadata, stage_before, stage_after, error) -> None:
        """Runtime Mermaid/JSON trace; never breaks the customer turn."""
        root = trace_root(getattr(self.chat, "_trace_root", None))
        if root is None:
            return
        try:
            RunTraceRecorder(root).record(
                session_id, lambda n: turn_record(n, trace, metadata, stage_before, stage_after, error))
        except OSError as failure:
            logger.warning("run_trace_failed category=%s", type(failure).__name__)


_ACTION_NODES = {
    "collect_missing", "answer_question", "catalogue_selection",
    "edit_order", "review_order", "confirmation_guard",
}


def _route(nodes: list[str | None]) -> str:
    """The policy router's decision: the node that ran right after ``invalidate_dependents``."""
    if "invalidate_dependents" in nodes:
        index = nodes.index("invalidate_dependents") + 1
        if index < len(nodes) and nodes[index] not in {"persist_turn", "respond"}:
            return str(nodes[index])
    return next((n for n in nodes if n in _ACTION_NODES), "respond")


def turn_metadata(result: dict[str, Any], latency_ms: float) -> dict[str, Any]:
    """Safe per-turn observability record: no message text, values or PII."""
    nodes = [entry.get("node") for entry in result["trace"]]
    validation = result.get("proposal_validation") or {}
    error = result.get("catalogue_error")
    status = result.get("proposal_status")
    if not error and status not in (None, "ok", "not_called"):
        error = f"model_{status}"
    return {
        "correlation_id": secrets.token_hex(8),
        "route": _route(nodes),
        "nodes": nodes,
        "model_calls": result.get("model_calls", 0),
        "model_attempts": result.get("model_attempts", 0),
        "model_status": status,
        "prompt_version": result.get("prompt_version"),
        "prompts": PROMPT_IDS,  # every prompt version in effect for this turn
        "model_latency_ms": result.get("model_latency_ms", 0.0),
        "model_tokens": result.get("model_tokens") or {},
        "model_contract": result.get("model_contract") or {},
        "latency_ms": round(latency_ms, 2),
        "proposal_validation": {
            key: validation.get(key) for key in ("used", "intent", "accepted", "rejected", "negated", "clarifications")
        },
        "final_action": result["response"].get("order_persistence"),
        "error_category": error,
    }


def configure_understanding_model(chat_service: ChatService, model: Any) -> None:
    """Attach the structured understanding model used by the graph path only."""
    chat_service._understanding_model = model
    if getattr(chat_service, "_graph_engine", None) is not None:
        chat_service._graph_engine = None  # rebuild with the new model on next turn


def graph_engine_for(chat_service: ChatService) -> GraphConversationEngine:
    engine = getattr(chat_service, "_graph_engine", None)
    if engine is None:
        engine = GraphConversationEngine(chat_service)
        chat_service._graph_engine = engine
    return engine


def _opening_sign_in(actor: ActorContext, legacy: dict[str, Any], message: str,
                     channel: dict[str, Any] | None) -> ActorContext:
    """the order UI's opening line, on the web only (no ``channel``).

    Before the order starts, the line signs in a listed Sales Manager, or starts the order as a customer; the
    ``identify_customer`` node answers it, so the line never fills the order. Later turns of a conversation the
    line signed in run as that Sales Manager (private menus). The session owner check stays with the caller's
    own actor; the headers still come first.
    """
    if channel:
        return actor
    line = sales_manager_sign_in.opening_line(message)
    if line and sales_manager_sign_in.not_started(legacy):
        signed = sales_manager_sign_in.listed(*line)
        if actor.is_verified_sales_manager:
            # the headers give the order UI's user number, not an email; the line's email
            # (written by the order UI for its signed-in user) is what the booking system assigns the order by
            legacy[SALES_MANAGER_EMAIL] = line[1]
            legacy[sales_manager_sign_in.OPENING_LINE] = "signed_in"
        elif signed:
            name, email = signed
            legacy[SALES_MANAGER_ID], legacy[SALES_MANAGER_NAME] = email, name
            legacy[sales_manager_sign_in.SIGNED_IN_BY_LINE] = True
            legacy[sales_manager_sign_in.OPENING_LINE] = "signed_in"
        else:
            legacy[sales_manager_sign_in.OPENING_LINE] = "customer"
    if (not actor.is_verified_sales_manager and legacy.get(sales_manager_sign_in.SIGNED_IN_BY_LINE)
            and legacy.get(SALES_MANAGER_ID)):
        return ActorContext.verified_sales_manager(str(legacy[SALES_MANAGER_ID]), name=legacy.get(SALES_MANAGER_NAME))
    return actor


def run_conversation_turn(
    chat_service: Any,
    session_id: str,
    message: str,
    *,
    actor: ActorContext | None = None,
    session_capability: str | None = None,
    channel: dict[str, Any] | None = None,
    cso_edit: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """``channel``: {"channel": "WHATSAPP", "channel_user_hash": ...}; the web chat sends none.
    ``cso_edit``:, a CSO's edit of one order detail."""
    return graph_engine_for(chat_service).process_message(
        session_id, message, actor=actor, session_capability=session_capability, channel=channel,
        cso_edit=cso_edit,
    )
