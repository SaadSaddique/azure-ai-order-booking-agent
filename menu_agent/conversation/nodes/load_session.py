"""Snapshot the pre-turn order and current submission state (deterministic, read-only)."""

from __future__ import annotations

from ...domain.policies import is_intake_stage
from ..state import GraphDeps, GraphState


def load_session(state: GraphState, deps: GraphDeps) -> dict:
    order = state["order"]
    catalogue = order.catalogue
    return {
        "order_before": order.model_copy(deep=True),
        "asked_field": order.stage if is_intake_stage(order.stage) else None,
        "catalogue_snapshot": {
            "menu_group": catalogue.menu_group,
            "menu": catalogue.menu,
            "dishes": sorted(str(d.get("reference_code")) for d in catalogue.dishes),
        },
        "submission_status": deps.submission.status(state["session_id"]),
        "reply_parts": [],
        "applied_fields": [],
        "corrections": [],
        "invalidated_fields": [],
        "validation_rejected": False,
        "catalogue_error": None,
        "order_persistence": "not_requested",
        "confirmation_diagnostic": None,
        "trace": [{"node": "load_session", "stage": order.stage}],
    }
