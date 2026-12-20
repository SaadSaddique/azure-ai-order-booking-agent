"""Readiness gate used before a review is shown and before confirmation.

Uses the single readiness authority (``domain.readiness`` / ``domain.validators``).
When the order is not ready, the draft is moved to the field that needs
attention and the customer is told why; nothing else changes.
"""

from __future__ import annotations

from ...domain import guest_minimum
from ...domain.dependencies import unskip
from ...domain.field_specs import DELIVERY_FIELDS, label_for, question_for
from ...domain.policies import next_missing_field
from ...domain.readiness import missing_required_fields
from ...domain.validators import cross_field_problems

DELIVERY_LEAD = "Next, the delivery details."


def gate(draft: dict) -> list[str] | None:
    """None when the order may be reviewed; otherwise the reply parts (draft updated)."""
    problems = cross_field_problems(draft)
    if problems:
        field, message = problems[0]
        draft[field] = None
        unskip(draft, field)
        draft["stage"] = field
        return [message, question_for(field, draft)]
    following = next_missing_field(draft)
    if following in DELIVERY_FIELDS:  # the delivery form (its optional fields too), after the menu
        draft["stage"] = following
        return [DELIVERY_LEAD, question_for(following, draft)]
    missing = missing_required_fields(draft)
    if missing:
        field = missing[0]
        unskip(draft, field)
        draft["stage"] = field
        return [f"Before the review I still need the {label_for(field, draft).lower()}.", question_for(field, draft)]
    if guest_minimum.shortfall(draft):  # never reviewed or confirmed below the menu's minimum
        return [guest_minimum.ask(draft, "complete")]
    draft.pop(guest_minimum.PENDING, None)
    return None
