"""Typed LangGraph state and the dependencies nodes may use."""

from __future__ import annotations

import operator
from dataclasses import dataclass
from typing import Annotated, Any, TypedDict

from menu_agent.domain.access import ActorContext
from menu_agent.services.chat_service import ChatService

from ..api.session_store import SessionStoreAdapter
from ..domain.state import OrderDraft
from ..integrations.llm.understanding_model import UnderstandingModel
from ..services.catalogue_access import CatalogueAdapter
from ..services.confirmation import ConfirmationService


class GraphState(TypedDict, total=False):
    # session metadata (no capability, no PII)
    session_id: str
    actor: dict[str, Any]
    # channel of this turn: {"channel": WEB | WHATSAPP | ..., "channel_user_hash": hashed number}
    channel: dict[str, Any]
    state_json_before: str
    # bounded conversation context: the current customer turn only
    messages: list[dict[str, str]]
    message: str
    # internal order state (typed) and the pre-turn snapshot
    order: OrderDraft
    order_before: OrderDraft
    asked_field: str | None
    # understanding and validation (model output is only ever a proposal here)
    interpretation: dict[str, Any]
    outcomes: list[dict[str, Any]]
    applied_fields: list[str]
    corrections: list[str]
    invalidated_fields: list[str]
    collection_note: str  # the collection time, set only after the date was asked
    validation_rejected: bool
    # why this turn calls a CSO into the WhatsApp chat (allergy / halal from the dietary rules);
    # only on turns whose channel carries "cso": True (the WhatsApp webhook, MENU_AGENT_CSO_HANDOFF on)
    cso_invite: str
    # a CSO's edit of one order detail ({"field", "value"}), read instead of the model so it goes
    # through the same validation, dependencies and catalogue checks as a customer's correction
    cso_edit: dict[str, Any]
    # routing and results
    action: str
    reply_parts: list[str]
    review_version: str | None
    submission_status: str | None
    catalogue_snapshot: dict[str, Any]
    catalogue_error: str | None
    order_persistence: str
    confirmation_diagnostic: dict[str, str] | None
    fabric_persistence: str
    fabric_persistence_error: str | None
    model_calls: int
    # structured understanding
    context: dict[str, Any]
    model_eligible: bool
    proposal: dict[str, Any] | None
    proposal_status: str
    model_attempts: int
    model_latency_ms: float
    model_tokens: dict[str, int | None]
    model_contract: dict[str, Any]  # {"corrections": n, "problems": [codes]}
    prompt_version: str | None
    proposal_validation: dict[str, Any]
    # per-turn catalogue request and the approved records loaded for it
    # ({"request": CatalogueRequest, "view": {groups, group, menus, menu, dishes}});
    # never persisted.
    catalogue_request: dict[str, Any]
    response: dict[str, Any]
    # identify_customer answered the turn itself (a privacy refusal or "continue or new?");
    # customers_on: the customer store is wired; new_conversation: the customer link to carry into a
    # fresh conversation after "start a new order" (the channel opens it)
    customer_handled: bool
    customers_on: bool
    new_conversation: dict[str, Any]
    # this WhatsApp turn is for exploring the menus (routed to the explore node), and the
    # list and buttons that node chose (the response shows them instead of the order step's)
    exploring: bool
    explore_view: dict[str, Any]
    # "My orders" as a WhatsApp list (the response's ui for this turn)
    orders_view: dict[str, Any]
    buttons: list[str]  # this turn's own buttons (which address, switch orders)
    # safe trace: node names and decisions only
    trace: Annotated[list[dict[str, Any]], operator.add]


@dataclass
class GraphDeps:
    """What the graph may use: sessions, the catalogue, confirmation and the model. Nothing else."""

    sessions: SessionStoreAdapter
    catalogue: CatalogueAdapter
    submission: ConfirmationService
    understanding: UnderstandingModel | None = None
    # customer IDs and resuming (SqliteCustomerSessionStore); None switches the feature off
    customers: Any = None
    # booking hand-off email (integrations.booking_handoff.BookingHandoff); None: no email, no status shown
    handoff: Any = None
    # the address lookup (integrations.onemap.OneMap); None: addresses are typed as before
    addresses: Any = None

    @classmethod
    def from_chat_service(
        cls, chat: ChatService, understanding: UnderstandingModel | None = None
    ) -> GraphDeps:
        """Wire the graph to the services held by the session service (``ChatService``)."""
        return cls(
            sessions=SessionStoreAdapter(chat),
            catalogue=CatalogueAdapter(chat.menu_service),
            submission=ConfirmationService(chat.menu_service, chat.submission_coordinator,
                                           chat.confirmation_lock, handoff=getattr(chat, "booking_handoff", None)),
            understanding=understanding,
            customers=getattr(chat, "customer_store", None),
            handoff=getattr(chat, "booking_handoff", None),
            addresses=getattr(chat, "address_lookup", None),
        )


def actor_to_dict(actor: ActorContext) -> dict[str, Any]:
    return {"actor_id": actor.actor_id, "role": actor.role, "authenticated": actor.authenticated,
            "name": actor.name}


def actor_from_state(state: GraphState) -> ActorContext:
    return ActorContext(**state["actor"])
