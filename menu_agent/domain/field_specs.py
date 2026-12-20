"""Authoritative field policy for the Menu Agent.

One table defines every intake field: order, applicability, policy
(required / optional / conditional), whether Skip is allowed in the current
state, the question for the current state, and parsing. ``FIELD_POLICY_MATRIX``
also classifies booking columns the Menu Agent does not collect.

Format parsing delegates to the existing ``menu_agent.domain.validation`` functions;
calendar and cross-field rules live in ``validators``. ``packs_count`` is
stricter for raw answers: exactly one unsigned whole number (K7).

 order change: the fulfilment type is asked before the date and time,
so a self-collection customer is asked for a collection time (optional by
default) instead of a mandatory "delivery start time".
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from menu_agent.domain.validation.billing_information import (
    validate_billing_attention,
    validate_phone,
    validate_postal_code,
    validate_street_address,
)
from menu_agent.domain.validation.customer_information import (
    validate_contact_type,
    validate_customer_email,
    validate_customer_name,
    validate_order_type,
)
from menu_agent.domain.validation.event_delivery import (
    date_input_has_malformed_continuation,
    parse_customer_date,
    parse_customer_time,
    time_input_needs_clarification,
    validate_boolean,
    validate_delivery_type,
    validate_iso_date,
    validate_iso_time,
    validate_occasion,
    validate_positive_integer,
)
from menu_agent.domain.validation.event_delivery import (
    validate_optional_text as validate_event_text,
)

from . import lead_time, validators
from .budget import parse_budget

INTAKE_STAGES: tuple[str, ...] = (
    "order_type", "contact_type", "customer_name", "customer_email",
    "occasion", "event_date", "packs_count", "eating_time", "budget_per_pax",
    "billing_attention", "billing_phone", "billing_address", "billing_postal_code", "delivery_type", "delivery_date", "delivery_time_from",
    "delivery_address", "delivery_postal_code", "delivery_attention",
    "delivery_phone", "lift_available", "special_instruction",
)  # no parking or food setup question
CATALOGUE_STAGES: tuple[str, ...] = ("menu_group", "menu", "dish", "addon")
DISHES_DONE = "dishes_finished"  # the draft flag ``domain.catalogue.DISHES_FINISHED``: the dishes are finished
# the delivery form's fields, asked after the catalogue (``asked_after_catalogue``)
DELIVERY_FIELDS: tuple[str, ...] = INTAKE_STAGES[INTAKE_STAGES.index("delivery_type"):]
REVIEW_STAGE = "complete"
FIRST_CATALOGUE_STAGE = "menu_group"


@dataclass(frozen=True)
class ParseResult:
    valid: bool
    value: Any = None
    skipped: bool = False
    message: str = ""
    unknown: bool = False  # customer said they don't know yet (kept distinct from a plain Skip)


_UNKNOWN = re.compile(
    r"^\s*(?:i'?m\s+)?(?:not\s+sure(?:\s+yet)?|(?:i\s+)?(?:don'?t|do\s+not)\s+know(?:\s+yet)?|no\s+idea|unsure"
    r"|tbc|tbd|to\s+be\s+(?:confirmed|decided)|not\s+decided(?:\s+yet)?|later)[\s.!]*$",
    re.IGNORECASE,
)


def is_unknown(value: str) -> bool:
    return bool(_UNKNOWN.match(value))


def is_skip(value: str, *, allow_no: bool = False) -> bool:
    normalized = re.sub(r"[^a-z ]", "", value.lower()).strip()
    skip_values = {"skip", "none", "na", "n a", "not applicable", "no thanks", "not now"}
    if allow_no:
        skip_values.add("no")
    return normalized in skip_values


# say what we need, with an example, instead of "not a valid date"
def _date_message(value: str, label: str, *, allow_skip: bool) -> str:
    suffix = ", or choose Skip" if allow_skip else ""
    example = validators.example_date()
    if date_input_has_malformed_continuation(value):
        return f"Please send just one {label}, for example {example}{suffix}."
    if not allow_skip and is_skip(value):
        return f"We need the {label} to prepare your order, for example {example}."
    # the chat swaps this for its friendly retry, with an example from the second try (issue 08)
    return f"Sorry, I didn't quite catch that date. Please write the {label} like {example}{suffix}."


def _time_message(value: str, label: str, *, allow_skip: bool) -> str:
    suffix = ", or choose Skip" if allow_skip else ""
    if time_input_needs_clarification(value):
        return f"Please send one {label}, not a range, for example 12:30 pm or 7 pm{suffix}."
    return f"Sorry, I didn't quite catch that time. Please write the {label} like 12:30 pm or 7 pm{suffix}."


def _from_validation(result: Any, fallback: str = "") -> ParseResult:
    if result.valid:
        return ParseResult(True, result.value)
    return ParseResult(False, message=result.message or fallback)


def _optional(parser: Callable[[str], ParseResult], *, allow_no: bool) -> Callable[[str], ParseResult]:
    def parse(value: str) -> ParseResult:
        if is_skip(value, allow_no=allow_no):
            return ParseResult(True, None, skipped=True)
        return parser(value)

    return parse


def _parse_date(label: str, *, allow_skip: bool, required: bool) -> Callable[[str], ParseResult]:
    def parse(value: str) -> ParseResult:
        value = validators.normalize_date_text(value)
        parsed = parse_customer_date(value)
        if not parsed:
            wording = validators.date_wording_problem(value)
            if wording:
                return ParseResult(False, message=wording)
            return ParseResult(False, message=_date_message(value, label, allow_skip=allow_skip))
        return _from_validation(validate_iso_date(parsed, label, required=required))

    return parse


def _parse_time(label: str, *, allow_skip: bool, required: bool) -> Callable[[str], ParseResult]:
    def parse(value: str) -> ParseResult:
        value = validators.normalize_time_text(value)
        parsed = validators.exact_time_word(value) or parse_customer_time(value)
        if not parsed:
            impossible = validators.impossible_time_problem(value)
            if impossible:
                return ParseResult(False, message=impossible)
            vague = validators.vague_time_word(value)
            if vague:
                return ParseResult(False, message=validators.VAGUE_TIME_MESSAGE.format(word=vague))
            return ParseResult(False, message=_time_message(value, label, allow_skip=allow_skip))
        return _from_validation(validate_iso_time(parsed, label, required=required))

    return parse


_NUMBER_TOKEN = re.compile(r"[-+]?\d+(?:[.,]\d+)?")
COUNT_CLARIFICATION = (
    "Please provide one guest or pack count as a positive whole number, for example 40."
)


def parse_packs_count(value: str) -> ParseResult:
    tokens = _NUMBER_TOKEN.findall(value)
    if len(tokens) != 1 or not tokens[0].isdigit():
        return ParseResult(False, message=COUNT_CLARIFICATION)
    return _from_validation(validate_positive_integer(tokens[0], "the guest or pack count"))


BUDGET_CLARIFICATION = "Please give the budget per guest as an amount, like 20, or a range, like 20-25."


def _parse_budget(value: str) -> ParseResult:
    budget = parse_budget(value)
    return ParseResult(True, budget.value) if budget else ParseResult(False, message=BUDGET_CLARIFICATION)


def _parse_address(kind: str) -> Callable[[str], ParseResult]:
    def parse(value: str) -> ParseResult:
        # read in parts (block / house no., street, building, floor, unit); both addresses
        result = validate_street_address(value)
        if not result.valid or not result.value:
            return ParseResult(False, message=result.message or f"Please provide the {kind} address as text.")
        return ParseResult(True, result.value)

    return parse


# the delivery address can be the billing address ("Same as billing address")
SAME_AS_BILLING = "Same as billing address"
# the other choice next to "Same as billing address" (WhatsApp button, web form option)
DIFFERENT_ADDRESS = "A different address"
_DIFFERENT_ADDRESS = re.compile(r"^\s*(?:(?:use|send|give|enter)\s+)?(?:an?\s+|another\s+|the\s+)?"
                                r"(?:different|new|other|another)\s*(?:one|address|delivery\s+address)?[\s.!]*$",
                                re.IGNORECASE)


TYPING_ADDRESS = "typing_delivery_address"  # draft flag: "A different address" was chosen; the other button only


def different_address(value: str) -> bool:
    """"A different address", "new address", "another one": the customer will type the delivery address."""
    return bool(_DIFFERENT_ADDRESS.match(value or ""))
_SAME_AS_BILLING = re.compile(r"^\s*(?:(?:it'?s|its|the|use)\s+)*(?:same|identical)(?:\s+as)?(?:\s+(?:the|my))?"
                              r"(?:\s+billing)?(?:\s+address)?(?:\s+as\s+(?:the\s+)?billing(?:\s+address)?)?"
                              r"[\s.!]*(?:please)?[\s.!]*$", re.IGNORECASE)


def same_as_billing(value: str) -> bool:
    """"Same as billing address", "same as billing", "same address", "same"."""
    return bool(_SAME_AS_BILLING.match(value or ""))


# buttons that copy an earlier answer. The delivery or collection date offers "Same as
# event date"; the delivery contact and phone offer "Same as billing" (when billing has one). Typing still works;
# the copied value is checked like a typed one.
SAME_AS_EVENT_DATE = "Same as event date"
SAME_AS_BILLING_CONTACT = "Same as billing"
COPY_FROM = {"delivery_date": "event_date", "delivery_attention": "billing_attention",
             "delivery_phone": "billing_phone"}
_LEAD = r"^\s*(?:(?:it'?s|its|the|use)\s+)*(?:same|identical)(?:\s+as)?(?:\s+(?:the|my))?"
_END = r"[\s.!]*(?:please)?[\s.!]*$"
_COPY_WORDS = {
    "delivery_date": re.compile(_LEAD + r"(?:\s+event)?(?:\s+(?:date|day))?" + _END, re.IGNORECASE),
    "delivery_attention": re.compile(_LEAD + r"(?:\s+billing)?(?:\s+(?:contact|person|name|attention))?" + _END,
                                     re.IGNORECASE),
    "delivery_phone": re.compile(_LEAD + r"(?:\s+billing)?(?:\s+(?:phone|contact|mobile))?(?:\s+(?:number|no\.?))?"
                                 + _END, re.IGNORECASE),
}


def copy_answer(field: str, value: Any) -> bool:
    """"Same as event date" / "same" (the date), "Same as billing" / "same number" (the contact, phone)."""
    pattern = _COPY_WORDS.get(field)
    return bool(pattern and pattern.match(str(value or "")))


def copy_options(field: str | None, state: Mapping[str, Any]) -> list[str]:
    """the copy button for this question, when the earlier answer exists."""
    source = COPY_FROM.get(field or "")
    if not source or state.get(source) in (None, ""):
        return []
    return [SAME_AS_EVENT_DATE if field == "delivery_date" else SAME_AS_BILLING_CONTACT]


def suggested_time(state: Mapping[str, Any]) -> str | None:
    """the delivery or collection time to offer ("HH:MM"): the menu's rule from the Booking
    Order Agent; None when there is no rule or it isn't known, without an eating time, or when it would be before the
    earliest time (07:00)."""
    minutes = lead_time.suggested_minutes(state)
    return None if minutes is None else lead_time.time_before(state, minutes)


def clock(hhmm: str) -> str:
    """"14:00" -> "2 pm", "14:30" -> "2:30 pm" (as the agent shows times)."""
    hour, minute = (int(part) for part in hhmm.split(":")[:2])
    return f"{hour % 12 or 12}{f':{minute:02d}' if minute else ''} {'am' if hour < 12 else 'pm'}"


def _parse_billing_attention(value: str) -> ParseResult:
    """the person the bill is addressed to, checked like the customer name."""
    return _from_validation(validate_billing_attention(value))


def _is_delivery(state: Mapping[str, Any]) -> bool:
    return state.get("delivery_type") == "DELIVERY"


def _always(state: Mapping[str, Any]) -> bool:
    return True


def _is_self_collect(state: Mapping[str, Any]) -> bool:
    return state.get("delivery_type") == "SELF_COLLECT"


@dataclass(frozen=True)
class FieldSpec:
    name: str
    label: str
    question: str
    parse: Callable[[str], ParseResult]
    applies: Callable[[Mapping[str, Any]], bool] = _always
    skippable: bool = False
    input_options: tuple[str, ...] = ()
    # policy
    policy: str = "required"          # required | optional | conditional
    condition: str = ""               # human-readable condition (documentation / UI)
    required_when: Callable[[Mapping[str, Any]], bool] | None = None  # optional field made mandatory by policy
    question_when: Callable[[Mapping[str, Any]], str | None] | None = None  # state-specific wording


def _fulfilment_date_question(state: Mapping[str, Any]) -> str | None:
    skip = "" if validators.policy().require_fulfilment_date else " You may choose Skip."
    skip = skip.replace(" You may choose Skip.", " (Optional)")
    if state.get("delivery_type") == "DELIVERY":
        return "On which date should we deliver?" + skip
    if state.get("delivery_type") == "SELF_COLLECT":
        if validators.policy().require_collection_time:  # the customer is asked a time
            note = ""
        else:
            # tell the customer the collection time set from the menu's rule,
            # instead of "our team will decide". The date question flows into voice_reply, so the call says it too.
            ready = state.get("delivery_time_from") or suggested_time(state)
            note = (f" Your order will be ready for collection at {clock(ready)}." if ready
                    else " Our team will decide the collection time and let you know.")
        return "What date will you collect the order?" + skip + note
    return None


def _fulfilment_time_question(state: Mapping[str, Any]) -> str | None:
    suggested = suggested_time(state)
    minutes = lead_time.suggested_minutes(state)  # the menu's rule (no 1-hour fallback)
    before = "the eating time" if not minutes else f"{lead_time.before_words(minutes)} before eating"
    hint = f" {clock(suggested)} is {before}; tap it or type another time." if suggested else ""
    if _is_self_collect(state):
        skip = "" if validators.policy().require_collection_time else " (Optional)"
        return "What time will you collect the order?" + skip + hint
    if _is_delivery(state) and hint:
        return "What time should we deliver?" + hint
    return None


def _time_applies(state: Mapping[str, Any]) -> bool:
    """the delivery time, or a collection time only when the setting requires one."""
    return not _is_self_collect(state) or validators.policy().require_collection_time


def asked_after_catalogue(name: str, state: Mapping[str, Any]) -> bool:
    """The delivery details come after the menu,
    dishes and add-ons, as one form just before the review, so the menu's rules apply (buffets are delivery only,
   ; the delivery or collection time from the menu's rule). The time waits for the delivery type,
    which the rule needs. Details the customer gives earlier are still taken."""
    if name not in DELIVERY_FIELDS:
        return False
    if not state.get("menu") or not state.get(DISHES_DONE) or state.get("stage") in CATALOGUE_STAGES:
        return True  # still choosing (an earlier answer changed mid-menu goes back to the menu, not here)
    return name == "delivery_time_from" and not state.get("delivery_type")


def _contact_question(base: str) -> Callable[[Mapping[str, Any]], str | None]:
    def question(state: Mapping[str, Any]) -> str | None:
        return base if validators.policy().require_delivery_contact else None
    return question


def _lift_question(_state: Mapping[str, Any]) -> str | None:
    """the surcharge is said with the question."""
    surcharge = validators.policy().no_lift_surcharge
    if not surcharge:
        return None
    return f"Is there a lift at the venue? Without one, there's a ${surcharge:,g} surcharge (before GST)."


def _phone_required(_state: Mapping[str, Any]) -> bool:
    """the billing and delivery phone are mandatory (``MENU_AGENT_REQUIRE_PHONES``,
    on by default); ``MENU_AGENT_REQUIRE_DELIVERY_CONTACT`` still makes them mandatory too."""
    rules = validators.policy()
    return rules.require_phones or rules.require_delivery_contact


def _phone_question(base: str) -> Callable[[Mapping[str, Any]], str | None]:
    def question(state: Mapping[str, Any]) -> str | None:
        return base if _phone_required(state) else None
    return question


FIELD_SPECS: tuple[FieldSpec, ...] = (
    FieldSpec("order_type", "Order type",
              "What type of catering order would you like? Choose: Menu catering.",
              lambda v: _from_validation(validate_order_type(v))),
    FieldSpec("contact_type", "Contact type",
              "Is this order for a Person or a Company? Choose: Person or Company.",
              lambda v: _from_validation(validate_contact_type(v))),
    FieldSpec("customer_name", "Customer name", "What is the customer or company name?",
              lambda v: _from_validation(validate_customer_name(v))),
    FieldSpec("customer_email", "Customer email", "What is the customer email address?",
              lambda v: _from_validation(validate_customer_email(v))),
    FieldSpec("occasion", "Occasion",
              "What is the occasion, for example lunch, dinner, meeting, or wedding?",
              _optional(lambda v: _from_validation(validate_occasion(v)), allow_no=True),
              skippable=True, input_options=("Skip",), policy="optional"),
    FieldSpec("event_date", "Event date", "What is the event date?",
              _parse_date("event date", allow_skip=False, required=True),
              condition="not in the past; at least MENU_AGENT_MIN_LEAD_DAYS working days ahead (default 3, preparation)"),
    FieldSpec("packs_count", "Guest or pack count",
              "How many guests or packs are required? Enter a positive whole number.",
              parse_packs_count),
    # the eating time is required; orders reached the booking system without one
    FieldSpec("eating_time", "Eating time", "What is the expected eating time?",
              _parse_time("eating time", allow_skip=False, required=True),
              condition="latest MENU_AGENT_LATEST_TIME (default 19:30, the kitchen closes)"),
    FieldSpec("budget_per_pax", "Budget per guest",
              "What is your budget per guest? You may choose Skip.",
              _optional(_parse_budget, allow_no=True),
              skippable=True, input_options=("Skip",), policy="optional",
              condition="SGD per guest, one amount or a range; used for menu recommendations, not booked"),
    # billing details for every order (person or company), after the event details;
    # the phone and postal code follow the delivery rules
    FieldSpec("billing_attention", "Billing attention", "Who should we address the bill to?",
              _parse_billing_attention),
    FieldSpec("billing_phone", "Billing phone number",
              "What is the billing phone number? You may choose Skip if you do not have one.",
              _optional(lambda v: _from_validation(validate_phone(v, "billing phone number")), allow_no=True),
              skippable=True, input_options=("Skip",), policy="optional",
              condition="mandatory unless MENU_AGENT_REQUIRE_PHONES is off",
              required_when=_phone_required,
              question_when=_phone_question("What's a phone number for billing?")),
    FieldSpec("billing_address", "Billing address", "What is the billing address?", _parse_address("billing")),
    FieldSpec("billing_postal_code", "Billing postal code", "What is the six-digit billing postal code?",
              lambda v: _from_validation(validate_postal_code(v))),
    FieldSpec("delivery_type", "Delivery type", "Choose one: Delivery or Self-collect.",
              lambda v: _from_validation(validate_delivery_type(v))),
    FieldSpec("delivery_date", "Delivery or collection date",
              "What is the delivery or collection date? You may choose Skip.",
              _optional(_parse_date("delivery or collection date", allow_skip=True, required=False), allow_no=True),
              skippable=True, input_options=("Skip",), policy="optional",
              condition="at least MENU_AGENT_MIN_LEAD_DAYS working days ahead (default 3), not after the event date; mandatory only if "
                        "MENU_AGENT_REQUIRE_FULFILMENT_DATE",
              required_when=lambda s: validators.policy().require_fulfilment_date,
              question_when=_fulfilment_date_question),
    FieldSpec("delivery_time_from", "Delivery start time", "What is the delivery start time?",
              _optional(_parse_time("delivery or collection time", allow_skip=True, required=False), allow_no=True),
              policy="conditional",
              condition="Delivery: required delivery start time. Self-collect: collection time, optional unless "
                        "MENU_AGENT_REQUIRE_COLLECTION_TIME. Not after the eating time on the same day; latest "
                        "MENU_AGENT_LATEST_TIME (default 19:30, the kitchen closes)",
              required_when=lambda s: _is_delivery(s) or (_is_self_collect(s) and validators.policy().require_collection_time),
              # menus carry no collection time, so self-collection is not asked one
              # (sent as null) unless MENU_AGENT_REQUIRE_COLLECTION_TIME is on
              applies=_time_applies,
              question_when=_fulfilment_time_question),
    FieldSpec("delivery_address", "Delivery address", "What is the delivery address?",
              _parse_address("delivery"), applies=_is_delivery, policy="conditional",
              condition="Delivery only; \"Same as billing address\" copies the billing address and postal code"),
    FieldSpec("delivery_postal_code", "Delivery postal code",
              "What is the six-digit delivery postal code?",
              lambda v: _from_validation(validate_postal_code(v)), applies=_is_delivery,
              policy="conditional", condition="Delivery only"),
    FieldSpec("delivery_attention", "Delivery contact",
              "Who is the delivery contact? You may choose Skip.",
              _optional(lambda v: _from_validation(validate_customer_name(v)), allow_no=True),  # name rules
              applies=_is_delivery, skippable=True, input_options=("Skip",), policy="conditional",
              condition="Delivery only; mandatory only if MENU_AGENT_REQUIRE_DELIVERY_CONTACT",
              required_when=lambda s: validators.policy().require_delivery_contact,
              question_when=_contact_question("Who is the delivery contact?")),
    FieldSpec("delivery_phone", "Delivery phone number",
              "What is the delivery contact phone number? You may choose Skip if you do not have one.",
              _optional(lambda v: _from_validation(validate_phone(v, "delivery phone number")), allow_no=True),
              applies=_is_delivery, skippable=True, input_options=("Skip",), policy="conditional",
              condition="Delivery only; mandatory unless MENU_AGENT_REQUIRE_PHONES is off",
              required_when=_phone_required,
              question_when=_phone_question("What's a contact number for the delivery?")),
    # asked of every delivery, no Skip; "No" adds the no-lift surcharge (pricing)
    FieldSpec("lift_available", "Lift availability", "Is there a lift at the venue? Choose Yes or No.",
              lambda v: _from_validation(validate_boolean(v)),
              applies=_is_delivery, input_options=("Yes", "No"),
              policy="conditional", condition="Delivery only; MENU_AGENT_NO_LIFT_SURCHARGE (default $80 before GST) "
                                              "is added when there is no lift",
              question_when=_lift_question),
    FieldSpec("special_instruction", "Special instructions",
              "Do you have any special instructions? You may choose Skip.",
              _optional(lambda v: _from_validation(validate_event_text(v, "special instruction", 2000)), allow_no=True),
              applies=_is_delivery, skippable=True, input_options=("Skip",),
              policy="conditional", condition="Delivery only (decision); optional"),
)
FIELD_BY_NAME: dict[str, FieldSpec] = {spec.name: spec for spec in FIELD_SPECS}
assert tuple(FIELD_BY_NAME) == INTAKE_STAGES


# --------------------------------------------------------------------------
# State-aware policy (the single answer for "required?", "Skip?", "which question?")
# --------------------------------------------------------------------------


def is_required(name: str, state: Mapping[str, Any]) -> bool:
    """Whether the field must have a value before review, in the current state."""
    spec = FIELD_BY_NAME[name]
    if not spec.applies(state):
        return False
    if spec.required_when is not None:
        return bool(spec.required_when(state))
    return not spec.skippable


def skip_allowed(name: str, state: Mapping[str, Any]) -> bool:
    return FIELD_BY_NAME[name].applies(state) and not is_required(name, state)


# Customer wording of each question (conversation-quality pass). ``spec.question``
# is the short fallback wording (also used by ``services.catalogue_step.prompt_for_stage``).
FRIENDLY_QUESTIONS: dict[str, str] = {
    "order_type": "We currently offer menu catering. Shall we start a menu catering order?",
    "contact_type": "Is this order for yourself or for a company?",
    "customer_name": "What name should I put the order under?",
    "customer_email": "What email address should we use for the order?",
    "occasion": "What's the occasion? For example a wedding, a meeting or a birthday. (Optional)",
    "event_date": "What's the date of the event? Please include the day, month and year.",
    "packs_count": "How many guests are you expecting?",
    "eating_time": "Roughly what time will people eat?",
    "budget_per_pax": "What's your budget per guest, for example 20 dollars, or a range like 20 to 25? "
                      "It helps me suggest the right menus. (Optional)",
    "billing_attention": "Who should we address the bill to?",
    "billing_phone": "What's a phone number for billing? (Optional)",
    "billing_address": ("What's the billing address? Please include the block or house number and the street, "
                        "for example: 12 Marina View, Asia Square Tower 1, #08-33."),
    "billing_postal_code": "And the billing postal code? (6 digits)",
    "delivery_type": "Would you like it delivered, or will you collect it yourself?",
    "delivery_date": "On which date should we deliver? (Optional)",
    "delivery_time_from": "What time should we deliver?",
    "delivery_address": ("What's the delivery address? Please include the block or house number and the street, "
                         "for example: 12 Marina View, #08-33. You can also say \"Same as billing address\"."),
    "delivery_postal_code": "And the postal code? (6 digits)",
    "delivery_attention": "Who should our driver ask for? (Optional)",
    "delivery_phone": "What's a contact number for the delivery? (Optional)",
    "lift_available": "Is there a lift at the venue?",
    "special_instruction": "Anything else we should know, like access or timing notes? (Optional)",
}


# with the postal code lookup on (OneMap), the address questions offer it first
LOOKUP_QUESTIONS = {
    "billing_address": ("What's the billing address? Send the postal code and I'll look it up, or type the full "
                        "address, for example: 12 Marina View, Asia Square Tower 1, #08-33."),
    "delivery_address": ("What's the delivery address? Send the postal code and I'll look it up, or type the full "
                         "address, for example: 12 Marina View, #08-33. You can also say \"Same as billing address\"."),
}
LOOKUP_DIFFERENT_ADDRESS = "Sure. What's the delivery address? Send the postal code and I'll look it up, or type it."
# on WhatsApp the address questions say all three ways: the location, the postal code,
# or the address typed. no "Send location" button any more (WhatsApp Web can't show it);
# the question says how to share a location from WhatsApp itself.
SHARE_LOCATION = "share your location (📎 then Location, on your phone)"
LOCATION_QUESTIONS = {
    LOOKUP_QUESTIONS["billing_address"]: (
        f"What's the billing address? You can {SHARE_LOCATION}, send the postal code, or type the full address, "
        "for example: 12 Marina View, Asia Square Tower 1, #08-33."),
    LOOKUP_QUESTIONS["delivery_address"]: (
        f"What's the delivery address? You can {SHARE_LOCATION}, send the postal code, or type the full address, "
        "for example: 12 Marina View, #08-33. You can also say \"Same as billing address\"."),
    LOOKUP_DIFFERENT_ADDRESS: (
        f"Sure. What's the delivery address? You can {SHARE_LOCATION}, send the postal code, or type it."),
}


def address_lookup_on() -> bool:
    """OneMap's email and password are set (``ONEMAP_EMAIL``, ``ONEMAP_PASSWORD``) and
    ``ADDRESS_LOOKUP_ENABLED`` isn't "false"."""
    if os.getenv("ADDRESS_LOOKUP_ENABLED", "true").strip().lower() == "false":
        return False
    return bool(os.getenv("ONEMAP_EMAIL", "").strip() and os.getenv("ONEMAP_PASSWORD", "").strip())


def question_for(name: str, state: Mapping[str, Any] | None = None) -> str:
    spec = FIELD_BY_NAME[name]
    if state is not None and spec.question_when is not None:
        special = spec.question_when(state)
        if special:
            return special
    if name in LOOKUP_QUESTIONS and address_lookup_on():
        return LOOKUP_QUESTIONS[name]
    return FRIENDLY_QUESTIONS.get(name, spec.question)


def label_for(name: str, state: Mapping[str, Any] | None = None) -> str:
    if name == "delivery_time_from" and state is not None and _is_self_collect(state):
        return "Collection time"
    if name == "delivery_date" and state is not None and state.get("delivery_type") == "DELIVERY":
        return "Delivery date"
    if name == "delivery_date" and state is not None and _is_self_collect(state):
        return "Collection date"
    return FIELD_BY_NAME[name].label


def parse_answer(name: str, value: str, state: Mapping[str, Any]) -> ParseResult:
    """Parse a direct answer for ``name`` under the current policy and business rules."""
    source = COPY_FROM.get(name)
    if source and copy_answer(name, value):  # the earlier answer, checked like a typed one
        if state.get(source) in (None, ""):
            return ParseResult(False, message=f"There's no {label_for(source, state).lower()} yet, so please type it.")
        value = str(state[source])
    required = is_required(name, state)
    if is_unknown(value):
        if required:
            return ParseResult(False, message=(f"The {label_for(name, state).lower()} is needed before we can review "
                                               "the order. If it isn't final yet, give your best estimate; you can "
                                               "change it before confirming."))
        return ParseResult(True, None, skipped=True, unknown=True)
    if is_skip(value, allow_no=name != "lift_available") and required:
        return ParseResult(False, message=f"The {label_for(name, state).lower()} is required here, so Skip isn't available.")
    result = FIELD_BY_NAME[name].parse(value)
    if result.valid and not result.skipped and result.value is not None:
        problem = validators.value_problem(name, result.value, state)
        if problem:
            return ParseResult(False, message=problem)
    return result


def field_status(name: str, state: Mapping[str, Any]) -> str:
    """provided | skipped | unknown | missing | not_applicable (never conflated)."""
    if not FIELD_BY_NAME[name].applies(state):
        return "not_applicable"
    if state.get(name) not in (None, ""):
        return "provided"
    if name in (state.get("unknown_fields") or []):
        return "unknown"
    if name in (state.get("skipped_fields") or []):
        return "skipped"
    return "missing"


def input_control(stage: str | None, state: Mapping[str, Any] | None = None) -> dict[str, Any] | None:
    spec = FIELD_BY_NAME.get(stage or "")
    if spec is None:
        return None
    options = spec.input_options
    if state is not None and stage == "delivery_time_from" and skip_allowed(stage, state):
        options = ("Skip",)
    if state is not None and spec.skippable and not skip_allowed(spec.name, state):
        options = tuple(o for o in options if o != "Skip")
    if not options:
        return None
    return {
        "field": spec.name,
        "kind": "choice" if len(options) > 1 else "skip",
        "options": list(options),
    }


# --------------------------------------------------------------------------
# Classification of every booking field (intake fields derive from FIELD_SPECS)
# --------------------------------------------------------------------------

NOT_COLLECTED: dict[str, tuple[str, str]] = {
    # field: (category, note)
    "occasion_code": ("booking_agent", "mapped from free-text `occasion`; code list owned by the Booking Agent"),
    "quantity": ("booking_agent", "line quantity; mapper writes 0.00 until pricing exists (P6-D4)"),
    "delivery_time_to": ("booking_agent", "not asked; mapper writes NULL"),
    "delivery_block_no": ("booking_agent", "address collected as one text field"),
    "delivery_building_name": ("booking_agent", "address collected as one text field"),
    "delivery_floor_no": ("booking_agent", "address collected as one text field"),
    "delivery_unit_no": ("booking_agent", "address collected as one text field"),
    "delivery_country": ("booking_agent", "not asked; mapper writes NULL"),
    "lift_landing": ("booking_agent", "not asked; mapper writes NULL"),
    "order_id": ("system", "database identity"),
    "correlation_id": ("system", "session reference"),
    "order_status": ("system", "set only by the submission boundary"),
    "fabric_order_id": ("system", "returned by the writer"),
    "review_version": ("review_only", "hash of the reviewed revision"),
    "addon_review_requests": ("review_only", "noted for human review, never booked"),
    "confirmation": ("confirmation_only", "exact confirmation phrase at the current review"),
}


def policy_matrix(state: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
    """Rows for documentation, tests and the UI; evaluated for ``state`` when given."""
    rows = []
    for spec in FIELD_SPECS:
        row = {"field": spec.name, "category": spec.policy, "condition": spec.condition,
               "skippable": spec.skippable or spec.required_when is not None}
        if state is not None:
            row.update(applies=spec.applies(state), required_now=is_required(spec.name, state),
                       skip_now=skip_allowed(spec.name, state), status=field_status(spec.name, state))
        rows.append(row)
    for name, (category, note) in NOT_COLLECTED.items():
        rows.append({"field": name, "category": category, "condition": note, "skippable": False})
    return rows
