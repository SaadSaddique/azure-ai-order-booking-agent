"""a question about the price ("Price???", "how much?", "what's the total cost?")
gets the breakdown at any step, then the step carries on with its own question."""

from __future__ import annotations

import re

from ...domain.field_specs import FIELD_BY_NAME, REVIEW_STAGE, question_for
from ...presentation import replies
from ..state import GraphDeps, GraphState

_PRICE = re.compile(r"\b(?:prices?|pricing|costs?|how\s+much|total|quote|quotation|charges?|amount\s+due|"
                    r"breakdown|estimate)\b", re.IGNORECASE)
_CARRY_ON = {"menu_group": "Which style of menu would you like?", "menu": "Which menu would you like?",
             "dish": 'Carry on choosing dishes, or say "done" when you\'re finished.',
             "addon": 'Carry on with the add-ons, or tap "Done" to review your order.',
             REVIEW_STAGE: "Reply Confirm to place the order, or tell me what to change."}


def is_price_question(message: str) -> bool:
    """A short message asking about the price, not a longer one that also changes the order."""
    return bool(_PRICE.search(message or "")) and len((message or "").split()) <= 12


def price_breakdown(state: GraphState, deps: GraphDeps) -> dict:  # deps: every node gets them
    order = state["order"]
    draft = order.to_legacy()
    stage = draft.get("stage")
    follow = question_for(stage, draft) if stage in FIELD_BY_NAME else _CARRY_ON.get(stage, "")
    return {"order": order, "reply_parts": [replies.price_breakdown(draft), follow],
            "trace": [{"node": "price_breakdown", "stage": stage}]}
