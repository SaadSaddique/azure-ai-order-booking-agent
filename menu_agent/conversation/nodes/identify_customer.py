"""Deterministic checks before understanding, and resuming an unfinished order.

Runs before the model. When it answers the turn itself, the turn goes straight to ``persist_turn``. What the
customer wants (a new order, continue, their orders, or the answer to "continue or new?") is read by the model and
acted on in ``customer_request``; only with the model off is "continue or new?" read here by simple rules.

on WhatsApp the number identifies the customer (``by_number``); their customer row
is made in ``persist_turn``. on the web (Sales Managers, signed in on the order
UI) and on phone-only calls nothing is asked about who is ordering, and no customer ID is read or issued.
"""

from __future__ import annotations

import logging
import re
import sqlite3

from menu_agent.integrations.fabric.connection import FabricConnectionError
from menu_agent.services.submission import order_revision

from ...domain.catalogue import resume_stage
from ...domain.context import MAX_MESSAGE_CHARS, is_data_request, sensitive_numbers
from ...domain.dependencies import apply_dependencies, unskip
from ...domain.field_specs import (
    CATALOGUE_STAGES,
    FIELD_BY_NAME,
    REVIEW_STAGE,
    TYPING_ADDRESS,
    question_for,
)
from ...domain.policies import next_missing_field
from ...domain.state import OrderDraft
from ...domain.validation.billing_information import (
    in_singapore,
    no_unit,
    postal_only,
    shared_location,
    short_postal,
    unit_number,
)
from ...integrations.onemap import Address, Unavailable
from ...integrations.storage.sqlite_backend import OPEN_STATUSES, has_details
from ...presentation import replies
from ...presentation.copy import DATA_REQUEST, MESSAGE_TOO_LONG, SENSITIVE_REFUSED
from ...services.customer_session import (
    MY_ORDERS_BUTTON,
    ORDER_KEY,
    ORDERS_SHOWN,
    PENDING_RESUME,
    SWITCH_PENDING,
    by_number,
    carried_over,
    clear_past_dates,
    order_key,
    order_tap,
    picked_number,
    resume_choice,
    switch_answer,
)
from ...services.sales_manager_sign_in import OPENING_LINE
from ..state import GraphDeps, GraphState, actor_from_state
from . import dietary
from .addons import addon_tap
from .catalogue import EXPLORED_BUDGET, answer_explored_budget, stage_prompt
from .explore import EXPLORE, NEW_OR_EXISTING, leaves_for_order, wants_explore

logger = logging.getLogger(__name__)
NOT_HANDLED = {"customer_handled": False}
PASS_ON = {"customer_handled": False, "customers_on": True}  # the store is wired; the model reads the turn


def _handled(draft: dict, parts: list[str], result: str, own: dict | None = None) -> dict:
    handled = {"order": OrderDraft.from_legacy(draft), "reply_parts": [p for p in parts if p],
               "customer_handled": True, "trace": [{"node": "identify_customer", "result": result}]}
    if own is not None:  # the step's own list or buttons (as the explore node gives them)
        handled["explore_view"] = own
    return handled


def _with_cso(handled: dict, draft: dict, state: GraphState) -> dict:
    """a dietary pause on a WhatsApp turn that may call a CSO in says why (``cso_invite``)."""
    reason = dietary.cso_reason(draft, state)
    return {**handled, "cso_invite": reason} if reason else handled


def next_question(deps: GraphDeps, draft: dict, state: GraphState) -> str:
    """The question for where the order stands, as the rest of the graph would ask it."""
    if draft.get("order_status") == "CONFIRMED":
        return ""
    asked = dietary.ask_first(draft, state)  # dietary needs first, when the order starts
    if asked is not None:
        return asked
    stage = draft.get("stage")
    if stage == dietary.STAGE:
        return dietary.QUESTION
    if stage in FIELD_BY_NAME:
        return question_for(stage, draft)
    if stage in CATALOGUE_STAGES:
        try:
            return stage_prompt(deps, draft, actor_from_state(state))  # SM: private menus
        except FabricConnectionError:
            return ""
    return replies.REVIEW_READY if stage == REVIEW_STAGE else ""


def show_orders(draft: dict, orders: list[dict]) -> None:
    """Remember the numbered list just shown, so "order 2" means the same order next turn."""
    draft[ORDERS_SHOWN] = [{"session_id": o["session_id"], "title": replies.order_title(o["state"]),
                            "confirmed": o["confirmed"], "reference": o.get("booking_reference"),
                            "here": bool(o.get("here"))} for o in orders]


def with_handoff_status(deps: GraphDeps, orders: list[dict], *, ask_booking_agent: bool = True) -> list[dict]:
    """Confirmed orders get ``handoff``: whether the order was sent to the booking system, and,
    once sent, ``booking_status``: where it stands there (None when unknown). Left out when
    the hand-off is not wired (``deps.handoff`` is None). ``ask_booking_agent=False``
    for the orders list: only the tapped order calls the booking system's status API, so the list never waits on
    it."""
    handoff = getattr(deps, "handoff", None)
    if handoff is not None:
        for order in orders:
            if order.get("confirmed"):
                reference = order.get("booking_reference") or order.get("reference")
                order["handoff"] = handoff.status(reference)
                lookup = getattr(handoff, "booking_status", None)
                if order["handoff"] == "SENT" and lookup is not None and ask_booking_agent:
                    order["booking_status"] = lookup(reference)
    return orders


def picked(draft: dict, number: int | None) -> dict | None:
    """The shown order with this number, or None."""
    shown = draft.get(ORDERS_SHOWN) or []
    return shown[number - 1] if number and 1 <= number <= len(shown) else None


def resume_order(state: GraphState, deps: GraphDeps, draft: dict, session_id: str) -> tuple[dict, list[str], str]:
    """Carry an unfinished order into this conversation; a passed event date is asked again."""
    store = deps.customers
    old = store.load_session(session_id)
    if not old or old.get("handoff_status") or old.get("session_status") not in OPEN_STATUSES:
        return draft, [replies.ORDER_IS_CONFIRMED], "not_resumable"
    changes: list[tuple[str, object, object]] = []
    added = has_details({k: v for k, v in draft.items() if k in FIELD_BY_NAME})
    draft = carried_over(old["state_json"], draft, changes)
    draft[ORDER_KEY] = order_key(session_id, old["state_json"])  # its rows' code goes with it
    store.set_session_status(session_id, "CONTINUED")
    notes: list[str] = []
    if added:  # details given before the order was picked; the saved order's rules still apply
        notes = apply_dependencies(draft, old["state_json"])[1]
    passed = clear_past_dates(draft)
    if passed or (added and draft.get("stage") not in CATALOGUE_STAGES + (REVIEW_STAGE,)):
        draft["stage"] = resume_stage(draft)
    elif added and next_missing_field(draft) is not None:  # e.g. a switch to delivery: its details first
        draft["stage"] = next_missing_field(draft)
    updated = replies.updated((field, FIELD_BY_NAME[field].label, was, now) for field, was, now in changes)
    return draft, [replies.RESUMED, updated, *notes, replies.date_passed(passed) if passed else "",
                   next_question(deps, draft, state)], "resumed_new_date" if passed else "resumed"


def resume_outcome(state: GraphState, deps: GraphDeps, draft: dict, pending: dict,
                   choice: str | None, number: int | None = None) -> tuple[dict, list[str], str]:
    """The answer to "continue or start new?": ("continue", "new" or None when unclear) and the order number
    picked from the list. Returns the order, the reply and the result; an empty reply means "unclear twice:
    a new order, read the message as usual"."""
    store = deps.customers
    # a list of unfinished orders since; one "session_id" before
    unfinished = pending.get("unfinished") or ([pending["session_id"]] if pending.get("session_id") else [])
    if number is not None and choice != "new":
        order = picked(draft, number)
        if order is None:
            return draft, [replies.pick_a_number(len(draft.get(ORDERS_SHOWN) or []))], "pick_unclear"
        if order["confirmed"]:
            return draft, [replies.ORDER_IS_CONFIRMED, replies.RESUME_UNCLEAR], "picked_confirmed"
        draft.pop(PENDING_RESUME, None)
        return resume_order(state, deps, draft, order["session_id"])
    if choice == "continue" and len(unfinished) > 1:
        return draft, [replies.WHICH_TO_CONTINUE], "which_one"
    if choice is None and not pending.get("asked_again"):
        draft[PENDING_RESUME] = {**pending, "asked_again": True}
        return draft, [replies.RESUME_UNCLEAR], "resume_unclear"
    draft.pop(PENDING_RESUME, None)
    if choice == "continue" and unfinished:
        return resume_order(state, deps, draft, unfinished[0])
    for session_id in unfinished:
        old = store.load_session(session_id)
        if old and not old.get("handoff_status") and old.get("session_status") == "ACTIVE":
            store.set_session_status(session_id, "SET_ASIDE")
    if choice is None:
        return draft, [], "new_order_assumed"
    if not draft.get("order_type"):  # the new order starts now, not with the opening buttons again
        draft["order_type"] = "MENU"
        draft["stage"] = resume_stage(draft)
    started =replies.STARTED_NEW_WITH_DETAILS if has_details(draft) else replies.STARTED_NEW
    return draft, [started, next_question(deps, draft, state)], "new_order"


def _answer_resume(state: GraphState, deps: GraphDeps, draft: dict, pending: dict) -> dict:
    """Model off only: simple rules read the answer."""
    number = picked_number(state["message"])
    draft, parts, result = resume_outcome(state, deps, draft, pending, resume_choice(state["message"]), number)
    if not parts:  # the message is read as usual
        return {"order": OrderDraft.from_legacy(draft), "customer_handled": False, "customers_on": True,
                "trace": [{"node": "identify_customer", "result": result}]}
    return _handled(draft, parts, result)


def begin_order(state: GraphState, deps: GraphDeps, draft: dict) -> list[str]:
    """The order starts at once (nothing is asked about who is ordering); returns the reply. On WhatsApp the
    number's customer is made in persist_turn when it has none yet."""
    if not draft.get("order_type"):
        draft["order_type"] = "MENU"
        draft["stage"] = resume_stage(draft)
    return [replies.LETS_START, next_question(deps, draft, state)]


def _by_number(state: GraphState, deps: GraphDeps, draft: dict) -> dict:
    """a WhatsApp turn: "continue or new?" read by simple rules with the model off; the rest as usual.
    a tapped row of the orders list is acted on here, without the model."""
    if draft.get(SWITCH_PENDING):  # "Switch to that order?" was asked
        answer = switch_answer(state["message"])
        if answer is not None:
            from .customer_request import (
                switch_answered,  # customer_request imports this module
            )
            return switch_answered(state, deps, draft, answer)
        draft.pop(SWITCH_PENDING)  # something else: this order carries on
    tap = order_tap(state["message"])
    if tap is not None:
        # customer_request imports this module, so it is imported here
        from .customer_request import order_tapped
        return order_tapped(state, deps, draft, tap)
    pending = draft.get(PENDING_RESUME)
    if pending and deps.understanding is None:
        return _answer_resume(state, deps, draft, pending)
    return {"order": OrderDraft.from_legacy(draft), **PASS_ON}


def _privacy_guard(state: GraphState, deps: GraphDeps, draft: dict) -> dict | None:
    """a sensitive number, a personal-data request or an over-long message is answered here, before the
    model or any rule reads it; nothing in the order changes."""
    message = state["message"] or ""
    if len(message) > MAX_MESSAGE_CHARS:
        line, result = MESSAGE_TOO_LONG, "message_too_long"
    elif sensitive_numbers(message):
        line, result = SENSITIVE_REFUSED, "sensitive_refused"
    elif is_data_request(message):
        line, result = DATA_REQUEST, "data_request"
    else:
        return None
    return _handled(draft, [line, next_question(deps, draft, state)], result)


# at the billing or delivery address question, a postal code alone (or a location
# shared on WhatsApp) is looked up with OneMap; the customer confirms the building ("Is it …?"), then gives the floor
# and unit ("No unit" for none). Read before the model. With the lookup off or OneMap down, the address is asked as
# before (typed in parts).
ADDRESS_LOOKUP = "address_lookup"  # {"field", "address": {…}, "step": "confirm" | "unit"} while it is asked
ADDRESS_FIELDS = {"billing_address": ("billing_postal_code", "billing"),
                  "delivery_address": ("delivery_postal_code", "delivery")}
ASK_UNIT = "What's the floor and unit number? For example #08-33. If there isn't one, tap No unit."
UNIT_AGAIN = "Please send the floor and unit like #08-33, or tap No unit."
NOT_THAT_ADDRESS = "No problem. Please send the postal code again, or type the full address."
# say plainly that orders are taken in Singapore only
POSTAL_NOT_FOUND = ("I couldn't find {code} as a Singapore postal code. We only take orders in Singapore, so please "
                    "check it, or type the full address.")
NOT_SINGAPORE_POSTAL = ("{code} isn't a Singapore postal code (they have 6 digits). We only take orders in Singapore, "
                        "so please send a Singapore postal code, or type the full address.")
OUTSIDE_SINGAPORE = ("That location is outside Singapore. We only take orders in Singapore, so please share a "
                     "location in Singapore, send the postal code, or type the full address.")
LOCATION_NOT_FOUND = ("I couldn't find a building at that location. Please send the postal code, or type the full "
                      "address.")
LOOKUP_DOWN = "I can't look up addresses right now, so please type the full address."
LOCATION_NOT_NOW = "Thanks for the location. You can share it again when we get to the address."


_YES = re.compile(r"^\s*(?:yes|y|yeah|yep|yup|correct|right|that'?s (?:right|it|correct)|ok(?:ay)?|sure|confirm(?:ed)?)"
                  r"\b[\s.!]*(?:it is|that'?s (?:right|it|correct)|correct|please)?[\s.!]*$", re.IGNORECASE)
_NO = re.compile(r"^\s*(?:no|n|nope|nah|wrong|incorrect|not (?:right|correct|it)|that'?s not (?:it|right))\b",
                 re.IGNORECASE)


def _yes_no(message: str) -> bool | None:
    """"Is the address …?": True, False, or None when the answer is neither."""
    if _YES.match(message or ""):
        return True
    return False if _NO.match(message or "") else None


def address_confirm(address: Address) -> str:
    return f"Is the address {address.label}?"


def _lookup_reply(draft: dict, field: str, found: Address | None, missing: str) -> list[str]:
    if found is None:
        draft.pop(ADDRESS_LOOKUP, None)
        return [missing]
    draft[ADDRESS_LOOKUP] = {"field": field, "address": dict(found.__dict__), "step": "confirm"}
    return [address_confirm(found)]


def _finish_address(state: GraphState, deps: GraphDeps, draft: dict, pending: dict, unit: str | None) -> dict:
    field = pending["field"]
    postal_field, kind = ADDRESS_FIELDS[field]
    address = Address(**pending["address"])
    draft[field], draft[postal_field] = address.with_unit(unit), address.postal
    for name in (field, postal_field):
        unskip(draft, name)
    draft.pop(ADDRESS_LOOKUP, None)
    if field == "delivery_address":
        draft.pop(TYPING_ADDRESS, None)
    draft["stage"] = resume_stage(draft)
    saved = f"Thanks. The {kind} address is {draft[field]}, Singapore {address.postal}."
    if draft["stage"] == REVIEW_STAGE:  # changed from the review: the updated review, to confirm
        result = _handled(draft, [saved, replies.review(draft)], "address_saved")
        return {**result, "review_version": order_revision(draft)}
    return _handled(draft, [saved, next_question(deps, draft, state)], "address_saved")


def address_turn(state: GraphState, deps: GraphDeps, draft: dict) -> dict | None:
    """the address lookup's turn, or None when the message is for the usual steps."""
    message = state["message"] or ""
    lookup = getattr(deps, "addresses", None)
    location = shared_location(message)
    field = draft.get("stage") if draft.get("stage") in ADDRESS_FIELDS else None
    if location is not None and (field is None or not FIELD_BY_NAME[field].applies(draft)):
        return _handled(draft, [LOCATION_NOT_NOW, next_question(deps, draft, state)], "location_not_now")
    if field is None or draft.get("pending_confirmation"):
        draft.pop(ADDRESS_LOOKUP, None)
        return None
    pending = draft.get(ADDRESS_LOOKUP) if (draft.get(ADDRESS_LOOKUP) or {}).get("field") == field else None
    if location is not None and not in_singapore(location[0], location[1]):  # never sent to OneMap
        draft.pop(ADDRESS_LOOKUP, None)
        return _handled(draft, [OUTSIDE_SINGAPORE], "location_outside_singapore")
    short = short_postal(message) if (pending or {}).get("step") != "unit" else None
    if short is not None:  # "53700": not a Singapore postal code (a bare unit number is read at the unit step)
        draft.pop(ADDRESS_LOOKUP, None)
        return _handled(draft, [NOT_SINGAPORE_POSTAL.format(code=short)], "postal_code_not_singapore")
    if lookup is None:
        return _handled(draft, [LOOKUP_DOWN], "location_without_lookup") if location is not None else None
    code = postal_only(message)
    try:
        if code is not None:
            return _handled(draft, _lookup_reply(draft, field, lookup.postal(code), POSTAL_NOT_FOUND.format(code=code)),
                            "postal_code_looked_up")
        if location is not None:
            latitude, longitude, place = location
            in_place = postal_only(place.rsplit(" ", 1)[-1]) if place else None  # the place's own postal code
            found = (lookup.postal(in_place) if in_place else None) or lookup.location(latitude, longitude)
            return _handled(draft, _lookup_reply(draft, field, found, LOCATION_NOT_FOUND), "location_looked_up")
    except Unavailable as error:
        logger.warning("address_lookup_unavailable reason=%s", str(error)[:80])
        draft.pop(ADDRESS_LOOKUP, None)
        return _handled(draft, [LOOKUP_DOWN], "address_lookup_unavailable")
    if pending is None:
        return None
    if pending["step"] == "confirm":
        answer = _yes_no(message)
        if answer is True:
            draft[ADDRESS_LOOKUP] = {**pending, "step": "unit"}
            return _handled(draft, [ASK_UNIT], "address_confirmed")
        draft.pop(ADDRESS_LOOKUP, None)
        if answer is False:  # no: another postal code, or the address typed
            return _handled(draft, [NOT_THAT_ADDRESS], "address_not_confirmed")
        return None  # something else (a typed address, a question): the usual steps
    if no_unit(message):
        return _finish_address(state, deps, draft, pending, None)
    unit = unit_number(message)
    if unit is not None:
        return _finish_address(state, deps, draft, pending, unit)
    if re.search(r"[a-z]{3}", message, re.IGNORECASE) and re.search(r"\d", message):
        draft.pop(ADDRESS_LOOKUP, None)  # a full address typed instead: the usual steps read it
        return None
    return _handled(draft, [UNIT_AGAIN], "unit_unclear")


def identify_customer(state: GraphState, deps: GraphDeps) -> dict:
    if deps is None or state.get("cso_edit"):  # a CSO's edit is read by understand_message only
        return NOT_HANDLED
    draft = state["order"].to_legacy()
    opening = draft.pop(OPENING_LINE, None)
    if opening:  # the order UI's opening line starts the order; it is never read as an answer
        draft["order_type"] = "MENU"
        draft["stage"] = resume_stage(draft)
        first = replies.sales_manager_signed_in(draft.get("sales_manager_name") or "") \
            if opening == "signed_in" else replies.LETS_START
        return _handled(draft, [first, next_question(deps, draft, state)], f"opening_line_{opening}")
    guarded = _privacy_guard(state, deps, draft)  # first, with or without the customer store
    if guarded is not None:
        return guarded
    if leaves_for_order(state, draft):  # an older New / Existing customer tap: the order starts
        draft.pop(EXPLORE, None)
    elif wants_explore(state, draft):  # the explore node answers, the model is not called
        return {"order": OrderDraft.from_legacy(draft), "customer_handled": False, "exploring": True,
                "trace": [{"node": "identify_customer", "result": "exploring"}]}
    message = (state["message"] or "").strip()
    if draft.get("stage") == dietary.STAGE and message not in {MY_ORDERS_BUTTON, replies.START_NEW_CHIP}:
        try:  # the dietary step's answer, read by rules
            parts, own = dietary.answer(state, deps, draft)
        except FabricConnectionError:
            parts, own = [dietary.MENUS_DOWN], None
        return _with_cso(_handled(draft, parts, "dietary_answered", own), draft, state)
    if dietary.holds(draft, state):  # halal or an allergy asked for at a later step: the order pauses
        parts, own = dietary.hold(draft, state)
        return _with_cso(_handled(draft, parts, "dietary_held", own), draft, state)
    if draft.get(EXPLORED_BUDGET):  # "keep the explored menu, or menus within your budget?"
        try:
            answered = answer_explored_budget(deps, draft, actor_from_state(state), state["message"])
        except FabricConnectionError:
            answered = None
        if answered is not None:
            return _handled(draft, [answered], "explored_budget_answered")
    if draft.get("stage") == "addon":  # a tapped add-on, "how many?" answered, or "Other add-ons"
        try:
            tapped = addon_tap(deps, draft, actor_from_state(state), state["message"])
        except FabricConnectionError:
            tapped = None
        if tapped is not None:
            return _handled(draft, tapped, "addon_tap")
    had_lookup = ADDRESS_LOOKUP in draft
    address = address_turn(state, deps, draft)  # the postal code lookup and shared locations
    if address is not None:
        return address
    # a lookup set aside (an address typed instead) is saved with the order whatever happens next
    unhandled = {"order": OrderDraft.from_legacy(draft), **NOT_HANDLED} if had_lookup and ADDRESS_LOOKUP not in draft \
        else NOT_HANDLED
    if deps.customers is None:
        return unhandled
    if (state["message"] or "").strip() in NEW_OR_EXISTING and draft.get("stage") == "order_type":
        # an older "New customer" / "Existing customer" button starts the order on any channel
        return _handled(draft, begin_order(state, deps, draft), "order_started")
    try:
        if by_number(state.get("channel")):
            return _by_number(state, deps, draft)
        # the web and phone-only calls: nothing to look up; "new order" is still read
        return {"order": OrderDraft.from_legacy(draft), **PASS_ON}
    except sqlite3.Error as error:  # the customer store is optional: the turn goes on as usual
        logger.warning("customer_lookup_failed category=%s", type(error).__name__)
        return unhandled


def customer_router(state: GraphState) -> str:
    if state.get("exploring"):
        return "explore"
    return "persist_turn" if state.get("customer_handled") else "build_context_projection"
