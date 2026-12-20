"""Session ownership, draft load/save, and the optional Fabric checkpoint for the graph.

Backed by the session service (``ChatService``): sessions, capability checks and the
draft store are shared by every channel.
"""

from __future__ import annotations

import inspect
import json
from typing import Any

from menu_agent.domain.access import ActorContext
from menu_agent.integrations.fabric.connection import (
    FabricConnectionError,
    safe_error_category,
)
from menu_agent.services.chat_service import ChatService


class SessionStoreAdapter:
    def __init__(self, chat_service: ChatService) -> None:
        self._chat = chat_service

    def authorize(
        self, session_id: str, actor: ActorContext | None, capability: str | None
    ) -> ActorContext:
        return self._chat.authorize_turn(session_id, actor, capability)

    def load(self, session_id: str) -> dict[str, Any]:
        return self._chat._session(session_id)

    def write_back(self, session_id: str, new_state: dict[str, Any]) -> None:
        state = self._chat._session(session_id)
        state.clear()
        state.update(new_state)

    def recovery_status(self, session_id: str) -> str | None:
        return self._chat.session_recovery_status.pop(session_id, None)

    def save_draft(
        self, session_id: str, message: str, state: dict[str, Any], before: str
    ) -> None:
        if self._chat.draft_store is None:
            return
        changed = before != json.dumps(state, default=str, sort_keys=True)
        self._chat.draft_store.save(
            session_id,
            message,
            state,
            "complete" if state.get("stage") == "complete" else "incomplete",
            record_event=changed,
        )

    def checkpoint(
        self, session_id: str, state: dict[str, Any], message: str, reply: str,
        context: dict[str, Any] | None = None,
    ) -> tuple[str, str | None]:
        """Fabric checkpoint only when a store was injected (never constructed here).

        ``context`` (channel, customer, actor) goes only to a store that takes it.
        A handed-off session is not changed any more: ``locked``.
        """
        if not self._chat.fabric_draft_persistence_enabled:
            return "disabled", None
        if self._chat.fabric_store is None:
            return "not_wired_in_graph_path", None
        store = self._chat.fabric_store
        extra = {"context": context} if context and _takes_context(store) else {}
        try:
            state["fabric_draft_id"] = store.save_checkpoint(session_id, state, message, reply, **extra)
            return "saved", None
        except PermissionError:
            return "locked", None
        except FabricConnectionError as error:
            return "failed", safe_error_category(error)


def _takes_context(store: Any) -> bool:
    try:
        return "context" in inspect.signature(store.save_checkpoint).parameters
    except (TypeError, ValueError):
        return False
