"""Assemble the `/chat` response for the graph path in the legacy shape."""

from __future__ import annotations

from typing import Any

from ..domain.field_specs import input_control
from ..domain.readiness import readiness
from .copy import customer_safe
from .replies import join_parts
from .ui_projection import ui_projection

_FULFILMENT_LINE = {"DELIVERY": "Delivery", "SELF_COLLECT": "Self-collection"}


def label_review(text: str, state: dict[str, Any]) -> str:
    """Show the review in fulfilment terms: self-collection is never shown as delivery."""
    kind = state.get("delivery_type")
    if kind in _FULFILMENT_LINE:
        text = text.replace(f"- Delivery/collection: {kind}", f"- Fulfilment: {_FULFILMENT_LINE[kind]}")
    if kind == "SELF_COLLECT":
        text = text.replace("- Delivery date:", "- Collection date:").replace("- Delivery time:", "- Collection time:")
    return text


def build_response(
    *,
    session_id: str,
    state: dict[str, Any],
    reply_parts: list[str],
    session_recovery: str | None,
    fabric_persistence: str,
    fabric_persistence_error: str | None,
    catalogue_error: str | None,
    order_persistence: str,
    confirmation_diagnostic: dict[str, str] | None,
    quick_replies: list[str] | None = None,
    ui: dict[str, Any] | None = None,
) -> dict[str, Any]:
    reply = label_review(customer_safe(join_parts(reply_parts)), state)
    return {
        "session_id": session_id,
        "reply": reply or "Please provide the next booking detail.",
        "order_state": ui_projection(state),
        "status": "complete" if state.get("stage") == "complete" else "incomplete",
        "session_recovery": session_recovery,
        "fabric_persistence": fabric_persistence,
        "fabric_persistence_error": fabric_persistence_error,
        "catalogue_error": catalogue_error,
        "order_persistence": order_persistence,
        "confirmation_diagnostic": confirmation_diagnostic,
        "input_control": input_control(state.get("stage"), state),
        # (additive, display-only): the backend's readiness decision for the UI.
        "readiness": readiness(state).summary(),
        # (additive): clickable suggested answers; the legacy `input_control` is unchanged.
        "quick_replies": list(quick_replies or []),
        # (additive, display-only): cards, dish picker and small forms for the web chat.
        "ui": ui,
    }
