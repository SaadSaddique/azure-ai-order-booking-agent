"""Confirmation guard: exact phrase + reviewed revision + boundary only.

* Only ``policies.is_confirmation`` (exact phrases) reaches the submission path;
  model output cannot.
* The order revision must equal the revision last shown in a review
  (``review_version``); otherwise the review is shown again and nothing is written.
* The write goes through ``services.confirmation.ConfirmationService`` → ``SubmissionCoordinator``.
  Without an injected store/writer it refuses (no legacy writer fallback).
"""

from __future__ import annotations

import re

from menu_agent.integrations.fabric.connection import FabricConnectionError
from menu_agent.services.submission import order_revision

from ...domain import guest_minimum
from ...domain.policies import is_confirmation, is_greeting
from ...domain.state import OrderDraft
from ...presentation.copy import SALES_EMAIL
from ..state import GraphDeps, GraphState, actor_from_state
from .catalogue_selection import catalogue_failure
from .readiness_gate import gate
from .review_order import review_text

ALREADY_CONFIRMED = (
    "This order has already been confirmed. No duplicate submission will be created."
)
REVIEW_FIRST = "Please check the latest version of your order before confirming."
# After confirmation (policy: changes go through the CSO team).
# every reply after the confirmation also offers a new order (button "Start a new order")
CSO_CHANGES = f"For any changes, please email our team at {SALES_EMAIL}."
NEW_ORDER_OFFER = "Would you like to start a new order?"
CONFIRMED_THANKS = "You're welcome! Your {order} is confirmed. " + NEW_ORDER_OFFER
CONFIRMED_HELLO = "Hi again! Your {order} is confirmed. " + CSO_CHANGES + " " + NEW_ORDER_OFFER
CONFIRMED_NO_CHANGES = ("Your {order} is confirmed, so it can't be changed in this chat. " + CSO_CHANGES + " "
                        + NEW_ORDER_OFFER)
# Fallback only (no model proposal): plain thanks/goodbye after the confirmation.
_THANKS = frozenset({"thanks", "thank you", "thanks a lot", "thank you so much", "thx", "ok", "okay", "great",
                     "cool", "perfect", "bye", "goodbye"})


def _after_confirmation(state: GraphState, draft: dict) -> dict:
    """Any message other than "Confirm" once the order is confirmed: no submission check again."""
    message = state["message"]
    plain = " ".join(re.sub(r"[^a-z ]", " ", message.lower()).split())
    order = f"order {draft['fabric_order_id']}" if draft.get("fabric_order_id") else "order"
    if is_greeting(message):
        kind, text = "greeting", CONFIRMED_HELLO
    elif plain in _THANKS or state["interpretation"].get("intent") == "smalltalk":
        kind, text = "thanks", CONFIRMED_THANKS
    else:
        kind, text = "change_or_other", CONFIRMED_NO_CHANGES
    return {
        "order": OrderDraft.from_legacy(draft),
        "reply_parts": [text.format(order=order)],
        "order_persistence": "already_confirmed",
        "trace": [{"node": "confirmation_guard", "result": "after_confirmation", "reply": kind}],
    }


def confirmation_guard(state: GraphState, deps: GraphDeps) -> dict:
    session_id = state["session_id"]
    message = state["message"]
    draft = state["order"].to_legacy()
    if draft.get("order_status") == "CONFIRMED" and not is_confirmation(message):
        return _after_confirmation(state, draft)
    if is_confirmation(message) and draft.get("order_status") != "CONFIRMED" and guest_minimum.shortfall(draft):
        return {  # never confirmed below the menu's minimum, however the guests got there
            "order": OrderDraft.from_legacy(draft),
            "reply_parts": ["This order can't be confirmed yet.", guest_minimum.ask(draft, "complete")],
            "order_persistence": "not_requested",
            "trace": [{"node": "confirmation_guard", "result": "below_menu_minimum"}],
        }
    reviewed = draft.get("review_version")
    current = order_revision(draft)
    if (
        is_confirmation(message)
        and state.get("submission_status") is None
        and draft.get("order_status") != "CONFIRMED"
        and reviewed != current
    ):
        try:
            text = review_text(state, deps, draft)
        except FabricConnectionError as error:
            return catalogue_failure(state, deps, error)
        return {
            "order": OrderDraft.from_legacy(draft),
            "reply_parts": [REVIEW_FIRST, text],
            "review_version": current,
            "trace": [{"node": "confirmation_guard", "result": "review_required"}],
        }
    if is_confirmation(message) and state.get("submission_status") is None and draft.get("order_status") != "CONFIRMED":
        blocked = gate(draft)  # re-check business rules now (e.g. the event date has passed)
        if blocked:
            return {
                "order": OrderDraft.from_legacy(draft),
                "reply_parts": ["This order can't be confirmed yet.", *blocked],
                "order_persistence": "not_requested",
                "trace": [{"node": "confirmation_guard", "result": "not_ready", "stage": draft["stage"]}],
            }
    result = deps.submission.guarded_turn(session_id, draft, message, actor_from_state(state),
                                          channel=(state.get("channel") or {}).get("channel"))
    if result is None:
        if draft.get("order_status") == "CONFIRMED":
            return {
                "order": OrderDraft.from_legacy(draft),
                "reply_parts": [ALREADY_CONFIRMED],
                "order_persistence": "already_confirmed",
                "trace": [{"node": "confirmation_guard", "result": "already_confirmed"}],
            }
        try:
            text = review_text(state, deps, draft)
        except FabricConnectionError as error:
            return catalogue_failure(state, deps, error)
        return {
            "order": OrderDraft.from_legacy(draft),
            "reply_parts": [text],
            "review_version": current,
            "trace": [{"node": "confirmation_guard", "result": "review"}],
        }
    persistence, instruction, diagnostic = result
    return {
        "order": OrderDraft.from_legacy(draft),
        "reply_parts": [instruction],
        "order_persistence": persistence,
        "confirmation_diagnostic": diagnostic,
        "trace": [{"node": "confirmation_guard", "result": persistence}],
    }
