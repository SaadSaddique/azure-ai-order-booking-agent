"""Deterministic policy router (no model involvement)."""

from __future__ import annotations

import re

from ..domain import guest_minimum
from ..domain.catalogue import (
    change_target,
    field_edit_request,
    is_negative,
    is_removal,
)
from ..domain.field_specs import CATALOGUE_STAGES, REVIEW_STAGE
from ..domain.policies import is_question
from ..services.confirmation import BLOCKING_STATUSES
from ..services.customer_session import button_request
from .nodes.addons import wants_addon_change, wants_addons_later
from .nodes.price_breakdown import is_price_question
from .state import GraphState

ACTIONS = (
    "collect_missing",
    "answer_question",
    "catalogue_selection",
    "resolve_catalogue_request",
    "edit_order",
    "review_order",
    "confirmation_guard",
    "customer_request",
    "update_addons",
    "price_breakdown",
    "guest_minimum",
    "respond",
)

_REVIEW_EDIT = re.compile(r"\b(?:add|include|remove|delete|drop|change|switch|swap|replace|substitute|edit|update|"
                          r"instead|preview)\b",
                          re.IGNORECASE)


# Model actions (LLM-first) that are about the order's catalogue or earlier details.
REVIEW_CATALOGUE_ACTIONS = frozenset({
    "ask_question", "select", "remove", "replace", "reject_suggestion", "more_suggestions",
    "accept_suggestions", "preview", "finish", "add_all", "change_group", "change_menu", "edit_dishes",
    "edit_field", "status", "decline",
})


def catalogue_turn_at_review(message: str) -> bool:
    """A review message that may change or ask about the catalogue selection or an earlier field."""
    return bool(
        _REVIEW_EDIT.search(message) or is_removal(message) or is_negative(message)
        or change_target(message) or field_edit_request(message)
        or is_question(message)
    )


def customer_request_route(state: GraphState) -> bool:
    """An orders request the model read, or the answer to "continue or start new?"
    (only where the customer store is wired). Order details win over "new order"."""
    if not state.get("customers_on"):
        return False
    interpretation, before = state["interpretation"], state["order_before"]
    if before.extra.get("customer_resume_pending"):
        return True
    request = interpretation.get("customer_request") or button_request(state["message"])
    if request == "start_new_order" and interpretation.get("candidates") \
            and before.extra.get("order_status") != "CONFIRMED":
        return False
    return request is not None


def _new_guest_count(state: GraphState, before: dict) -> bool:
    """a guest count other than the current one ("make it 20") is an edit, checked again by edit_order;
    the minimum itself ("Keep 30 guests") or the current count ("Menus for 15 guests") answers the question."""
    if "packs_count" not in (state.get("corrections") or []):
        return False
    value = next((o.get("value") for o in state.get("outcomes") or []
                  if o.get("field") == "packs_count" and o.get("accepted")), None)
    short = guest_minimum.shortfall(before)
    return short is None or str(value) not in {str(n) for n in short}


def policy_router(state: GraphState) -> str:
    before = state["order_before"]
    intent = state["interpretation"]["intent"]
    if customer_request_route(state):
        return "customer_request"
    if (is_price_question(state["message"]) and intent != "confirm" and not state.get("corrections")
            and not state.get("applied_fields") and before.extra.get("order_status") != "CONFIRMED"):
        return "price_breakdown"  # the breakdown, then the step carries on
    asked = before.to_legacy()
    if (asked.get(guest_minimum.PENDING) and asked.get("order_status") != "CONFIRMED"
            and not _new_guest_count(state, asked)
            and (not state.get("corrections") or guest_minimum.reading(state["message"], asked) is not None)):
        return "guest_minimum"  # keep the menu's minimum, or menus for the new guest count
    if before.stage == REVIEW_STAGE:
        blocked = state.get("submission_status") in BLOCKING_STATUSES
        confirmed = before.extra.get("order_status") == "CONFIRMED"
        if intent == "confirm" or blocked or confirmed:
            return "confirmation_guard"
        if state.get("corrections"):
            return "edit_order"
        action = state["interpretation"].get("action") or "none"
        if wants_addon_change(state):  # add-ons are added, changed or removed from the review
            return "update_addons"
        if action in REVIEW_CATALOGUE_ACTIONS or state["interpretation"].get("references") or (
                action == "none" and catalogue_turn_at_review(state["message"])):  # rules: model-off fallback
            return "resolve_catalogue_request"
        return "review_order"
    if before.stage in CATALOGUE_STAGES:
        if state.get("corrections"):
            return "edit_order"
        if before.stage == "addon":
            return "update_addons"  # the add-on step
        return "resolve_catalogue_request"
    if state.get("corrections"):
        return "edit_order"
    if wants_addons_later(state):  # add-ons asked for after they were skipped (at the delivery details)
        return "update_addons"
    if state.get("validation_rejected"):
        return "respond"
    if intent == "question" and not state.get("applied_fields"):
        return "answer_question"
    return "collect_missing"
