"""Deterministic review at stage ``complete`` with a review version."""

from __future__ import annotations

from menu_agent.integrations.fabric.connection import FabricConnectionError
from menu_agent.services.submission import order_revision

from ...domain import guest_minimum
from ...domain.addons import ADDONS_OFFERED
from ...domain.catalogue_matching import is_addon_request
from ...domain.state import OrderDraft
from ...presentation import replies
from ..state import GraphDeps, GraphState
from .catalogue_selection import catalogue_failure

CONFIRM_HINT = "To place the order, please reply Confirm."
ADDON_NOTE = (
    "Menu-specific add-on eligibility is not configured yet. I noted your request "
    "for human review, but it is unverified and will not be added to the order."
)


def review_text(state: GraphState, deps: GraphDeps, draft: dict) -> str:
    if guest_minimum.shortfall(draft):  # no review below the menu's minimum: keep it, or other menus?
        return guest_minimum.ask(draft, "complete")
    message = state["message"]
    # test run: once the add-on step exists (asked after the dishes), that step answers add-on
    # questions; the old "not configured, noted for human review" note is only for orders without it
    if is_addon_request(message) and not draft.get(ADDONS_OFFERED):
        requests = list(draft.get("addon_review_requests") or [])
        if message.strip() not in requests:
            requests.append(message.strip())
        draft["addon_review_requests"] = requests
        return f"{ADDON_NOTE}\n\n{replies.review(draft)}"
    return replies.review(draft)


def review_order(state: GraphState, deps: GraphDeps) -> dict:
    draft = state["order"].to_legacy()
    try:
        text = review_text(state, deps, draft)
    except FabricConnectionError as error:
        return catalogue_failure(state, deps, error)
    parts = [text]
    if state["interpretation"].get("action") == "confirm_order":
        # The customer seems to want to confirm, but only the explicit word books.
        parts = [CONFIRM_HINT, text]
    update = {
        "order": OrderDraft.from_legacy(draft),
        "reply_parts": parts,
        "trace": [{"node": "review_order", "stage": draft.get("stage")}],
    }
    if draft.get("stage") == "complete":
        update["review_version"] = order_revision(draft)
    return update
