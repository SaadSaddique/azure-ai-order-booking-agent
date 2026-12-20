"""Ask for the next missing intake field, or open the catalogue (deterministic).

Also composes the deterministic prefixes for clarification echoes (a model
interpretation of a relative/vague date or time is shown back, never applied),
smalltalk, out-of-scope and unclear turns.
"""

from __future__ import annotations

from menu_agent.integrations.fabric.connection import FabricConnectionError

from ...domain import validators
from ...domain.field_specs import FIELD_BY_NAME, FIRST_CATALOGUE_STAGE, question_for
from ...domain.policies import validate_candidate
from ...domain.state import OrderDraft
from ...integrations.onemap import Address
from ...presentation import replies
from ...presentation.copy import CLARIFY_UNCLEAR, off_topic_line, smalltalk_line
from ...services.customer_session import START_ASKED, by_number
from ..state import GraphDeps, GraphState, actor_from_state
from . import dietary
from .apply_updates import ATTEMPTS, PENDING
from .catalogue import stage_prompt
from .catalogue_selection import catalogue_failure

UNCLEAR = "unclear_attempts"  # {field: answers not understood}, so each try is worded differently
_DATE_FIELDS = {"event_date", "delivery_date"}


def collect_missing(state: GraphState, deps: GraphDeps) -> dict:
    order = state["order"]
    before = state["order_before"]
    interpretation = state["interpretation"]
    intent = interpretation["intent"]
    actor = actor_from_state(state)
    draft = order.to_legacy()
    parts = list(state.get("reply_parts") or [])

    confirming = None
    guide = False  # an example goes with the question asked again
    for field, value in (interpretation.get("clarifications") or {}).items():
        if draft.get(field) in (None, "") and confirming is None:
            # a natural "Did you mean …?" that a plain "yes" accepts
            ok, checked = validate_candidate(field, value)  # ask about exactly what would be saved
            value = checked if ok and checked not in (None, "") else value
            attempts = int((draft.get(ATTEMPTS) or {}).get(field, 0)) + 1
            draft.setdefault(ATTEMPTS, {})[field] = attempts
            draft[PENDING] = {"field": field, "value": value, "attempts": attempts}
            parts.append(replies.confirm_value(field, value, attempts))
            confirming = field
    if intent == "smalltalk":
        parts.append(smalltalk_line(state["message"]))
    elif intent == "out_of_scope":
        parts.append(off_topic_line(draft))
    elif intent == "unclear" or (interpretation.get("needs_clarification") and not state.get("applied_fields")):
        # "26 december" and "26" only got "Sorry, I didn't quite catch
        # that." A date without a year is offered as the next such day to confirm; otherwise the reason when we know
        # it and, with the question, an example of what to send.
        stage = order.stage
        upcoming = validators.upcoming_date(state["message"]) \
            if stage in _DATE_FIELDS and confirming is None and draft.get(stage) in (None, "") else None
        if upcoming is not None:
            attempts = int((draft.get(ATTEMPTS) or {}).get(stage, 0)) + 1
            draft.setdefault(ATTEMPTS, {})[stage] = attempts
            draft[PENDING] = {"field": stage, "value": upcoming.isoformat(), "attempts": attempts}
            parts.append(replies.confirm_value(stage, upcoming.isoformat(), attempts))
            confirming = stage
        elif stage in FIELD_BY_NAME:
            attempts = int((draft.get(UNCLEAR) or {}).get(stage, 0)) + 1
            draft.setdefault(UNCLEAR, {})[stage] = attempts
            lead = replies.unclear_lead(stage, attempts, state["message"])
            parts.append(lead)
            guide = "for example" not in lead.lower()
        else:
            parts.append(CLARIFY_UNCLEAR)

    applied = list(state.get("applied_fields") or [])
    if applied and order.stage != before.stage and not confirming:
        ack = replies.acknowledge(applied, draft)
        if ack:
            parts.insert(0, ack)
    if state.get("collection_note") and not confirming:  # told right after "Great: …", before the review
        parts.insert(1 if parts and parts[0].startswith(("Great:", replies.ACK_THANKS)) else 0, state["collection_note"])
    # on WhatsApp the number identifies the customer, so nothing is asked about them.
    # nor on the web (Sales Managers, signed in on the order UI) or on calls.
    numbered = deps.customers is not None and by_number(state.get("channel"))
    welcome = numbered and not draft.get(START_ASKED)  # the first turn on WhatsApp starts with the welcome
    if intent in {"greeting", "smalltalk"} and order.stage == "order_type" and numbered:
        draft[START_ASKED] = True
        parts = [replies.WHATSAPP_OPENING_BY_NUMBER]  # Start a new order / Explore menus (/ My orders)
    elif intent in {"greeting", "smalltalk"} and order.stage == "order_type":  # "hey" → the opening offer
        parts = [replies.OPENING]
    elif confirming:
        pass  # one question per turn: the confirmation is the question (also at another step)
    elif order.stage in FIELD_BY_NAME:
        if welcome:  # a first message with order details: welcome, what was noted, the next question
            draft[START_ASKED] = True
            parts = [replies.WHATSAPP_WELCOME, *(part for part in parts if part != replies.ACK_THANKS)]
        diet = dietary.ask_first(draft, state)  # dietary needs first, when the order starts
        looked_up = draft.get("address_lookup") or {}  # identify_customer.ADDRESS_LOOKUP
        if diet is None and looked_up.get("field") == order.stage and looked_up.get("step") == "confirm":
            from .identify_customer import (
                address_confirm,  # a postal code from the web form, looked up
            )
            diet = address_confirm(Address(**looked_up["address"]))
        parts.append(diet if diet is not None else
                     question_for(order.stage, draft) + (replies.example_for(order.stage) if guide else ""))
    elif order.stage == FIRST_CATALOGUE_STAGE:
        try:
            parts.append(stage_prompt(deps, draft, actor, state["message"]))
        except FabricConnectionError as error:
            return catalogue_failure(state, deps, error)
    elif order.stage in {"menu", "dish"}:
        try:  # an edited earlier field was answered; resume the catalogue step
            parts.append(stage_prompt(deps, draft, actor))
        except FabricConnectionError as error:
            return catalogue_failure(state, deps, error)
    return {
        "order": OrderDraft.from_legacy(draft),
        "reply_parts": parts,
        "trace": [{"node": "collect_missing", "stage": draft.get("stage")}],
    }
