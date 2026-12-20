"""Customer-facing reply templates for the graph path (conversation-quality pass).

Python owns every fact in these replies (validated values, approved catalogue
labels, readiness). Style rules (``conversation-quality/01_CONVERSATION_STYLE_GUIDE.md``):
short sentences, one question per turn, lists on separate lines with "•",
plain words (no "approved", "draft", "verified"), acknowledge then ask.
The browser renders text with ``white-space: pre-wrap``, so line breaks show as-is.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from datetime import date, time
from typing import Any

from ..domain import pricing, validators
from ..domain.addons import MORE, PAGE_SIZE, is_priced, page, price_text
from ..domain.budget import show_budget
from ..domain.catalogue import field_label, identity
from ..domain.context import PERSONAL_FIELDS
from ..domain.field_specs import (
    DIFFERENT_ADDRESS,
    SAME_AS_BILLING,
    TYPING_ADDRESS,
    clock,
    copy_options,
    input_control,
    suggested_time,
)
from ..domain.recommendation import by_category
from ..services.customer_session import NEW_ORDER_BUTTON

BULLET = "•"


def pretty_date(iso: Any) -> str:
    try:
        day = date.fromisoformat(str(iso))
    except ValueError:
        return str(iso)
    return f"{day.strftime('%A')}, {day.day} {day.strftime('%B %Y')}"


def pretty_time(hhmm: Any) -> str:
    try:
        value = time.fromisoformat(str(hhmm))
    except ValueError:
        return str(hhmm)
    hour = value.hour % 12 or 12
    suffix = "am" if value.hour < 12 else "pm"
    return f"{hour}:{value.minute:02d} {suffix}" if value.minute else f"{hour} {suffix}"


def pretty_value(field: str, value: Any) -> str:
    if field in {"event_date", "delivery_date"}:
        return pretty_date(value)
    if field in {"eating_time", "delivery_time_from"}:
        return pretty_time(value)
    if field == "packs_count":
        try:
            return f"{int(value):,} guests"
        except (TypeError, ValueError):
            return str(value)
    if field == "delivery_type":
        return {"DELIVERY": "delivery", "SELF_COLLECT": "self-collection"}.get(str(value), str(value))
    if field == "budget_per_pax":
        return show_budget(value)
    return str(value)


def join_parts(parts: Iterable[str]) -> str:
    """Join reply parts: plain sentences share a line; a part with a list or line break gets its own paragraph."""
    text = ""
    for part in (str(p).strip() for p in parts if p and str(p).strip()):
        if not text:
            text = part
        elif ("\n" in part or "\n" in text.rsplit("\n\n", 1)[-1] or part in OWN_PARAGRAPH
              or text.rsplit("\n\n", 1)[-1] in OWN_PARAGRAPH):
            text += "\n\n" + part
        else:
            text += " " + part
    return text


def bullets(items: Iterable[str], numbered: bool = False) -> str:
    items = [str(i) for i in items]
    return "\n".join(f"{n}. {i}" if numbered else f"{BULLET} {i}" for n, i in enumerate(items, 1))


# --------------------------------------------------------------------------
# Opening, order type and confirmations
# --------------------------------------------------------------------------

OPENING = ("Hi! I'm the catering ordering assistant. We currently offer menu catering: you choose a menu "
           "and dishes, and we prepare them for your event.\n\nShall we start a menu catering order?")
# the WhatsApp opening has a welcome. A first message with order details is acknowledged
# and kept. no channel asks who is ordering (customer or Sales Manager, new or existing).
WHATSAPP_WELCOME = "Hi! Welcome."  # no icons in saved text
# on WhatsApp the number identifies the customer, so the opening asks nothing about
# them: Start a new order / Explore menus, and My orders when the number has a customer.
WHATSAPP_OPENING_BY_NUMBER = (f"{WHATSAPP_WELCOME} I'm your menu assistant: I'll help you choose a menu and dishes "
                              "for your event.\n\nTap Start a new order to begin, or Explore menus to just have a "
                              "look around.")
LETS_START = "Sure, let's start your menu catering order."


def sales_manager_signed_in(name: str) -> str:
    """the order UI's opening line signed a listed Sales Manager in ( line)."""
    who = f", {name}" if name else ""
    return f"Thanks{who}. You're signed in as a Sales Manager, so you'll see the Sales Manager menus."
NO_ORDERS_BY_NUMBER = "I don't see any orders from this WhatsApp number yet."

RESUME_UNCLEAR = "Just to check: shall we continue your unfinished order, or start a new one?"
RESUMED = "Great, let's carry on with your order."
STARTED_NEW = "Sure, let's start a new order. Your unfinished one stays saved in case you need it."
# details given before an order is picked stay in the new order unless an unfinished order
# is picked; then they are added to it, and a value that differs replaces the saved one (said in "Updated …")
STARTED_NEW_WITH_DETAILS = ("Sure, let's go on with a new order with the details you gave. Your unfinished one "
                            "stays saved in case you need it.")
CARRY_ON_WITH_DETAILS = "Let's go on with your new order."
NEW_ORDER_EARLIER_SAVED = "Sure, let's start a new order. Your earlier order stays saved."
START_NEW_CHIP = NEW_ORDER_BUTTON  # the button's text (services.customer_session)
# earlier orders are found by the WhatsApp number only; the web and calls keep no list
ORDERS_NOT_HERE = "I can't look up earlier orders in this chat, so let's carry on here."
NO_UNFINISHED = "I don't see an unfinished order to continue, so let's carry on here."
FINISH_THIS_FIRST = ("We're in the middle of this order now. Say you'd like a new order if you want to start "
                     "another one; this one stays saved.")
MOVED_TO_NEW_ORDER = "Your earlier order was set aside, so I've put this in your new order."
#; its own paragraph, followed by the review with Confirm / change
NO_ADDONS = "There are no add-ons for this menu."
OWN_PARAGRAPH = frozenset({NO_ADDONS})   # parts ``join_parts`` never runs into the sentence before
REVIEW_READY = "Your order is ready to review. Say \"preview\" to see it before you confirm."


_STOPPED_AT = {"menu_group": "choosing the menu type", "menu": "choosing the menu", "dish": "choosing dishes",
               "addon": "add-ons", "complete": "the final check", "packs_count": "number of guests"}


def order_title(state: Mapping[str, Any]) -> str:
    """An order's name in a list: the occasion in the customer's words, then the date."""
    occasion = str(state.get("occasion") or "").strip()
    when = state.get("event_date")
    try:
        day = date.fromisoformat(str(when))
        when = f"{day.day} {day.strftime('%b %Y')}"
    except ValueError:
        when = None
    if occasion:
        return f"{occasion[:1].upper()}{occasion[1:]}" + (f" – {when}" if when else "")
    return f"Order for {when}" if when else "Order"


# whether a confirmed order was sent to the booking system (integrations.booking_handoff statuses)
HANDOFF_SENT = "sent to our booking team"
HANDOFF_SENDING = "being sent to our booking team"
HANDOFF_NOT_SENT = "not yet sent to our booking team"


# where a sent order stands at the booking system, in the customer's words.
BOOKING_CHECKING = "received by our booking team and being checked"
BOOKING_BOOKED = "booked by our booking team"
BOOKING_CONTACT = "our booking team will contact you about it"
_BOOKING_STATUS = {
    "LINE_ITEM_VALIDATING": BOOKING_CHECKING, "NEEDS_REVIEW": BOOKING_CHECKING, "VALIDATED": BOOKING_CHECKING,
    "SUBMITTING": BOOKING_CHECKING, "PENDING_VALIDATION": BOOKING_CHECKING,
    "SUBMITTED": BOOKING_BOOKED,
}
_NOT_A_STATUS = {"NOT_FOUND"}  # the booking system has no order by that number: say only that it was sent


def booking_text(status: Any) -> str | None:
    """The customer's words for a booking system status; any status we don't know means a person will look at it
    (CLARIFICATION_SENT, NEEDS_CLARIFICATION, SUBMISSION_FAILED, RECONCILIATION_REQUIRED, a new one)."""
    if not status or str(status) in _NOT_A_STATUS:
        return None
    return _BOOKING_STATUS.get(str(status), BOOKING_CONTACT)


def handoff_text(order: Mapping[str, Any]) -> str:
    """""when the hand-off status is not known (not wired)."""
    if "handoff" not in order:
        return ""
    if order.get("handoff") == "SENT" and booking_text(order.get("booking_status")):
        return str(booking_text(order.get("booking_status")))
    return {"SENT": HANDOFF_SENT, "PENDING": HANDOFF_SENDING}.get(str(order.get("handoff")), HANDOFF_NOT_SENT)


# the order's details show the status on a line of its own.
# in friendlier words. HANDOFF_SENT here means sent and accepted by the booking system
# but its status unknown (no answer, or 404): only what is sure is said.
_STATUS_LABEL = {
    BOOKING_CHECKING: "Our team is reviewing your order. We'll confirm the booking or get in touch if anything needs "
                      "a change.",
    BOOKING_BOOKED: "Booked! Your order is confirmed.",
    BOOKING_CONTACT: "Our team will contact you about this order.",
    HANDOFF_SENT: "We've received your order and our team will review it shortly.",
    HANDOFF_SENDING: "Being sent to our booking team", HANDOFF_NOT_SENT: "Not yet sent to our booking team"}


def status_label(order: Mapping[str, Any]) -> str:
    """"Our team is reviewing your order. …", "Booked! …", …; "Confirmed" when the hand-off
    isn't wired."""
    text = handoff_text(order)
    return _STATUS_LABEL.get(text, text[:1].upper() + text[1:]) if text else "Confirmed"


def _order_facts(order: Mapping[str, Any]) -> list[str]:
    """Guests and where the order stands ("120 guests", "Not finished (stopped at dishes)")."""
    state = order.get("state") or {}
    guests = state.get("packs_count")
    if order["confirmed"]:
        status = f"Confirmed ({order['booking_reference']})" if order.get("booking_reference") else "Confirmed"
        status += f", {handoff_text(order)}" if handoff_text(order) else ""
    elif order.get("here"):
        status = "In progress in this chat"
    else:
        stage = state.get("stage")
        stopped = _STOPPED_AT.get(stage) or (field_label(stage) if stage else None)
        status = "Not finished" + (f" (stopped at {stopped})" if stopped else "")
    return [p for p in (f"{guests} guests" if guests else "", status) if p]


def _order_line(number: int, order: Mapping[str, Any]) -> str:
    return " · ".join([f"{number}. {order_title(order.get('state') or {})}", *_order_facts(order)])


# "My orders" on WhatsApp as a list to tap: 8 orders (the occasion as the row title;
# date, guests and where it stands below), "More orders" for the next 8 and "Start a new order". The reply keeps
# the numbered text (sent instead if the list can't be).
ORDERS_LIST_TAP = ("Tap an order: a confirmed one shows where it stands, and an unfinished one carries on from "
                   "where you stopped.")
ORDERS_LIST_MORE = "Tap More orders to see earlier ones."
ORDERS_LIST_NEW = "Or tap Start a new order."
NO_MORE_ORDERS = "There are no earlier orders to show."
ORDER_IN_THIS_CHAT = "That's the order we're working on in this chat."
# another unfinished order tapped while one is in progress
STAY_ON_ORDER = "Sure, let's carry on with this order."


def switch_question(current: str, target: str) -> str:
    return f"We're working on your order {current}. Switch to {target}? Your current order stays saved."


def switched(saved: str) -> str:
    return f"Done. Your order {saved} is saved in My orders."


def _order_row(order: Mapping[str, Any]) -> dict:
    """A list row: the occasion as its title (24 characters), the date, guests and status below (72)."""
    state = order.get("state") or {}
    occasion = str(state.get("occasion") or "").strip()
    if not occasion:  # "Order for 25 Jan 2027"
        return {"title": order_title(state), "facts": _order_facts(order)}
    day = order_title({"event_date": state.get("event_date")}).removeprefix("Order for ")
    return {"title": f"{occasion[:1].upper()}{occasion[1:]}",
            "facts": [*([day] if state.get("event_date") and day != "Order" else []), *_order_facts(order)]}


def orders_list(orders: list[dict], *, page: int, more: bool, open_label: str, more_label: str,
                new_label: str) -> dict:
    """The orders as a WhatsApp list block (``choice_cards``, level "order"): row ``value`` is what a tap sends
    ("Open order 3", by its number in this list), ``body`` the short text above the list."""
    count = len(orders)
    if page:
        head = f"Here {'is 1 more order' if count == 1 else f'are {count} more orders'}."
    else:
        head = f"Here {'is your latest order' if count == 1 else f'are your latest {count} orders'}."
    # the row sends the order's code (``row_code``), so a tap on this list later still opens this order
    cards = [{"value": f"{open_label}{o.get('row_code') or n}", **_order_row(o)} for n, o in enumerate(orders, 1)]
    if more:
        cards.append({"value": more_label, "title": more_label, "facts": ["Your earlier orders"]})
    cards.append({"value": new_label, "title": new_label, "facts": ["A new catering order"]})
    body = " ".join([head, ORDERS_LIST_TAP, *([ORDERS_LIST_MORE] if more else []), ORDERS_LIST_NEW])
    return {"type": "choice_cards", "level": "order", "body": body, "cards": cards}


def my_orders(orders: list[dict], *, welcome: str | None = None, ask: str | None = None, earlier: bool = False,
              more: bool = False) -> str:
    """The customer's latest orders, numbered, newest first. ``earlier`` for a "More orders"
    page, ``more`` when older ones remain."""
    if not orders:
        return NO_ORDERS_BY_NUMBER
    count = len(orders)
    if earlier:
        head = f"Here {'is 1 more order' if count == 1 else f'are {count} more orders'}:"
    else:
        head = f"Here {'is your latest order' if count == 1 else f'are your latest {count} orders'}:"
    lines = [f"{welcome} {head}" if welcome else head, *(_order_line(n, o) for n, o in enumerate(orders, 1))]
    if ask is None:
        ask = (f'Say "order {1 if count == 1 else 2}" (or its name) to see the details'
               + (", or \"continue\" with its number to carry on with an unfinished one." if
                  any(not o["confirmed"] and not o.get("here") for o in orders) else "."))
    return "\n".join([*lines, "", ask, *(['Say "more orders" to see earlier ones.'] if more else [])])


def continue_or_new(orders: list[dict]) -> str:
    """After the list on welcome back: which unfinished one to continue, or a new order."""
    unfinished = [n for n, o in enumerate(orders, 1) if not o["confirmed"]]
    if len(unfinished) == 1:
        return f"Shall we continue order {unfinished[0]}, or start a new order?"
    return ("Say the number of the unfinished order you'd like to continue "
            f"({', '.join(map(str, unfinished))}), or say \"new order\" to start a new one.")


def new_with_details_or_continue(orders: list[dict]) -> str:
    """details were given before the ID, so a new order keeps them; or an unfinished order is continued."""
    unfinished = [n for n, o in enumerate(orders, 1) if not o["confirmed"]]
    if len(unfinished) == 1:
        return f"Shall we start a new order with the details you just gave, or continue order {unfinished[0]}?"
    return ("Shall we start a new order with the details you just gave, or continue one of your unfinished orders "
            f"({', '.join(map(str, unfinished))})? Please say its number.")


def resume_chips(shown: list[dict]) -> list[str]:
    """buttons for "continue or new?": a new order, then each unfinished order in the list by its number."""
    return [START_NEW_CHIP, *(f"Continue order {n}" for n, o in enumerate(shown, 1) if not o.get("confirmed"))]


def _hide_email(value: Any) -> str:
    name, _, domain = str(value).partition("@")
    return f"{name[:1]}***@{domain}" if domain else "***"


def _hide_phone(value: Any) -> str:
    digits = "".join(ch for ch in str(value) if ch.isdigit())
    return f"****{digits[-4:]}" if len(digits) > 4 else "****"


def order_details(number: int | None, order: Mapping[str, Any], end: str | None = None) -> str:
    """One saved order, read-only. Email and phone are partly hidden: anyone holding the phone
    can ask for it."""
    state = dict(order.get("state") or {})
    if state.get("customer_email"):
        state["customer_email"] = _hide_email(state["customer_email"])
    if state.get("delivery_phone"):
        state["delivery_phone"] = _hide_phone(state["delivery_phone"])
    body = review(state).split("\n")[1:-2]  # without the "please check" heading and the confirm line
    if order.get("confirmed"):  # the confirmation number and the status on lines of their own
        reference = f"Confirmation number: {order['booking_reference']}\n" if order.get("booking_reference") else ""
        status = f"{reference}Status: {status_label(order)}"
        closing = "This order is confirmed, so it can't be changed here."
    elif order.get("here"):
        status, closing = "In progress in this chat.", "We're working on this order now."
    else:
        status, closing = "Not finished yet.", f'Say "continue order {number}" to carry on with it.'
    header = f"Order {number}: {order_title(state)}" if number else f"Your order: {order_title(state)}"
    return "\n".join([header, status, *body, "", end or closing])


def pick_a_number(count: int) -> str:
    return "Which order do you mean? Please say its number" + (f" (1 to {count})." if count > 1 else ".")


def date_passed(old: Any) -> str:
    return f"The date of this order ({pretty_date(old)}) has already passed, so we need a new date."


CONTINUE_THIS = "Shall we continue this order, or start a new one?"
ORDER_IS_CONFIRMED = "That order is already confirmed, so it can't be continued or changed."
WHICH_TO_CONTINUE = "Which order shall we continue? Please say its number."


NO_BILLING_ADDRESS = "I don't have a billing address for this order yet, so please give the delivery address."
ORDER_TYPE_DECLINED = ("No problem. Whenever you'd like to plan catering, just say \"start an order\". "
                       "I'm also happy to answer questions about our menus.")
# "No, thanks" right after starting an order
ORDER_NOT_STARTED = ("No problem, nothing has been ordered. Whenever you'd like to plan catering, just say "
                     "\"start an order\".")
ORDER_NOT_STARTED_EXPLORE = "You can also tap Explore menus to have a look around."
ORDER_TYPE_EXPLAINED = ("Menu catering is the only kind of order I can arrange here: you pick one of our menus "
                        "and the dishes you like. Shall we start one?")


_TEXT_CONFIRM = {"customer_name": "the name for the order", "billing_attention": "the billing attention",
                 "billing_address": "the billing address",
                 "occasion": "the occasion", "delivery_address": "the delivery address",
                 "delivery_attention": "the delivery contact", "special_instruction": "the note"}


# Our own generic validator texts (not customer input): replaced by a friendly retry. Precise reasons
# ("November 2026 has 30 days", "after the eating time", "Skip isn't available") are kept as they are.
_GENERIC_PROBLEMS = ("Please answer", "Please choose", "Please provide", "That is not a valid",
                     "Sorry, I didn't quite catch")
_EXAMPLES = {"event_date": "", "delivery_date": "", "eating_time": "7:30 pm",  # dates: validators.example_date
             "delivery_time_from": "7:30 pm", "packs_count": "40", "delivery_postal_code": "018989",
             "billing_postal_code": "018989",
             "customer_email": "name@example.com", "budget_per_pax": "20 or 20-25"}


def is_generic_problem(problem: str | None) -> bool:
    """Our own generic validator wording (the question that follows already says what is needed)."""
    return not problem or problem.startswith(_GENERIC_PROBLEMS)


# say which date or time is being checked ("Did you mean 10 December?" for the collection date
# was read as the event date); the event date keeps the plain "Did you mean …?"
_CONFIRM_WHAT = {"delivery_date": "delivery or collection date",
                 "eating_time": "eating time", "delivery_time_from": "delivery or collection time"}


# the model judged the words given as the name not a name (greetings and questions are answered
# as such by the conversation, so they need no reason here)
NOT_A_NAME_REASONS = {"role": "That looks like a role, not a name.", "other": "That doesn't look like a name."}
NOT_AN_OCCASION = "That doesn't look like an occasion."  #; the question says it is optional


def confirm_value(field: str, value: Any, attempts: int = 1, kept: Any = None) -> str:
    """Natural confirmation of an interpreted value (never applied until the customer agrees). ``kept``: what the
    customer typed, kept on "No" (a suggested email)."""
    if field == "customer_email" and kept:
        return f"Did you mean {value}? Reply Yes to use it, or No to keep {kept}."
    if field == "packs_count":
        return (f"Just to check: {pretty_value(field, value)}? That's a large order. "
                "Reply Yes to keep it, or tell me the right number.")
    if field in _TEXT_CONFIRM:  # a tidied free-text value: show it exactly as it would be saved
        return f'Just to check: should I note {_TEXT_CONFIRM[field]} as "{value}"? Reply Yes, or tell me the right one.'
    what = _CONFIRM_WHAT.get(field)
    text = (f"For the {what}, did you mean {pretty_value(field, value)}?" if what
            else f"Did you mean {pretty_value(field, value)}?")
    if attempts >= 2:
        example = (f"for example {validators.example_date()}" if field in {"event_date", "delivery_date"}
                   else "for example 7:30 pm")
        text += f" If not, please type it again, {example}."
    return text


def asked_again(question: str) -> str:
    return f"No problem. {question}"



_UNCLEAR = ("Sorry, I didn't quite catch that.", "Sorry, I still couldn't read that.", "Hmm, that didn't work either.")


def unclear_lead(field: str, attempts: int, message: str = "") -> str:
    """what comes before the question again when an answer couldn't be read:
    the specific reason when we know it (a date without a year, "next Friday"), else a plain "didn't catch that"
    worded differently each time."""
    if field in {"event_date", "delivery_date"}:
        problem = validators.date_wording_problem(message)
        if problem:
            return problem if attempts < 2 else f"Still not quite. {problem}"
    return _UNCLEAR[min(attempts, 3) - 1]


def example_for(field: str) -> str:
    """"For example: …." after a question asked again, for the fields that have an example."""
    if field not in _EXAMPLES:
        return ""
    return f" For example: {_EXAMPLES[field] or validators.example_date()}."


def retry(field: str, problem: str, question: str, attempts: int = 1) -> str:
    """One friendly retry: the reason (only when it is specific), the question again, and an example
    from the second failed attempt on. Repeated failures are worded differently each time."""
    if "\n• " in (problem or ""):  # the reason with its own small form; the question is not repeated
        return problem if attempts < 2 else f"Still not quite. {problem}"
    generic = is_generic_problem(problem)
    if generic and field == "packs_count":  # "-5", "2.5", "20 to 30": say what a valid count is
        reason = "The guest count needs to be a positive whole number, like 40."
    elif generic:
        reason = ("Sorry, I didn't catch that.", "Sorry, I still couldn't read that.",
                  "Hmm, that didn't work either.")[min(attempts, 3) - 1]
    else:
        reason = problem if attempts < 2 else f"Still not quite. {problem}"
    example = ""
    if attempts >= 2 and field in _EXAMPLES and "for example" not in reason.lower():
        example = f" For example: {_EXAMPLES[field] or validators.example_date()}."
    return f"{reason} {question}{example}"


# --------------------------------------------------------------------------
# Acknowledgement of what was understood this turn
# --------------------------------------------------------------------------

_ACK_FIELDS = ("occasion", "event_date", "packs_count", "eating_time", "budget_per_pax", "delivery_type",
               "delivery_date",
               "delivery_time_from")


ACK_THANKS = "Thanks."


def acknowledge(applied: Iterable[str], draft: Mapping[str, Any]) -> str:
    """'Great: wedding, Wednesday, 23 December 2026, 30 guests.' (non-personal fields only)."""
    shown = [pretty_value(f, draft.get(f)) for f in _ACK_FIELDS if f in set(applied) and draft.get(f) not in (None, "")]
    if not shown:
        return ACK_THANKS if applied else ""
    return "Great: " + ", ".join(shown) + "."


# --------------------------------------------------------------------------
# Catalogue steps
# --------------------------------------------------------------------------


def _labels(records: Iterable[Mapping[str, Any]]) -> list[str]:
    return [str(r.get("reference_label") or r.get("reference_code")) for r in records]


def premium_tag(dish: Mapping[str, Any]) -> str:
    """"Premium +$0.50/guest" for a dish with an extra charge, else ""."""
    charge = pricing.premium_charge(dish)
    return f"Premium +{pricing.show(charge)}/guest" if charge else ""


def dish_with_tag(dish: Mapping[str, Any]) -> str:
    name = str(dish.get("reference_label") or dish.get("reference_code"))
    tag = premium_tag(dish)
    return f"{name} ({tag})" if tag else name


def addon_labels(addons: Iterable[Any]) -> list[str]:
    """"Big Huat Kueh (600g) × 2" for each chosen add-on."""
    return [f"{a.get('reference_label') or a.get('reference_code')} × {pricing.addon_quantity(a)}"
            for a in addons if isinstance(a, Mapping) and pricing.addon_quantity(a) > 0]


def suggested_line(noun: str, occasion: str | None = None, guests: int | None = None) -> str:
    """The line above the suggested groups or menus (no word "Recommended").

    "These menus suit your birthday party for 40 guests:" / "Suggested menu groups for your birthday party
    (40 guests):"; just "Suggested menus:" when nothing about the order is known yet."""
    if noun == "menus" and (occasion or guests):
        whom = f"your {occasion}" if occasion else f"{guests} guests"
        return f"These menus suit {whom}{f' for {guests} guests' if occasion and guests else ''}:"
    about = f" for your {occasion}" if occasion else ""
    count = f"{guests} guests" if guests else ""
    if about and count:
        count = f" ({count})"
    elif count:
        count = f" for {count}"
    return f"Suggested {noun}{about}{count}:"


# test run: customers read "MINI_TAKEAWAY" and "PREMIUM_CATEGORY". A group's name as written to the
# customer (the catalogue name, and matching, are unchanged).
GROUP_NAMES = {"PREMIUM": "Premium", "CORPORATE": "Corporate", "FESTIVE_TKY": "Festive Takeaway",
               "MINI_TAKEAWAY": "Mini Buffet / Party Sets"}  # shown name only
# other names a customer may type for a group (its shown name, the old one): matched, never shown
GROUP_ALIASES = {"MINI_TAKEAWAY": ("Mini Buffet / Party Sets", "Mini Buffet Party Sets", "Mini Buffets", "Mini Buffet",
                                   "Party Sets", "Party Set", "Mini Takeaway")}


def group_aliases(record: Mapping[str, Any]) -> tuple[str, ...]:
    """the names a group is also known by (customer-facing only; its code and label stay as they are)."""
    return GROUP_ALIASES.get(str(record.get("reference_code") or "").strip().upper(), ())
_KEEP_CAPS = {"BBQ", "CNY", "VIP", "HQ", "DIY", "ALC", "GEBIZ"}  # kept in capitals in a group name


def group_name(record: Mapping[str, Any]) -> str:
    code = str(record.get("reference_code") or "").strip().upper()
    if code in GROUP_NAMES:
        return GROUP_NAMES[code]
    name = str(record.get("reference_label") or record.get("reference_code") or "")
    if "_" not in name and not name.isupper():  # "BUFFET" too, not only "MINI_TAKEAWAY"
        return name
    return " ".join(w if w in _KEEP_CAPS else w.capitalize() for w in name.replace("_", " ").split())


def choice_step(title: str, records: list[Mapping[str, Any]], recommended: list[Mapping[str, Any]],
                why: str, ask: str, limit: int = 12,
                details: Callable[[Mapping[str, Any]], str] | None = None, more: str | None = None,
                lead: str | None = None, name: Callable[[Mapping[str, Any]], str] | None = None) -> str:
    """Suggested options first (with a short reason), then the rest, with a "show more" hint.

    ``details`` adds catalogue facts after a label, e.g. "KIDS PARTY A — $22/pax · min 30 guests".
    ``more``: list only the suggested options, then this line instead of the rest.
    ``lead``: the line above the suggestions (``suggested_line``); default "Suggested<why>:".
    """
    heading = lead or f"Suggested{why}:"
    def key(record: Mapping[str, Any]) -> tuple:
        return (record.get("reference_code"), record.get("parent_code"), record.get("reference_label"))

    def show(record: Mapping[str, Any]) -> str:
        shown = name(record) if name else str(record.get("reference_label") or record.get("reference_code"))
        extra = details(record) if details else ""
        return f"{shown} — {extra}" if extra else shown

    if more is not None and recommended:
        lines = [title, heading, bullets(show(r) for r in recommended), more, ask]
        return "\n".join(line for line in lines if line)
    picked = {key(r) for r in recommended}
    if len(picked) >= len(records):
        picked = set()  # recommending everything says nothing
    lines = [title]
    others = [show(r) for r in records if key(r) not in picked]
    if picked:
        lines += [heading, bullets(show(r) for r in recommended if key(r) in picked)]
        if others:
            lines.append("Also available:")
    lines.append(bullets(others[:limit]))
    if len(others) > limit:
        lines.append(f"…and {len(others) - limit} more (say \"show more\").")
    lines.append(ask)
    return "\n".join(line for line in lines if line)


def _numbered(records: Iterable[Mapping[str, Any]], numbers: Mapping[Any, int]) -> list[str]:
    """"12. Fried Rice" for each dish (premium dishes carry their tag)."""
    return [f"{numbers[identity(r)]}. {dish_with_tag(r)}" if identity(r) in numbers else dish_with_tag(r)
            for r in records]


SUGGESTED_MARK, CHOSEN_MARK = "(suggested)", "(chosen)"  # words, no emoji


def _of(count: int, limit: int | None) -> str:
    return f"{count} of {limit}" if limit else str(count)


def dish_step(menu_label: str, available: list[Mapping[str, Any]], selected: list[Mapping[str, Any]],
              suggested: list[Mapping[str, Any]] | None = None, occasion: str | None = None,
              intro: str | None = None, sections: list[tuple[str, list[Mapping[str, Any]]]] | None = None,
              describe: Callable[[Mapping[str, Any]], str] | None = None, limit: int | None = None) -> str:
    """The dish step. every dish numbered, one per line, under its category (as the web
    chat's picker groups them), so the customer can answer with numbers. a suggested
    dish is marked in the list itself (no separate lines repeating the numbers), with how many the menu takes
    (``limit``). the marks are words, "(suggested)" and "(chosen)", not stars. ``describe`` is kept for callers; the numbered lines carry the premium tags."""
    numbers = {identity(r): n for n, r in enumerate(
        [r for _, group in sections for r in group] if sections else available, 1)}
    chosen = {identity(r) for r in selected}
    tipped = {identity(r) for r in suggested or []}

    def line(record: Mapping[str, Any]) -> str:
        mark = CHOSEN_MARK if identity(record) in chosen else SUGGESTED_MARK if identity(record) in tipped else ""
        return f"{_numbered([record], numbers)[0]} {mark}".rstrip()

    lines = [intro or f"Here's what's on {menu_label}:"]
    if limit:
        lines.append(f"Choose up to {limit} dishes.")
    for name, records in sections or [("", available)]:
        lines += ["", *([name] if name else []), *(line(r) for r in records)]
    legend = (["Suggested" + (f" for your {occasion}" if occasion else "") + ", not added yet."]
              if suggested and not tipped <= chosen else [])
    legend += [f"Chosen: {_of(len(selected), limit)}."] if selected else []
    lines += ["", *legend] if legend else []
    options = ["say \"add the suggestions\""] if suggested and not tipped <= chosen else []
    options += ["say \"done\" when you're finished"] if selected else []
    lines += ["", DISH_HOW + (", or " + " or ".join(options) if options else "") + "."]
    return "\n".join(lines)


DISH_HOW = "Reply with the numbers of the dishes you'd like (for example 1, 4, 7)"



ADDON_QUESTION = "Would you like any add-ons? They are priced per item."
NO_ADDONS_CHIP, ADDONS_DONE = "No add-ons", "Done"  # the add-on step's buttons
ADDON_HOW = ('Reply with the numbers you\'d like, e.g. "{example}", or "{example} x 2" for two of item {example}; or '
             'tap "No add-ons" to review your order.')  # the item's number first, then how many
OTHER_ADDONS = "Other add-ons"  # back to the add-on categories (WhatsApp list row)


def addon_step(categories: list[Any], chosen: list[Mapping[str, Any]], category: Any = None,
               intro: str | None = None, page_number: int = 0) -> str:
    """The add-on step: the categories, or one category's items with prices; then what is chosen so
    far. ``categories`` are ``domain.addons.Category``.

    a category's items are numbered from 1 (a number means the item of the category on
    screen), shown 10 at a time with "More" for the next ones, priced items first, by their clean names."""
    category = category if category is not None or len(categories) != 1 else categories[0]
    picked = addon_labels(chosen)
    so_far = "Add-ons so far: " + (", ".join(picked) if picked else "none")
    lines = [intro or ADDON_QUESTION] if intro != "" else []  # "": the category heading opens the reply
    if category is None:  # several categories: which one to open
        lines += ["Add-on categories:", bullets([_category_line(c) for c in categories]),
                  "Tap a category to see its items and prices.", "", so_far]
        return "\n".join(lines)
    first, shown, more = page(category, page_number)
    total = len(category.items)
    heading = (f"{category.name} add-ons ({first}–{first + len(shown) - 1} of {total}):" if total > PAGE_SIZE
               else f"{category.name} add-ons:")
    lines.append(heading)
    on_request = False
    for n, item in enumerate(shown):  # priced items with their price, then the ones on request under a heading
        if not is_priced(item) and not on_request:
            on_request = True
            lines += ["", "Price on request (our team will confirm):"]
        lines.append(f"{first + n}. {item.get('reference_label')}" + ("" if on_request else f" – {price_text(item)}"))
    if more:
        lines.append(f'Tap "{MORE}" for the next {min(PAGE_SIZE, total - first - len(shown) + 1)}.')
    example = first
    lines += ["", so_far, ADDON_HOW.format(example=example) if not picked else
              f'Add more by number (e.g. "{example} x 2" for two of item {example}), open another category, or tap '
              '"Done".']
    return "\n".join(lines)


def _category_line(category: Any) -> str:
    """"Christmas — 47 items (2 with a price)"."""
    priced = sum(1 for item in category.items if is_priced(item))
    count = f"{len(category.items)} item{'s' if len(category.items) != 1 else ''}"
    note = "all with a price" if priced == len(category.items) else (f"{priced} with a price" if priced else
                                                                    "prices on request")
    return f"{category.name} — {count} ({note})"


def addon_quantity_question(name: str, price: str | None, minimum: int) -> str:
    """after an add-on is tapped in the WhatsApp list, how many. typed, with no number buttons."""
    each = f" They're {price} each." if price else " Our team will confirm the price."
    least = f" The minimum is {minimum}." if minimum > 1 else ""
    return f"How many {name}?{each}{least} Please type the number."


def addons_added(changed: list[str]) -> str:
    """the short reply after picking add-ons."""
    return (f"Added: {', '.join(changed)}.\n"  # the list comes again, so the next one is one tap
            'Pick another add-on from the list (or type its number), open another category, or tap "Done" to '
            'review your order.')


# --------------------------------------------------------------------------
# Review
# --------------------------------------------------------------------------

_SECTIONS = (
    ("Customer", (("customer_name", "Name"), ("customer_email", "Email"), ("contact_type", "Ordering as"))),
    ("Event", (("occasion", "Occasion"), ("event_date", "Date"), ("packs_count", "Guests"),
               ("eating_time", "Eating time"), ("budget_per_pax", "Budget"))),
    ("Billing", (("billing_attention", "Attention"), ("billing_phone", "Phone"), ("billing_address", "Address"),
                 ("billing_postal_code", "Postal code"))),
    ("Delivery", (("delivery_type", "Fulfilment"), ("delivery_date", "Delivery date"),
                  ("delivery_time_from", "Delivery time"),
                  ("delivery_address", "Delivery address"), ("delivery_postal_code", "Postal code"),
                  ("delivery_attention", "Contact"), ("delivery_phone", "Phone"), ("lift_available", "Lift"),
                  ("special_instruction", "Notes"))),
)


def _show(field: str, value: Any) -> str | None:
    if value in (None, "", []):
        return None
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if field == "contact_type":
        return {"PERSON": "Individual", "COMPANY": "Company"}.get(str(value), str(value))
    if field == "delivery_type":
        return {"DELIVERY": "Delivery", "SELF_COLLECT": "Self-collection"}.get(str(value), str(value))
    if field == "packs_count":
        return f"{int(value):,}" if str(value).isdigit() else str(value)
    return pretty_value(field, value)


# self-collection is not asked a time; the team decides it and tells the customer
COLLECTION_TIME_BY_TEAM = "our team will let you know"


def review(draft: Mapping[str, Any]) -> str:
    lines = ["Here's your order. Please check it:"]
    for title, fields in _SECTIONS:
        heading = "Collection" if title == "Delivery" and draft.get("delivery_type") == "SELF_COLLECT" else title
        skipped = set(draft.get("skipped_fields") or [])
        if heading == "Collection":
            fields = [(f, lab.replace("Delivery", "Collection")) for f, lab in fields]
        rows = [(lab, "Skipped" if f in skipped and draft.get(f) in (None, "") else _show(f, draft.get(f)))
                for f, lab in fields]
        if heading == "Collection" and not draft.get("delivery_time_from"):  # not asked; the team says
            rows = [(lab, COLLECTION_TIME_BY_TEAM if f == "delivery_time_from" else val)
                    for (f, _), (lab, val) in zip(fields, rows, strict=True)]
        rows = [f"{BULLET} {lab}: {val}" for lab, val in rows if val is not None]
        if rows:
            lines += ["", heading, *rows]
    menu = (draft.get("menu_record") or {}).get("reference_label") or draft.get("menu")
    group = (draft.get("menu_group_record") or {}).get("reference_label") or draft.get("menu_group")
    dishes = [dish_with_tag(d) for d in draft.get("dishes") or [] if isinstance(d, Mapping)]
    # readable menu and group names, and the dishes one per line
    menu = group_name({"reference_label": menu}) if menu else menu
    group = group_name({"reference_code": draft.get("menu_group"), "reference_label": group}) if group else group
    lines += ["", "Menu & dishes", f"{BULLET} Menu: {menu or 'not chosen'}" + (f" ({group})" if group else "")]
    lines += ([f"{BULLET} Dishes ({len(dishes)}):", *(f"– {d}" for d in dishes)] if dishes
              else [f"{BULLET} Dishes: none selected"])
    addons = addon_labels(draft.get("addons") or [])
    if addons:
        lines.append(f"{BULLET} Add-ons ({len(addons)}): {', '.join(addons)}")
    lines += price_section(draft)
    lines += ["", "Reply Confirm to place the order, or tell me what to change."]
    return "\n".join(lines)


def price_section(draft: Mapping[str, Any]) -> list[str]:
    """The estimate on the review (rows, GST and add-ons): worked out by
    ``domain.pricing``, never by the model. Premium dishes are one row without dish names; add-ons are
    priced per item, one row each. Nothing is ever shown as "$0.00", except delivery fee decided by the team."""
    estimate = pricing.estimate(draft)
    if estimate is None:
        return []
    rows = ["", "Price estimate"]
    menu = estimate.menu_line
    record = draft.get("menu_record") or {}
    set_price = pricing.money(record.get("price")) if pricing.is_package(record) else None
    if menu:
        rows.append(f"{BULLET} Menu: {pricing.show(menu.unit_price)} per guest")
    elif set_price:  # test run: the card says $158, so the review says it too (a set, not per guest)
        rows.append(f"{BULLET} Menu: {pricing.show(set_price)} per set (our team will confirm how many sets "
                    "you need, so it is not in the total yet)")
    else:
        rows.append(f"{BULLET} Menu: price on request (our team will confirm it)")
    rows.append(f"{BULLET} Guests: {estimate.guests:,}")
    if menu:
        extra_guests = " + " in menu.detail
        rows.append(f"{BULLET} Menu total: " + (f"{menu.detail} = " if extra_guests else "")
                    + pricing.show(menu.total))
    premium = estimate.premium_lines
    if premium:
        rows.append(f"{BULLET} Premium dishes ({len(premium)}): +{pricing.show(estimate.premium_per_guest)} per guest "
                    f"× {estimate.guests:,} = {pricing.show(estimate.premium_total)}")
    for line in estimate.addon_lines:
        rows.append(f"{BULLET} Add-on, {line.label} × {line.quantity}: {pricing.show(line.total)}")
    for unpriced in estimate.unpriced_addons:
        rows.append(f"{BULLET} Add-on, {unpriced}: price on request")
    if estimate.lines:  # never "$0.00" for an order whose menu has no price yet
        rows += [f"{BULLET} Subtotal: {pricing.show(estimate.subtotal)}", *fee_rows(estimate),
                 f"{BULLET} GST ({pricing.gst_percent()}): {pricing.show(estimate.gst)}",
                 f"{BULLET} {total_label(estimate)}: {pricing.show(estimate.total)}"]
    else:
        rows += fee_rows(estimate)
    return rows


DELIVERY_FEE = "Delivery fee"
FEE_BY_TEAM = "(to be decided by our team)"


def fee_rows(estimate: pricing.Estimate) -> list[str]:
    """the menu's delivery fee (a delivery only; "$0.00 (to be decided by our team)" when
    the menu has none), then no-lift surcharge; both after the subtotal, with GST charged on them."""
    rows = []
    if estimate.delivery_fee is not None:
        fee = pricing.show(estimate.delivery_fee)
        rows.append(f"{BULLET} {DELIVERY_FEE}: {fee}" + ("" if estimate.delivery_fee else f" {FEE_BY_TEAM}"))
    return rows + no_lift_rows(estimate)

# a price question gets the breakdown, line by line, with the same numbers as the review
PRICE_TOO_EARLY_MENU = ("The price depends on the menu you choose (menus are priced per guest), so I'll show the full "
                        "breakdown once you've picked a menu.")
PRICE_TOO_EARLY_GUESTS = "I'll show the full price breakdown once I know how many guests to cater for."


def price_breakdown(draft: Mapping[str, Any]) -> str:
    """the menu × guests, premium dishes, each add-on, subtotal, GST, total and the delivery fee note;
    worked out by ``domain.pricing``, never by the model. Too early: what is still needed."""
    estimate = pricing.estimate(draft)
    record = draft.get("menu_record") or {}
    if estimate is None:
        return PRICE_TOO_EARLY_MENU if not record else PRICE_TOO_EARLY_GUESTS
    name = group_name({"reference_label": record.get("reference_label") or draft.get("menu") or "Menu"})
    menu = estimate.menu_line
    set_price = pricing.money(record.get("price")) if pricing.is_package(record) else None
    lines = ["Here's the price breakdown:"]
    if menu:
        math = menu.detail if " + " in menu.detail else f"{pricing.show(menu.unit_price)} per guest × {estimate.guests:,} guests"
        lines.append(f"{BULLET} {name}: {math} = {pricing.show(menu.total)}")
    elif set_price:
        lines.append(f"{BULLET} {name}: {pricing.show(set_price)} per set (our team will confirm how many sets, "
                     "so it is not in the total yet)")
    else:
        lines.append(f"{BULLET} {name}: price on request (our team will confirm it)")
    premium = estimate.premium_lines
    if premium:
        names = ", ".join(line.label for line in premium)
        lines.append(f"{BULLET} Premium dishes ({names}): +{pricing.show(estimate.premium_per_guest)} per guest × "
                     f"{estimate.guests:,} = {pricing.show(estimate.premium_total)}")
    for line in estimate.addon_lines:
        lines.append(f"{BULLET} {line.label}: {pricing.show(line.unit_price)} × {line.quantity} = "
                     f"{pricing.show(line.total)}")
    lines += [f"{BULLET} {unpriced}: price on request" for unpriced in estimate.unpriced_addons]
    if estimate.lines:
        lines += [f"{BULLET} Subtotal: {pricing.show(estimate.subtotal)}", *fee_rows(estimate),
                  f"{BULLET} GST ({pricing.gst_percent()}): {pricing.show(estimate.gst)}",
                  f"{BULLET} {total_label(estimate)}: {pricing.show(estimate.total)}"]
    else:
        lines += fee_rows(estimate)
    return "\n".join(lines)


NO_LIFT = "No lift at the venue"


def no_lift_rows(estimate: pricing.Estimate) -> list[str]:
    """the no-lift surcharge row, after the subtotal (GST is charged on it too)."""
    if not estimate.no_lift_surcharge:
        return []
    return [f"{BULLET} {NO_LIFT}: {pricing.show(estimate.no_lift_surcharge)}"]


def total_label(estimate: pricing.Estimate) -> str:
    on_request = not estimate.menu_priced or bool(estimate.unpriced_addons)
    return "Estimated total" + (" (items on request not included)" if on_request else "")


def confirmed_total(draft: Mapping[str, Any]) -> str:
    """The estimate again in the confirmation, or "" when there is none."""
    estimate = pricing.estimate(draft)
    if estimate is None or not estimate.lines:
        return ""
    return f"{total_label(estimate)}, including {pricing.gst_percent()} GST: {pricing.show(estimate.total)}."


FEW_REMAINING = 8  # up to this many are listed again after a change; more are pointed to the list above


def _by_category(records: list[Mapping[str, Any]], numbers: Mapping[Any, int]) -> list[str]:
    """dishes as the dish list shows them, under their categories with their numbers."""
    in_order = sorted(records, key=lambda r: numbers.get(identity(r), len(numbers) + 1))
    sections = by_category([dict(r) for r in in_order]) or [("", in_order)]
    lines: list[str] = []
    for name, group in sections:
        lines += ["", *([name] if name else []), *_numbered(group, numbers)]
    return lines[1:] if lines and lines[0] == "" else lines


def menu_complete(selected: list[Mapping[str, Any]], dishes: list[Mapping[str, Any]]) -> str:
    """every dish of the menu is chosen: the dishes by category, then the next step follows."""
    numbers = {identity(r): n for n, r in enumerate(dishes, 1)}
    return "\n".join([f"All {len(selected)} dishes chosen for this menu:", "",
                      *_by_category(selected, numbers)])


def dish_followup(selected: list[Mapping[str, Any]], dishes: list[Mapping[str, Any]],
                  limit: int | None = None) -> str:
    """Short follow-up after an add/remove/question at the dish step; ``dishes`` are the menu's dishes in their
    numbered order (the same numbers as the dish list). the chosen dishes one per line
    with how many of the menu's count; what is still available listed only when it is short."""
    numbers = {identity(r): n for n, r in enumerate(dishes, 1)}
    chosen = {identity(r) for r in selected}
    in_order = sorted(selected, key=lambda r: numbers.get(identity(r), len(numbers) + 1))  # by their numbers
    lines = ([f"Your dishes ({_of(len(selected), limit)}):", "", *_by_category(in_order, numbers)]
             if selected else ["No dishes chosen yet."])
    remaining = [r for r in dishes if identity(r) not in chosen]
    if remaining and len(remaining) <= FEW_REMAINING:
        lines += ["", "Still available:", *(f"{BULLET} {d}" for d in _numbered(remaining, numbers))]
    elif remaining:
        lines += ["", f"{len(remaining)} more dishes are available: reply with their numbers from the list above."]
    lines += ["", "Anything else? Say \"done\" when you're finished." if selected else DISH_HOW + "."]
    return "\n".join(lines)


def suggestions(picks: list[Mapping[str, Any]], occasion: str | None, again: bool = False,
                describe: Callable[[Mapping[str, Any]], str] | None = None, has_dishes: bool = True) -> str:
    if not picks:
        return ("I don't have any other dishes on this menu to suggest." if has_dishes
                else "This menu has no dishes listed yet, so I can't suggest any.")
    reason = f" for your {occasion}" if occasion else ""
    head = f"Here are {'a few more' if again else 'a few'} ideas{reason} (not added yet):"
    names = [describe(p) for p in picks] if describe else _labels(picks)
    return "\n".join([head, bullets(names, numbered=True),
                      "Say \"add the suggestions\", pick any dish, or ask for \"other suggestions\"."])


def preview(draft: Mapping[str, Any]) -> str:
    text = review(draft)
    return (text.replace("Here's your order. Please check it:", "Here's your order so far (not final yet):")
            .replace("Reply Confirm to place the order, or tell me what to change.",
                     "You can still add, remove or replace dishes, or say \"done\" to review and confirm."))


# --------------------------------------------------------------------------
# Quick replies (clickable chips; additive `quick_replies` field of the graph /chat response)
# --------------------------------------------------------------------------

# the occasion is picked from a list (WhatsApp list, web chips) or typed; each choice
# reads as one of the five kinds, and the words are saved as the occasion
OCCASION_CHOICES = ["Birthday", "Wedding", "Corporate event", "Family gathering", "Festive (CNY, Christmas)",
                    "Memorial", "Skip"]
_FIXED_CHIPS = {
    "order_type": ["Yes", "No, thanks"],
    "contact_type": ["Individual", "Company"],
    "occasion": OCCASION_CHOICES,
    "delivery_type": ["Delivery", "Self-collect"],
    "dietary": ["No", "Vegetarian", "Halal or allergies"],  # (conversation/nodes/dietary.py)
}


def quick_replies(draft: Mapping[str, Any], choices: list[str] | None = None, limit: int = 8) -> list[str]:
    """Suggested answers for the current step. A chip only sends text; the backend still validates it."""
    if draft.get("pending_confirmation"):
        return ["Yes", "No"]
    if draft.get("order_status") == "CONFIRMED":  # a confirmed order: the next step is a new order
        return [START_NEW_CHIP] + (["My orders"] if draft.get("customer_code") else [])
    stage = draft.get("stage")
    if stage in _FIXED_CHIPS:
        return list(_FIXED_CHIPS[stage])
    if stage == "delivery_address" and draft.get("billing_address"):
        # both choices; once "A different address" was chosen, only the way back to the billing address
        return [SAME_AS_BILLING] if draft.get(TYPING_ADDRESS) else [SAME_AS_BILLING, DIFFERENT_ADDRESS]
    if stage in {"menu_group", "menu"} and choices:
        return list(choices[:limit])
    if stage == "dish":
        # once dishes are chosen, more suggestions are "Suggest more" (not the first offer again)
        chips = ["Add the suggestions"] if draft.get("dish_suggestions") else \
            ["Suggest more" if draft.get("dishes") else "Suggest dishes"]
        # no "Show preview" button (the chat shows the dishes already); typed still works
        return chips + (["Done"] if draft.get("dishes") else [])
    if stage == "complete":
        return ["Confirm"]
    # "Same as event date" / "Same as billing"; the menu's rule as the time
    extra = copy_options(stage, draft)
    if stage == "delivery_time_from" and (suggested := suggested_time(draft)):
        extra.append(clock(suggested))
    control = input_control(stage, draft)  # Yes/No/Skip fields keep their backend-owned options
    return extra + (list(control["options"]) if control else [])


# --------------------------------------------------------------------------
# Corrections of earlier details
# --------------------------------------------------------------------------

_CHANGE_LABELS = {"packs_count": "guests", "budget_per_pax": "budget", "delivery_type": "fulfilment", "contact_type": "customer type"}


def updated(changes: Iterable[tuple[str, str, Any, Any]]) -> str:
    """'Updated guests: 26 (was 15); event date: Saturday, 26 December 2026.'

    ``changes`` = (field, label, old value, new value). Personal values are not repeated."""
    parts = []
    for field, label, old, new in changes:
        name = _CHANGE_LABELS.get(field, label.lower())
        if field in PERSONAL_FIELDS:
            parts.append(name)
            continue
        text = f"{name}: {_show(field, new) or 'not set'}"
        if _show(field, old) is not None:
            text += f" (was {_show(field, old)})"
        parts.append(text)
    return f"Updated {'; '.join(parts)}." if parts else ""

