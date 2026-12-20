"""Apply explicit corrections at intake, catalogue or review (deterministic).

Only fields named by a validated correction candidate change; dependency
rules run afterwards (a fulfilment switch clears delivery-only fields). The
conversation then resumes where it was:

* review → back to review (``revalidate_catalogue`` rebuilds it with a new
  review version) unless the edit opened a required field;
* a catalogue step → the same step, with its current prompt (selections kept);
* intake → the next missing field, or where the catalogue selection left off.
"""

from __future__ import annotations

from menu_agent.integrations.fabric.connection import FabricConnectionError

from ...domain import guest_minimum
from ...domain.catalogue import DISHES_FINISHED, resume_stage
from ...domain.dependencies import apply_dependencies, unskip
from ...domain.field_specs import (
    CATALOGUE_STAGES,
    FIELD_BY_NAME,
    REVIEW_STAGE,
    question_for,
)
from ...domain.policies import next_missing_field
from ...domain.state import OrderDraft
from ...presentation import replies
from ..state import GraphDeps, GraphState, actor_from_state
from .apply_updates import note_occasion
from .catalogue import stage_prompt
from .catalogue_selection import catalogue_failure


def edit_order(state: GraphState, deps: GraphDeps) -> dict:
    draft = state["order"].to_legacy()
    before_stage = state["order_before"].stage
    values = {o["field"]: o["value"] for o in state["outcomes"] if o["accepted"]}
    previous = state["order_before"].to_legacy()
    changed = []
    for field in state["corrections"]:
        draft[field] = values[field]
        unskip(draft, field)
        changed.append(field)
    note_occasion(draft, previous, state["interpretation"])  # a changed occasion brings its main kind
    cleared, notes = apply_dependencies(draft, state["order_before"].to_legacy())
    if before_stage == REVIEW_STAGE:
        draft[DISHES_FINISHED] = True
    # say the new (and old) value, so an unintended change is visible at once
    parts = [replies.updated((field, FIELD_BY_NAME[field].label, previous.get(field), draft.get(field))
                             for field in changed), *notes]
    if next_missing_field(draft) is not None:
        draft["stage"] = next_missing_field(draft)
    elif before_stage in CATALOGUE_STAGES:
        draft["stage"] = before_stage
    elif before_stage == REVIEW_STAGE:
        draft["stage"] = REVIEW_STAGE
    else:
        draft["stage"] = resume_stage(draft)
    if draft["stage"] in FIELD_BY_NAME:
        parts.append(question_for(draft["stage"], draft))
    elif draft["stage"] in CATALOGUE_STAGES and guest_minimum.shortfall(draft):
        parts.append(guest_minimum.ask(draft, draft["stage"]))  # keep the minimum, or other menus?
    elif draft["stage"] in CATALOGUE_STAGES:
        draft.pop(guest_minimum.PENDING, None)  # a new guest count that suits the menu closes the question
        try:
            parts.append(stage_prompt(deps, draft, actor_from_state(state)))
        except FabricConnectionError as error:
            return catalogue_failure(state, deps, error)
    return {
        "order": OrderDraft.from_legacy(draft),
        "invalidated_fields": cleared,
        "reply_parts": parts,
        "trace": [{"node": "edit_order", "changed": changed, "cleared": cleared,
                   "stage": draft["stage"]}],
    }
