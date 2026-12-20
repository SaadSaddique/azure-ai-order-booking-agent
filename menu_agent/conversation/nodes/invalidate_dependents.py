"""Apply dependency rules and recompute the next stage (deterministic).\n\nOnce intake is complete the conversation resumes where the catalogue\nselection left off (``domain.catalogue.resume_stage``).\n"""

from __future__ import annotations

from ...domain import lead_time
from ...domain.catalogue import resume_stage
from ...domain.dependencies import apply_dependencies
from ...domain.policies import is_intake_stage
from ...domain.state import OrderDraft
from ...integrations.booking_handoff.lead_time_client import lead_time_lookup
from ..state import GraphDeps, GraphState


def invalidate_dependents(state: GraphState, deps: GraphDeps) -> dict:
    order = state["order"]
    if not is_intake_stage(order.stage):
        return {"trace": [{"node": "invalidate_dependents", "skipped": "not_intake"}]}
    draft = order.to_legacy()
    cleared, notes = apply_dependencies(draft, state["order_before"].to_legacy())
    told_before = draft.get(lead_time.FILLED)
    lead_time.refresh(draft, lead_time_lookup())  # the menu's delivery or collection time
    if not state.get("validation_rejected"):
        draft["stage"] = resume_stage(draft)  # keeps catalogue choices already made
    late = lead_time.collection_note(draft, told_before)  # the time came after the date question
    return {
        "order": OrderDraft.from_legacy(draft),
        "invalidated_fields": cleared,
        **({"collection_note": late} if late else {}),
        **({"reply_parts": [*(state.get("reply_parts") or []), *notes]} if notes else {}),
        "trace": [{"node": "invalidate_dependents", "cleared": cleared, "stage": draft["stage"]}],
    }
