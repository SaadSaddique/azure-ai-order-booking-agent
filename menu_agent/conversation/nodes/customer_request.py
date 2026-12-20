"""Act on what the customer wants about their orders (deterministic).

The model reads the request (``customer_request`` in the understanding proposal); this node decides:

* ``start_new_order``: the current order is set aside (a confirmed one stays as it is) and the channel moves
  to a fresh conversation for the same customer (``new_conversation`` in the response);
* ``continue_unfinished``: the picked (or only) unfinished order is carried into this conversation;
* ``list_my_orders``: the number's latest orders, numbered; 8 at a time,
  sent on WhatsApp as a list with "More orders" and "Start a new order" rows; a tapped row (``order_tapped``, before the model) shows a
  confirmed order's status or continues an unfinished one;
* ``order_details``: one order from that list, read-only;
* the answer to "continue or start new?", with simple rules when the model gave no request.

Earlier orders are found by the WhatsApp number. on the web and on phone-only
calls there is no customer to look up, so only ``start_new_order`` is acted on there.
"""

from __future__ import annotations

import logging
import sqlite3

from ...domain.field_specs import question_for
from ...domain.state import OrderDraft
from ...integrations.storage.sqlite_backend import (
    MY_ORDERS_SHOWN,
    OPEN_STATUSES,
    has_details,
)
from ...presentation import replies
from ...services.customer_session import (
    CUSTOMER_CODE,
    CUSTOMER_ID,
    MORE_ORDERS,
    NEW_ORDER_BUTTON,
    OPEN_ORDER,
    ORDER_KEY,
    ORDERS_PAGE,
    ORDERS_SHOWN,
    PENDING_RESUME,
    START_ASKED,
    STAY_ORDER,
    SWITCH_ORDER,
    SWITCH_PENDING,
    button_request,
    by_number,
    order_key,
    order_row_code,
    resume_choice,
    session_context,
)
from ..state import GraphDeps, GraphState
from .identify_customer import (
    begin_order,
    next_question,
    picked,
    resume_order,
    resume_outcome,
    show_orders,
    with_handoff_status,
)

logger = logging.getLogger(__name__)
_CHOICES = {"continue_unfinished": "continue", "start_new_order": "new"}
ORDERS_SEARCHED = 500  # a code from an older list is looked for among this many of the customer's orders
_NOT_SAVED_WITH_ORDER = {ORDERS_SHOWN, ORDERS_PAGE, PENDING_RESUME, SWITCH_PENDING}


def _result(draft: dict, parts: list[str], result: str, **extra) -> dict:
    return {"order": OrderDraft.from_legacy(draft), "reply_parts": [p for p in parts if p],
            "trace": [{"node": "customer_request", "result": result}], **extra}


def _new_conversation(state: GraphState, deps: GraphDeps, draft: dict) -> dict:
    """Set this order aside (unless it was confirmed) and ask the channel for a fresh conversation."""
    if draft.get("order_status") != "CONFIRMED" and draft.get("order_type"):
        deps.customers.set_session_status(state["session_id"], "SET_ASIDE")
    carried = {key: draft[key] for key in (CUSTOMER_ID, CUSTOMER_CODE) if draft.get(key)}
    parts = [replies.NEW_ORDER_EARLIER_SAVED, question_for("order_type", {})]
    return _result(draft, parts, "new_conversation", new_conversation=carried)


def _page(state: GraphState, deps: GraphDeps, draft: dict, offset: int = 0) -> tuple[list[dict], bool]:
    """up to 8 orders after ``offset`` newer ones, and whether older ones remain."""
    found = deps.customers.orders_for_customer(draft[CUSTOMER_ID], limit=MY_ORDERS_SHOWN + 1, offset=offset)
    return _marked(state, deps, draft, found[:MY_ORDERS_SHOWN]), len(found) > MY_ORDERS_SHOWN


def _orders(state: GraphState, deps: GraphDeps, draft: dict) -> list[dict]:
    """The latest 8, including the order in progress in this conversation (shown as it is now)."""
    return _page(state, deps, draft)[0]


def _marked(state: GraphState, deps: GraphDeps, draft: dict, orders: list[dict]) -> list[dict]:
    with_handoff_status(deps, orders, ask_booking_agent=False)  # the status API only for a tapped order
    for order in orders:
        order["here"] = order["session_id"] == state["session_id"]
        # what the order's row sends (the order here: its state now, which has its key)
        order["row_code"] = order_row_code(order_key(order["session_id"], draft if order["here"] else order["state"]))
        if order["here"] and not order["confirmed"]:
            order["state"] = draft
    show_orders(draft, orders)
    return orders


def _after_list(deps: GraphDeps, draft: dict, state: GraphState) -> str:
    """The order question when nothing started yet; mid-order, no numbered question next to the list."""
    return "" if draft.get("order_type") else next_question(deps, draft, state)


def _list(state: GraphState, deps: GraphDeps, draft: dict, offset: int = 0) -> dict:
    orders, more = _page(state, deps, draft, offset)
    if not orders:
        line = replies.NO_MORE_ORDERS if offset else replies.NO_ORDERS_BY_NUMBER
        return _result(draft, [line, next_question(deps, draft, state)], "orders_listed")
    draft[ORDERS_PAGE] = offset
    # the same orders as a WhatsApp list; the numbered reply is sent instead if the list can't be
    view = {"orders_view": replies.orders_list(orders, page=offset, more=more, open_label=OPEN_ORDER,
                                               more_label=MORE_ORDERS, new_label=NEW_ORDER_BUTTON)}
    unfinished = [o["session_id"] for o in orders if not o["confirmed"] and not o.get("here")]
    if unfinished and not has_details(draft):  # nothing started here: continue one, or a new order
        draft[PENDING_RESUME] = {"unfinished": unfinished}
        text = replies.my_orders(orders, ask=replies.continue_or_new(orders), earlier=bool(offset), more=more)
        return _result(draft, [text], "orders_listed", **view)
    return _result(draft, [replies.my_orders(orders, earlier=bool(offset), more=more),
                           _after_list(deps, draft, state)], "orders_listed", **view)


def order_tapped(state: GraphState, deps: GraphDeps, draft: dict, tap: tuple[str, int | str | None]) -> dict:
    """a row of the orders list, read before the model. A confirmed order shows where it stands; an
    unfinished one carries on (unless another order is in progress here); "More orders" lists the next 8.
    ("Start a new order" is the opening button's text, read as before.)"""
    try:
        if not draft.get(CUSTOMER_ID):
            result = _result(draft, [replies.NO_ORDERS_BY_NUMBER, next_question(deps, draft, state)],
                             "no_orders_yet")
        elif tap[0] == "more":
            offset = int(draft.get(ORDERS_PAGE) or 0) + MY_ORDERS_SHOWN if draft.get(ORDERS_SHOWN) else 0
            result = _list(state, deps, draft, offset)
        else:
            result = _open(state, deps, draft, tap[1])
    except sqlite3.Error as error:  # the customer store is optional: answer with the current question
        logger.warning("order_tap_failed category=%s", type(error).__name__)
        result = _result(draft, [next_question(deps, draft, state)], "not_handled")
    return {**result, "customer_handled": True}


def _by_code(state: GraphState, deps: GraphDeps, draft: dict, code: str) -> dict | None:
    """the order whose row sends this code (made from its ``order_key``): the order here, one from the list
    shown last, else one of the customer's orders (a tap on an older list). None when none of their orders has it
    (confirmed long ago, or not theirs)."""
    if has_details(draft) and order_row_code(order_key(state["session_id"], draft)) == code:
        return {"session_id": state["session_id"], "title": replies.order_title(draft),
                "confirmed": draft.get("order_status") == "CONFIRMED", "reference": draft.get("booking_reference")}
    for order in deps.customers.orders_for_customer(draft[CUSTOMER_ID], limit=ORDERS_SEARCHED):
        if order_row_code(order_key(order["session_id"], order["state"])) == code:
            return {"session_id": order["session_id"], "title": replies.order_title(order["state"]),
                    "confirmed": order["confirmed"], "reference": order.get("booking_reference")}
    return None


def _open(state: GraphState, deps: GraphDeps, draft: dict, key: int | str | None) -> dict:
    order = _by_code(state, deps, draft, key) if isinstance(key, str) else picked(draft, key)
    if order is None:  # not one of the customer's orders now: the latest orders again
        return _list(state, deps, draft)
    order = {**order, "here": order["session_id"] == state["session_id"]}  # this chat's order, now
    if order["confirmed"]:
        return _show_details(state, deps, draft, order)
    if order["here"]:  # (O3): the order already open here
        return _result(draft, [replies.ORDER_IN_THIS_CHAT, next_question(deps, draft, state)], "order_here")
    if has_details(draft):  # (O2): another order is in progress here: switch to the tapped one?
        return _switch_offer(state, deps, draft, order)
    draft.pop(PENDING_RESUME, None)
    draft, parts, result = resume_order(state, deps, draft, order["session_id"])
    return _result(draft, parts, result)


def _switch_offer(state: GraphState, deps: GraphDeps, draft: dict, order: dict) -> dict:
    """"Switch to <tapped order>? Your current order stays saved." On WhatsApp only
    (the number keeps the orders); elsewhere the order in progress is finished first, as before."""
    if not by_number(state.get("channel")):
        return _result(draft, [replies.FINISH_THIS_FIRST, next_question(deps, draft, state)], "continue_busy")
    draft[SWITCH_PENDING] = {"session_id": order["session_id"], "title": order["title"]}
    return _result(draft, [replies.switch_question(replies.order_title(draft), order["title"])], "switch_asked",
                   buttons=[SWITCH_ORDER, STAY_ORDER])


def switch_answered(state: GraphState, deps: GraphDeps, draft: dict, answer: str) -> dict:
    """"Switch to that order": the order in progress is saved as its own set-aside order (in My orders),
    and the tapped one continues in this chat. "Stay on this one": carry on."""
    pending = draft.pop(SWITCH_PENDING)
    try:
        if answer == "stay":
            result = _result(draft, [replies.STAY_ON_ORDER, next_question(deps, draft, state)], "switch_declined")
        else:
            result = _switch(state, deps, draft, pending["session_id"])
    except sqlite3.Error as error:  # nothing was switched: this order carries on
        logger.warning("order_switch_failed category=%s", type(error).__name__)
        result = _result(draft, [next_question(deps, draft, state)], "not_handled")
    return {**result, "customer_handled": True}


def _switch(state: GraphState, deps: GraphDeps, draft: dict, session_id: str) -> dict:
    target = deps.customers.load_session(session_id)
    if not target or target.get("handoff_status") or target.get("session_status") not in OPEN_STATUSES:
        return _result(draft, [replies.ORDER_IS_CONFIRMED, next_question(deps, draft, state)], "not_resumable")
    current = {key: value for key, value in draft.items() if key not in _NOT_SAVED_WITH_ORDER}
    current[ORDER_KEY] = order_key(state["session_id"], draft)  # its rows' code now opens the saved copy
    deps.customers.set_aside_copy(current, context=session_context(state, draft))
    here = {key: draft[key] for key in (CUSTOMER_ID, CUSTOMER_CODE, START_ASKED, "recent_turns") if key in draft}
    resumed, parts, result = resume_order(state, deps, here, session_id)
    return _result(resumed, [replies.switched(replies.order_title(draft)), *parts], f"switched_{result}")


def _details(state: GraphState, deps: GraphDeps, draft: dict, number: int | None) -> dict:
    shown = draft.get(ORDERS_SHOWN) or []
    if not shown:
        return _list(state, deps, draft)
    order = picked(draft, number if number is not None or len(shown) > 1 else 1)
    if order is None:
        return _result(draft, [replies.pick_a_number(len(shown))], "pick_unclear")
    return _show_details(state, deps, draft, order)


def _show_details(state: GraphState, deps: GraphDeps, draft: dict, order: dict) -> dict:
    shown = [o["session_id"] for o in draft.get(ORDERS_SHOWN) or []]
    number = shown.index(order["session_id"]) + 1 if order["session_id"] in shown else None  # or none
    if order.get("here") and not order["confirmed"]:
        saved_state = draft
    else:
        saved_state = (deps.customers.load_session(order["session_id"]) or {}).get("state_json") or {}
    detail = {**order, "state": saved_state, "booking_reference": order.get("reference")}
    with_handoff_status(deps, [detail])
    if not order["confirmed"] and not order.get("here") and not has_details(draft):
        # nothing started here: "yes" now continues this order, not a new one
        draft[PENDING_RESUME] = {"unfinished": [order["session_id"]]}
        return _result(draft, [replies.order_details(number, detail, end=replies.CONTINUE_THIS)], "order_details")
    carry_on = next_question(deps, draft, state) if draft.get("order_type") and not order.get("here") else ""
    return _result(draft, [replies.order_details(number, detail), carry_on], "order_details")


def _continue(state: GraphState, deps: GraphDeps, draft: dict, number: int | None) -> dict:
    chosen = picked(draft, number) if number is not None else None
    if has_details(draft) and chosen and not chosen["confirmed"] and chosen["session_id"] != state["session_id"]:
        return _switch_offer(state, deps, draft, chosen)  # "continue order 2" mid-order
    if has_details(draft):  # only "menu catering" so far: the earlier order may take its place
        return _result(draft, [replies.FINISH_THIS_FIRST, next_question(deps, draft, state)], "continue_busy")
    if number is not None and draft.get(ORDERS_SHOWN):
        order = picked(draft, number)
        if order is None:
            return _result(draft, [replies.pick_a_number(len(draft[ORDERS_SHOWN]))], "pick_unclear")
        if order["confirmed"]:
            return _result(draft, [replies.ORDER_IS_CONFIRMED], "picked_confirmed")
        draft, parts, result = resume_order(state, deps, draft, order["session_id"])
        return _result(draft, parts, result)
    orders = _orders(state, deps, draft)
    unfinished = [o["session_id"] for o in orders if not o["confirmed"]]
    if not unfinished:
        draft.pop(ORDERS_SHOWN, None)
        return _result(draft, [replies.NO_UNFINISHED, next_question(deps, draft, state)], "nothing_to_continue")
    if len(unfinished) == 1:
        draft, parts, result = resume_order(state, deps, draft, unfinished[0])
        return _result(draft, parts, result)
    draft[PENDING_RESUME] = {"unfinished": unfinished}  # the next answer picks one
    return _result(draft, [replies.my_orders(orders, ask=replies.continue_or_new(orders))], "which_one")


def customer_request(state: GraphState, deps: GraphDeps) -> dict:
    draft = state["order"].to_legacy()
    interpretation = state["interpretation"]
    request = interpretation.get("customer_request") or button_request(state["message"])  # the button
    number = interpretation.get("order_number")
    try:
        pending = draft.get(PENDING_RESUME)
        chosen = picked(draft, number)
        if pending and (request == "order_details" or (chosen and chosen["confirmed"])):
            return _details(state, deps, draft, number)  # a look at one order; "continue or new?" stays open
        if pending and request != "list_my_orders":
            choice = _CHOICES.get(request) or (None if number is not None else resume_choice(state["message"]))
            draft, parts, result = resume_outcome(state, deps, draft, pending, choice, number)
            if not parts:  # unclear twice: a new order here; ask the order question
                parts = [replies.STARTED_NEW, next_question(deps, draft, state)]
            return _result(draft, parts, result)
        if request == "start_new_order":
            if not has_details(draft):  # nothing started yet: no need for another conversation
                return _result(draft, begin_order(state, deps, draft), "new_order_here")
            return _new_conversation(state, deps, draft)
        if request in {"continue_unfinished", "list_my_orders", "order_details"}:
            if not by_number(state.get("channel")):  # the web and phone-only calls keep no order list
                return _result(draft, [replies.ORDERS_NOT_HERE, next_question(deps, draft, state)], "orders_not_here")
            if not draft.get(CUSTOMER_ID):  # the number has no customer yet, so no orders
                return _result(draft, [replies.NO_ORDERS_BY_NUMBER, next_question(deps, draft, state)],
                               "no_orders_yet")
        if request == "continue_unfinished":
            return _continue(state, deps, draft, number)
        if request == "list_my_orders":
            return _list(state, deps, draft)
        if request == "order_details":
            return _details(state, deps, draft, number)
    except sqlite3.Error as error:  # the customer store is optional: answer with the current question
        logger.warning("customer_request_failed category=%s", type(error).__name__)
    return _result(draft, [next_question(deps, draft, state)], "not_handled")
