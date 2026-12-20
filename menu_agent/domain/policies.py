"""Deterministic conversation policy: what a message is, which candidates may
be applied, and which field is asked next.

Python is authoritative here; model proposals only enter as candidates that
``validate_candidate`` accepts or rejects.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from menu_agent.domain.validation.customer_information import (
    validate_contact_type,
    validate_customer_email,
    validate_customer_name,
    validate_order_type,
)
from menu_agent.domain.validation.event_delivery import (
    parse_customer_date,
    parse_customer_time,
    validate_boolean,
    validate_delivery_type,
    validate_iso_date,
    validate_iso_time,
    validate_occasion,
    validate_positive_integer,
)

from .budget import parse_budget
from .dependencies import DELIVERY_ONLY_FIELDS
from .field_specs import (
    FIELD_BY_NAME,
    FIELD_SPECS,
    INTAKE_STAGES,
    asked_after_catalogue,
    copy_answer,
    is_skip,
    parse_answer,
    same_as_billing,
)

# The only phrases that may confirm (and so book) an order.
CONFIRMATION_REQUESTS = frozenset({
    "confirm", "confirm order", "yes confirm", "yes, confirm", "submit order",
    "place order", "save order", "finalize order", "finalise order",
})

# --------------------------------------------------------------------------
# Message classification
# --------------------------------------------------------------------------

_REQUEST = re.compile(
    r"^\s*(?:(?:can|could|may)\s+(?:i|we)\s+(?:please\s+)?(?:have|get|order|take|choose|select|add|remove|"
    r"do|book|try|go\s+with|switch|change)\b"
    r"|(?:i|we)(?:'d|\s+would)\s+like\b|(?:please\s+)?(?:add|select|choose|remove|take\s+off|delete)\b)",
    re.IGNORECASE,
)
_INTERROGATIVE = re.compile(
    r"^\s*(?:is|are|does|do|did|can|could|will|would|what|which|how|when|where|why|who|"
    r"tell\s+me|show\s+me)\b",
    re.IGNORECASE,
)
_CORRECTION = re.compile(
    r"\b(?:actually|change|correct(?:ion)?|update|switch|instead|make\s+it|modify|replace)\b",
    re.IGNORECASE,
)
_GREETING = re.compile(
    r"^\s*(?:hi|hello|hey|good\s+(?:morning|afternoon|evening))\b[\s!,.]*"
    r"(?:there)?[\s!,.]*(?:can|could|please|would)?.*$",
    re.IGNORECASE,
)


# Polite words around an explicit confirmation ("yes i confirm", "ok confirm please");.
_CONFIRM_LEAD = frozenset({"yes", "yeah", "yep", "ok", "okay", "sure", "please", "i", "we", "so", "then",
                           "alright", "great", "perfect", "fine"})
_CONFIRM_TAIL = frozenset({"please", "it", "now", "thanks", "thank", "you", "pls"})


def is_confirmation(message: str) -> bool:
    """Only an explicit confirmation counts (the model can never confirm). Only polite words around it
    are removed, so "don't confirm", "confirm later" or "wait, confirm" never match a confirmation phrase."""
    text = re.sub(r"\s+", " ", message.strip().lower())
    if text in CONFIRMATION_REQUESTS:
        return True
    words = re.sub(r"[^a-z ]", " ", text).split()
    while words and words[0] in _CONFIRM_LEAD:
        words.pop(0)
    while words and words[-1] in _CONFIRM_TAIL:
        words.pop()
    core = " ".join(words)
    return core in CONFIRMATION_REQUESTS or core in {"confirmed", "i confirm"} or bool(_NATURAL_CONFIRM.match(core))


# (voice calls): clear spoken confirmations also count: "you can confirm that", "go ahead and
# confirm it", "please confirm the order". The whole message must be the confirmation, so "confirm but change the
# date", "can I confirm later?" or "if there are no add-ons, confirm" still do not match.
_NATURAL_CONFIRM = re.compile(
    r"^(?:(?:you|u)\s+(?:can|may|could)\s+)?(?:go\s+ahead\s+(?:and\s+)?)?(?:please\s+)?confirm"
    r"(?:\s+(?:it|that|this|order|the\s+order|my\s+order|this\s+order|the\s+booking|my\s+booking))?$")


def is_question(message: str) -> bool:
    """A request for information, not a request to select or change something."""
    if _REQUEST.search(message):
        return False
    return "?" in message or bool(_INTERROGATIVE.search(message))


def is_correction(message: str) -> bool:
    return bool(_CORRECTION.search(message))


def is_greeting(message: str) -> bool:
    return bool(_GREETING.match(message))


# --------------------------------------------------------------------------
# Candidate screening (deterministic guards on the regex extractor)
# --------------------------------------------------------------------------

NON_NAME_WORDS = frozenset(
    {
        "vegetarian", "vegan", "halal", "kosher", "pescatarian", "hungry",
        "allergic", "diabetic", "lactose", "gluten", "new", "back", "here",
        "just", "also", "calling", "ordering", "booking", "from", "with",
    }
)
_NEGATED_DELIVERY = re.compile(r"\b(?:don'?t|do\s+not|no|not|without|never)\b[^.!?]{0,25}\bdeliver", re.IGNORECASE)
_NEGATED_COLLECT = re.compile(
    r"\b(?:don'?t|do\s+not|no|not|without|never)\b[^.!?]{0,25}\b(?:self[- ]?collect|collection|pick\s*up)",
    re.IGNORECASE,
)
_NEGATED_COMPANY = re.compile(
    r"\b(?:not|no|isn'?t|aren'?t)\s+(?:a\s+|for\s+a\s+)?(?:company|corporate|business)\b", re.IGNORECASE
)
_NEGATED_PERSON = re.compile(r"\b(?:not|no)\s+(?:a\s+)?(?:person|individual|private)\b", re.IGNORECASE)


_MONTH = (r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|"
          r"sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\b")


def screen_candidates(candidates: Mapping[str, str], message: str) -> tuple[dict[str, str], list[str]]:
    """Drop extractor candidates contradicted by the message itself.

    Returns (kept candidates, dropped field names). Fixes K4, K5 and K6.
    """
    kept = dict(candidates)
    dropped: list[str] = []

    def drop(field: str) -> None:
        if field in kept:
            kept.pop(field)
            dropped.append(field)

    if kept.get("delivery_type") == "DELIVERY" and _NEGATED_DELIVERY.search(message):
        drop("delivery_type")
    if kept.get("delivery_type") == "SELF_COLLECT" and _NEGATED_COLLECT.search(message):
        drop("delivery_type")
    if kept.get("contact_type") == "COMPANY" and _NEGATED_COMPANY.search(message):
        drop("contact_type")
    if kept.get("contact_type") == "PERSON" and _NEGATED_PERSON.search(message):
        drop("contact_type")
    name = kept.get("customer_name")
    if name and name.split()[0].casefold() in NON_NAME_WORDS:
        drop("customer_name")
    count = kept.get("packs_count")
    if count is not None and (re.search(
        rf"(?<![\d.]){re.escape(str(count))}\s*(?:[/\-.]\s*\d|:\d|\s*(?:a\.?m\.?|p\.?m\.?)\b)",
        message,
        re.IGNORECASE,
    ) or re.search(  # "26 december", "december 26", "26th of dec": a date, not a guest count
        rf"(?<![\d.]){re.escape(str(count))}(?:st|nd|rd|th)?\s+(?:of\s+)?{_MONTH}|{_MONTH}\s+{re.escape(str(count))}(?!\d)",
        message,
        re.IGNORECASE,
    )):
        drop("packs_count")
    return kept, dropped


# --------------------------------------------------------------------------
# Candidate validation (shared validators in ``domain/validation``)
# --------------------------------------------------------------------------

# Checked by their own question's parser. Without this, a value stated before its question was
# always rejected and the customer was asked again.
_PARSED_FIELDS = frozenset({"billing_attention", "billing_phone", "billing_address", "billing_postal_code",
                            "delivery_address", "delivery_postal_code", "delivery_attention", "delivery_phone",
                            "special_instruction"})


def ruled_out(field: str, state: Mapping[str, Any]) -> bool:
    """A value that this order can't use: delivery details on self-collection. Billing applies to every order
   ."""
    return field in DELIVERY_ONLY_FIELDS and state.get("delivery_type") == "SELF_COLLECT"


def validate_candidate(field: str, raw: Any) -> tuple[bool, Any]:
    value = str(raw)
    if field == "order_type":
        result = validate_order_type(value)
    elif field == "contact_type":
        result = validate_contact_type(value)
    elif field == "customer_name":
        result = validate_customer_name(value)
    elif field == "customer_email":
        result = validate_customer_email(value)
    elif field == "occasion":
        result = validate_occasion(value)
    elif field in {"event_date", "delivery_date"}:
        from .validators import normalize_date_text

        parsed = parse_customer_date(normalize_date_text(value))
        if not parsed:
            return False, None
        result = validate_iso_date(parsed, field, required=field == "event_date")
    elif field in {"eating_time", "delivery_time_from"}:
        from .validators import normalize_time_text

        parsed = parse_customer_time(normalize_time_text(value))
        if not parsed:
            return False, None
        result = validate_iso_time(parsed, field, required=field == "delivery_time_from")
    elif field == "packs_count":
        if isinstance(raw, bool):
            return False, None
        if isinstance(raw, int):
            result = validate_positive_integer(raw, "the guest or pack count")
        elif re.fullmatch(r"\d+", value.strip()):
            result = validate_positive_integer(value.strip(), "the guest or pack count")
        else:
            return False, None
    elif field == "delivery_type":
        result = validate_delivery_type(value)
    elif field in _PARSED_FIELDS:
        if field.endswith("_address") and same_as_billing(value):  # not an address; see apply_updates
            return False, None
        if copy_answer(field, value):  # "Same as event date" is not a date; see apply_updates
            return False, None
        parsed = FIELD_BY_NAME[field].parse(value)
        return (True, parsed.value) if parsed.valid and not parsed.skipped else (False, None)
    elif field == "budget_per_pax":  # the model's digits, checked by the Budget model
        budget = parse_budget(value)
        return (True, budget.value) if budget else (False, None)
    elif field == "lift_available":
        # the model's yes/no for "No, there is no lift" ("no") was always rejected here,
        # leaving only the bare-word fallback ("No." worked, a full sentence was asked three times).
        result = validate_boolean(value)
    else:
        return False, None
    return bool(result.valid), result.value


# --------------------------------------------------------------------------
# Answers that need no model (latency)
# --------------------------------------------------------------------------

# Questions with a fixed set of answers: if the question's own parser accepts the message, the model
# has nothing to add. Other fields take free text, so only a plain "Skip" counts there.
_CLOSED_FIELDS = frozenset({"contact_type", "delivery_type", "lift_available"})
_LIST_COMMANDS = frozenset({"show more", "show all"})
_DISH_COMMANDS = frozenset({"add the suggestions", "other suggestions", "suggest dishes", "show preview", "done",
                            "finish", "finish dishes"})


def needs_no_model(message: str, state: Mapping[str, Any], options: list[str]) -> bool:
    """A click or an exact answer. ``options`` are the group or menu names of this step, in full.

    Anything else goes to the model: a sentence, an answer waiting for a yes or no, and every
    question without a fixed set of answers.
    """
    if state.get("pending_confirmation"):
        return False
    stage = state.get("stage")
    answer = message.strip().rstrip(".!").strip()
    words = answer.lower()
    if stage in {"menu_group", "menu"}:
        return words in _LIST_COMMANDS or answer in options
    if stage == "dish":
        return words in _DISH_COMMANDS
    if stage == "addon":  # the picker's exact message, or "no add-ons" / "done"
        from .addons import (
            is_no_addons,  # local: domain.addons imports this module's neighbours
        )

        return answer.lower().startswith("add-ons:") or is_no_addons(answer)
    spec = FIELD_BY_NAME.get(stage)
    if spec is None or not answer or not parse_answer(stage, answer, state).valid:
        return False
    return stage in _CLOSED_FIELDS or (spec.skippable and is_skip(answer))


# --------------------------------------------------------------------------
# Next action
# --------------------------------------------------------------------------


def field_is_open(state: Mapping[str, Any], field: str) -> bool:
    return state.get(field) in (None, "") and field not in (state.get("skipped_fields") or [])


def next_missing_field(state: Mapping[str, Any]) -> str | None:
    """First applicable intake field that is neither provided nor skipped."""
    for spec in FIELD_SPECS:
        if spec.applies(state) and field_is_open(state, spec.name) and not asked_after_catalogue(spec.name, state):
            return spec.name
    return None



def is_intake_stage(stage: str | None) -> bool:
    return stage in INTAKE_STAGES
