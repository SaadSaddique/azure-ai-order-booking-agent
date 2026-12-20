"""Session service: conversation sessions, ownership and draft recovery, shared by every channel.

Holds the per-session order state, binds each session to an actor and a server-issued
capability, restores saved drafts safely, and provides a per-session lock for confirmation.
It also carries the services the conversation graph is wired with (menu catalogue,
recommendations, submission coordinator). All conversation logic lives in
``menu_agent``; ``process_message`` hands every turn to the LangGraph engine.
(Reduced to the session role on.)
"""

from __future__ import annotations

import hmac
import logging
import os
import secrets
import threading
import time
from collections.abc import Callable
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from typing import Any, ClassVar

from ..domain.access import ActorContext, SessionAccessError
from ..integrations.storage.draft_store import (
    DraftCorruptError,
    DraftStore,
    DraftStoreError,
)
from .menu_service import MenuService
from .submission import (
    LocalSubmissionStateStore,
    SubmissionCoordinator,
    SubmissionReconciler,
    SubmissionWriter,
    legacy_writer_adapter,
)


class ChatService:
    # Every stage a saved draft may be in (a draft in any other stage is refused as corrupt).
    STAGES: ClassVar[tuple[str, ...]] = (
        "order_type", "contact_type", "customer_name", "customer_email",
        "occasion", "event_date", "packs_count", "eating_time", "budget_per_pax",
        "billing_attention", "billing_phone", "billing_address", "billing_postal_code",
        "delivery_date", "delivery_time_from", "delivery_type",
        "delivery_address", "delivery_postal_code", "delivery_attention",
        "delivery_phone", "lift_available", "special_instruction", "menu_group", "menu", "dish", "addon", "complete",
    )

    def __init__(
        self,
        menu_service: MenuService,
        draft_store: DraftStore | None = None,
        fabric_store: Any | None = None,
        order_writer: Callable[..., int] | None = None,
        submission_store: LocalSubmissionStateStore | None = None,
        submission_writer: SubmissionWriter | None = None,
        submission_reconciler: SubmissionReconciler | None = None,
        submission_clock: Callable[[], float] | None = None,
    ) -> None:
        # Services the conversation graph is wired with (see GraphDeps.from_chat_service).
        self.menu_service = menu_service
        # The submission coordinator only ever uses an explicitly injected store and writer:
        # an injected order_writer is adapted, the production writer is never imported here.
        self.submission_coordinator = SubmissionCoordinator(
            submission_store,
            submission_writer
            or (legacy_writer_adapter(order_writer) if order_writer is not None else None),
            reconciler=submission_reconciler,
            **({"clock": submission_clock} if submission_clock is not None else {}),
        )
        # Draft persistence: local draft store, optional Fabric/SQLite checkpoint store.
        self.draft_store = draft_store
        self.fabric_store = fabric_store
        # Customer IDs and resuming: set by app.py in local SQLite mode; None = off.
        self.customer_store = None
        configured_persistence = os.getenv("FABRIC_DRAFT_PERSISTENCE_ENABLED")
        self.fabric_draft_persistence_enabled = (
            configured_persistence is not None
            and configured_persistence.strip().lower() == "true"
        )
        # Sessions.
        self.sessions: dict[str, dict[str, Any]] = {}
        self.session_owners: dict[str, ActorContext] = {}
        self.session_capabilities: dict[str, str] = {}
        self.session_last_seen: dict[str, float] = {}
        self.session_recovery_status: dict[str, str] = {}
        self.confirmation_locks: dict[str, threading.Lock] = {}
        self.session_ttl_seconds = 24 * 60 * 60

    # ------------------------------------------------------------------ lifecycle

    def cleanup_expired_sessions(self) -> None:
        now = time.monotonic()
        expired = [
            session_id
            for session_id, last_seen in self.session_last_seen.items()
            if now - last_seen > self.session_ttl_seconds
        ]
        for session_id in expired:
            self.sessions.pop(session_id, None)
            self.session_owners.pop(session_id, None)
            self.session_capabilities.pop(session_id, None)
            self.session_last_seen.pop(session_id, None)
            self.session_recovery_status.pop(session_id, None)
            self.confirmation_locks.pop(session_id, None)

    def active_session_ids(self, actor: ActorContext) -> list[str]:
        """Return active sessions owned by the actor, newest first."""
        self.cleanup_expired_sessions()
        return [
            session_id
            for session_id, _ in sorted(
                self.session_last_seen.items(),
                key=lambda item: item[1],
                reverse=True,
            )
            if self.session_owners.get(session_id) == actor
        ]

    def confirmation_lock(self, session_id: str) -> threading.Lock:
        """One lock per session: a confirmation can never run twice at the same time."""
        return self.confirmation_locks.setdefault(session_id, threading.Lock())

    # ------------------------------------------------------------------ access

    def prepare_session(
        self,
        session_id: str,
        actor: ActorContext,
        capability: str | None = None,
        new_capability: str | None = None,
    ) -> str:
        """Bind an HTTP session to an actor and a server-issued capability.

        ``new_capability``: the key to issue if the session is new, chosen by trusted server
        code (the WhatsApp channel); otherwise a random one."""
        self.cleanup_expired_sessions()
        owner = self.session_owners.get(session_id)
        if owner is not None:
            expected = self.session_capabilities.get(session_id)
            if owner != actor or not expected or not capability or not hmac.compare_digest(expected, capability):
                raise SessionAccessError("Conversation session is not owned by this actor.")
            self.session_last_seen[session_id] = time.monotonic()
            return expected

        if self.draft_store is None:
            issued = new_capability or secrets.token_urlsafe(32)
            self.session_owners[session_id] = actor
            self.session_capabilities[session_id] = issued
            self.session_last_seen[session_id] = time.monotonic()
            return issued

        try:
            access_record = self.draft_store.get_session_access(session_id)
            draft_exists = self.draft_store.has_draft(session_id)
        except DraftStoreError as exc:
            raise RuntimeError("Session recovery storage is unavailable.") from exc

        if access_record is not None:
            try:
                self.draft_store.verify_session_access(
                    access_record, capability, actor
                )
                saved = self._newest_saved_state(session_id, self.draft_store.load(session_id))
                restored = self._restore_state(saved)
            except DraftCorruptError as exc:
                raise SessionAccessError(
                    "Conversation session could not be safely resumed."
                ) from exc
            except DraftStoreError as exc:
                raise SessionAccessError(
                    "Conversation session could not be resumed."
                ) from exc
            self.sessions[session_id] = restored
            self.session_owners[session_id] = actor
            self.session_capabilities[session_id] = capability
            self.session_last_seen[session_id] = time.monotonic()
            self.session_recovery_status[session_id] = (
                "restored" if saved is not None else "new"
            )
            return capability

        if draft_exists:
            # Drafts without a stored access record have no durable proof of possession.
            # Never bind them to a newly presented capability automatically.
            raise SessionAccessError("Conversation session could not be resumed.")

        issued = new_capability or secrets.token_urlsafe(32)
        try:
            created = self.draft_store.create_session_access(
                session_id,
                issued,
                actor,
                ttl_seconds=self.session_ttl_seconds,
            )
        except DraftStoreError as exc:
            raise RuntimeError("Session recovery storage is unavailable.") from exc
        if not created:
            raise SessionAccessError("Conversation session could not be resumed.")
        self.session_owners[session_id] = actor
        self.session_capabilities[session_id] = issued
        self.session_last_seen[session_id] = time.monotonic()
        # a server without the local copy (a new or rebuilt server) continues the conversation from its
        # durable session row; only for a key chosen by trusted server code (WhatsApp), which proves the owner.
        durable = self._durable_state(session_id) if new_capability else None
        self.sessions[session_id] = self._restore_state(durable) if durable else self._new_state()
        self.session_recovery_status[session_id] = "restored" if durable else "new"
        return issued

    def authorize_turn(
        self,
        session_id: str,
        actor: ActorContext | None = None,
        session_capability: str | None = None,
    ) -> ActorContext:
        """Check that the caller may continue this session; returns the acting actor."""
        self.cleanup_expired_sessions()
        current_actor = actor or ActorContext.anonymous_customer()
        if actor is not None:
            if session_capability is None:
                raise SessionAccessError("A server-issued session capability is required.")
            expected = self.session_capabilities.get(session_id)
            owner = self.session_owners.get(session_id)
            if (
                owner != current_actor
                or not expected
                or not hmac.compare_digest(expected, session_capability)
            ):
                raise SessionAccessError("Conversation session is not owned by this actor.")
        else:
            self._authorize_in_process(session_id, current_actor)
        return current_actor

    def _authorize_in_process(self, session_id: str, actor: ActorContext) -> None:
        """Callers without an HTTP capability (in-process use and tests): no takeover, no silent recovery."""
        self.cleanup_expired_sessions()
        owner = self.session_owners.get(session_id)
        if owner is not None and owner != actor:
            raise SessionAccessError("Conversation session is not owned by this actor.")
        if (
            self.draft_store is not None
            and session_id not in self.sessions
            and self.draft_store.has_draft(session_id)
        ):
            raise SessionAccessError("Session recovery must be authorized first.")
        self.session_owners.setdefault(session_id, actor)
        self.session_last_seen[session_id] = time.monotonic()

    # ------------------------------------------------------------------ state

    def _new_state(self) -> dict[str, Any]:
        return {
            "stage": "order_type", "order_type": None, "contact_type": None,
            "customer_name": None, "customer_email": None, "billing_attention": None,
            "billing_phone": None, "billing_address": None, "billing_postal_code": None,
            "occasion": None, "event_date": None, "packs_count": None,
            "eating_time": None, "budget_per_pax": None, "delivery_date": None, "delivery_time_from": None,
            "delivery_type": None, "delivery_address": None, "delivery_postal_code": None,
            "delivery_attention": None, "delivery_phone": None, "lift_available": None,
            "parking_available": None, "setup_required": None, "special_instruction": None,
            "menu_group": None, "menu_group_record": None, "menu": None, "menu_record": None,
            "dishes": [], "addons": [], "missing_fields": [],
            "skipped_fields": [], "addon_review_requests": [],
            "catalogue_reconfirmation_required": False,
            "recommendation_terms": [], "menu_recommendations": [],
            "recommendation_status": None, "recommendation_query": None,
            "recommendation_seen": [],
        }

    # the session row in the customer store (Fabric's stg_menu_agent_session in Fabric
    # mode) is the conversation's source of truth; the local draft file is a working copy. A local copy older than
    # the row (another server or process carried the conversation on) gives way to it. A local copy clearly newer
    # (the row's write failed) is kept.
    LOCAL_AHEAD = timedelta(seconds=2)

    def _durable_row(self, session_id: str) -> dict[str, Any] | None:
        store = self.customer_store
        load = getattr(store, "load_session", None)
        if load is None:
            return None
        try:
            row = load(session_id)
        except Exception as error:  # noqa: BLE001 - the local copy still serves; logged for the operator
            logging.getLogger(__name__).warning("Durable session read failed: %s", type(error).__name__)
            return None
        state = (row or {}).get("state_json")
        return row if isinstance(state, dict) and state.get("stage") in self.STAGES else None

    def _durable_state(self, session_id: str) -> dict[str, Any] | None:
        row = self._durable_row(session_id)
        return row["state_json"] if row else None

    def _newest_saved_state(self, session_id: str, local: dict[str, Any] | None) -> dict[str, Any] | None:
        row = self._durable_row(session_id)
        if row is None:
            return local
        if local is None or self.draft_store is None:
            return row["state_json"]
        local_time = _moment(self.draft_store.updated_at(session_id))
        durable_time = _moment(row.get("updated_at"))
        if local_time and durable_time and local_time - durable_time > self.LOCAL_AHEAD:
            return local
        return row["state_json"]

    def _restore_state(self, saved: dict[str, Any] | None) -> dict[str, Any]:
        if saved is None:
            return self._new_state()
        if saved.get("stage") not in self.STAGES:
            raise DraftCorruptError("Saved draft stage is not supported.")
        state = self._new_state()
        state.update(deepcopy(saved))
        return state

    def _session(self, session_id: str) -> dict[str, Any]:
        """The live state of a session (created on first use; saved drafts need ``prepare_session``)."""
        self.cleanup_expired_sessions()
        if (
            self.draft_store is not None
            and session_id not in self.sessions
            and self.draft_store.has_draft(session_id)
        ):
            raise SessionAccessError("Session recovery must be authorized first.")
        self.session_owners.setdefault(
            session_id, ActorContext.anonymous_customer()
        )
        self.session_last_seen[session_id] = time.monotonic()
        return self.sessions.setdefault(session_id, self._new_state())

    # ------------------------------------------------------------------ conversation

    def process_message(
        self,
        session_id: str,
        message: str,
        actor: ActorContext | None = None,
        session_capability: str | None = None,
    ) -> dict[str, Any]:
        """One customer turn. LangGraph is the only conversation path (``menu_agent``)."""
        from menu_agent.api.facade import (
            graph_engine_for,  # local: menu_agent imports this module
        )

        return graph_engine_for(self).process_message(
            session_id, message, actor=actor, session_capability=session_capability
        )


def _moment(value: Any) -> datetime | None:
    """ISO text (with or without zone; UTC when none) -> an aware datetime, or None."""
    if not value:
        return None
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)
