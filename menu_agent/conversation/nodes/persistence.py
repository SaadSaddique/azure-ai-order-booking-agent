"""Persist the turn: local draft (as legacy) and an injected Fabric checkpoint only.

Also appends the bounded, redacted conversation history used as model context.
"""

from __future__ import annotations

import logging
import sqlite3

from ...domain.context import PERSONAL_FIELDS, append_history, mask_sensitive
from ...domain.state import OrderDraft
from ...presentation import replies
from ...presentation.copy import customer_safe
from ...presentation.replies import join_parts
from ...services.customer_session import (
    CUSTOMER_CODE,
    CUSTOMER_ID,
    by_number,
    session_context,
)
from ..state import GraphDeps, GraphState

logger = logging.getLogger(__name__)


def _mask_known_personal_values(text: str, draft: dict) -> str:
    for field in PERSONAL_FIELDS:
        value = draft.get(field)
        if isinstance(value, str) and len(value.strip()) >= 3:
            text = text.replace(value, "[provided]")
    return text


def _customer_turn(state: GraphState, deps: GraphDeps, draft: dict, parts: list[str]) -> bool:
    """a WhatsApp number's customer, made with its first order, and their name kept up to
    date. no customer is made on the web or on phone-only calls, and no ID is ever shown.
    Returns whether the order was confirmed this turn."""
    store = deps.customers
    confirmed = (draft.get("order_status") == "CONFIRMED"
                 and state["order_before"].extra.get("order_status") != "CONFIRMED")
    try:
        if not draft.get(CUSTOMER_CODE) and draft.get("order_type") and by_number(state.get("channel")):
            # the number's customer (made now, with its first order); nothing is shown
            customer = store.customer_for_phone(state["channel"]["channel_user_hash"], create=True,
                                                customer_name=draft.get("customer_name"))
            if customer is not None:
                draft[CUSTOMER_ID], draft[CUSTOMER_CODE] = customer["customer_id"], customer["customer_code"]
        elif draft.get(CUSTOMER_ID) and draft.get("customer_name") \
                and draft.get("customer_name") != state["order_before"].to_legacy().get("customer_name"):
            # any change, a first answer or a correction ("Updated customer name")
            store.update_customer(draft[CUSTOMER_ID], customer_name=draft.get("customer_name"))
    except sqlite3.Error as error:  # the order goes on without an ID; the next turn tries again
        logger.warning("customer_not_saved category=%s", type(error).__name__)
    if confirmed:
        parts.append(replies.confirmed_total(draft))  # the estimate again
    return confirmed


def persist_turn(state: GraphState, deps: GraphDeps) -> dict:
    draft = state["order"].to_legacy()
    draft["catalogue_stage"] = draft.get("stage")
    if state.get("review_version"):
        draft["review_version"] = state["review_version"]
    parts = list(state.get("reply_parts") or [])
    customers = deps.customers if deps is not None else None
    confirmed = _customer_turn(state, deps, draft, parts) if customers is not None else False
    reply = customer_safe(join_parts(parts))
    append_history(
        draft,
        _mask_known_personal_values(state["message"], draft),
        _mask_known_personal_values(reply, draft),
    )
    deps.sessions.save_draft(state["session_id"], state["message"], draft, state["state_json_before"])
    context = {"context": session_context(state, draft)} if customers is not None else {}
    status, error = deps.sessions.checkpoint(state["session_id"], draft, mask_sensitive(state["message"]), reply,
                                            **context)
    if confirmed and status == "saved":
        try:
            customers.mark_handed_off(state["session_id"])  # no changes after handoff
        except sqlite3.Error as error_:
            logger.warning("handoff_not_marked category=%s", type(error_).__name__)
    return {
        "order": OrderDraft.from_legacy(draft),
        "reply_parts": parts,
        "fabric_persistence": status,
        "fabric_persistence_error": error,
        "trace": [{"node": "persist_turn", "fabric": status}],
    }
