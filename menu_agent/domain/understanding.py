"""Structured LLM understanding contract and its Python screening.

The model returns an ``UnderstandingProposal`` (schema-enforced by structured
output). ``screen_proposal`` then applies evidence and consistency rules before
any candidate reaches the field validators. Nothing in a proposal can mutate
state, select a catalogue record, confirm, or write; it only proposes.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from menu_agent.domain.validation.event_delivery import (
    _TIME_PATTERN,
    _date_matches,
    parse_customer_date,
    parse_customer_time,
)

from ..contracts.understanding import (  # noqa: F401 - re-exported: the answer models live in contracts/
    MAX_CANDIDATES,
    MAX_EVIDENCE,
    MAX_REFERENCES,
    Action,
    CatalogueReference,
    CustomerQuestion,
    CustomerRequest,
    FieldCandidate,
    Intent,
    ProposalField,
    UnderstandingProposal,
)

# --------------------------------------------------------------------------
# Python screening
# --------------------------------------------------------------------------

_NUMBER_WORDS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
    "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13,
    "fourteen": 14, "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18,
    "nineteen": 19, "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50,
    "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90, "hundred": 100,
}
_TEXT_FIELDS = {
    "customer_name", "billing_attention", "billing_address", "occasion", "delivery_address",
    "delivery_attention", "special_instruction",
}
TEXT_FIELDS = frozenset(_TEXT_FIELDS)
# Descriptive text: a tidied value is confirmed with the customer. Identity text (names, contacts,
# address) is never suggested with words the customer did not say: it is rejected instead.
_DESCRIPTIVE_FIELDS = {"occasion", "special_instruction"}
_DIGIT_FIELDS = {"billing_postal_code", "billing_phone", "delivery_postal_code", "delivery_phone"}
_NEGATION = re.compile(r"\b(?:don'?t|do\s+not|no|not|never|without|isn'?t|aren'?t)\b", re.IGNORECASE)
_ENUM_EVIDENCE = {
    "delivery_type": {
        "DELIVERY": re.compile(r"\bdeliver", re.IGNORECASE),
        "SELF_COLLECT": re.compile(r"\b(?:self[- ]?collect|collect(?:ion)?|pick\s*up)\b", re.IGNORECASE),
    },
    "contact_type": {
        "COMPANY": re.compile(r"\b(?:company|corporate|business|firm|office)\b", re.IGNORECASE),
        "PERSON": re.compile(r"\b(?:person|individual|personal|private|myself|me|just me)\b", re.IGNORECASE),
    },
    "order_type": {
        "MENU": re.compile(r"\b(?:menu|catering|cater|food|lunch|dinner|breakfast|buffet|meal|bento)\b", re.IGNORECASE),
    },
}


ENUM_VALUES = {name: sorted(codes) for name, codes in _ENUM_EVIDENCE.items()}
BOOLEAN_FIELDS = ("lift_available", "parking_available", "setup_required")


def normalize_enum(name: str, value: str) -> str:
    """Map a free-text enum value ("delivered", "Corporate") to its code when unambiguous."""
    codes = _ENUM_EVIDENCE.get(name)
    if not codes or value.strip().upper() in codes:
        return value.strip().upper() if codes else value
    matches = [code for code, pattern in codes.items() if pattern.search(value)]
    return matches[0] if len(matches) == 1 else value


def _explicit_in_evidence(evidence: str, *, date: bool) -> str | None:
    """Parse the one explicit date/time the evidence contains.

    The evidence is already a verbatim message substring bound to this field by
    the model, so small wrappers ("around 11:30 am", "eating at 12:30") are
    allowed. Several tokens, negation, or no explicit token -> None (echo).
    """
    from . import validators  # local: validators is imported lazily elsewhere too

    evidence = validators.normalize_date_text(evidence) if date else validators.normalize_time_text(evidence)
    parse = parse_customer_date if date else parse_customer_time
    direct = parse(evidence)
    if direct is not None:
        return direct
    if _NEGATION.search(evidence) or "?" in evidence:
        return None
    matches = _date_matches(evidence) if date else list(_TIME_PATTERN.finditer(evidence))
    if len(matches) != 1:
        return None
    return parse(matches[0].group(0))


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().casefold()


def _number_in(evidence: str) -> int | None:
    digits = re.findall(r"(?<![\d.\-])\d+(?![\d.])", evidence)
    if len(digits) == 1:
        return int(digits[0])
    words = re.findall(r"[a-z]+", evidence.casefold())
    total = 0
    found = False
    for word in words:
        if word in _NUMBER_WORDS:
            value = _NUMBER_WORDS[word]
            total = total * value if value == 100 and total else total + value
            found = True
    return total if found else None


@dataclass
class ScreenedProposal:
    intent: str
    candidates: dict[str, str] = field(default_factory=dict)
    corrections: set[str] = field(default_factory=set)
    negated: dict[str, str] = field(default_factory=dict)
    clarifications: dict[str, str] = field(default_factory=dict)  # field -> proposed normalized value
    references: list[CatalogueReference] = field(default_factory=list)
    question_topic: str | None = None
    rejected: list[tuple[str, str]] = field(default_factory=list)  # (field, reason)
    needs_clarification: bool = False
    action: str = "none"
    edit_field: str | None = None
    unavailable_items: list[str] = field(default_factory=list)


_STOP_WORDS = frozenset({"a", "an", "the", "of", "for", "and", "my", "our", "his", "her", "their", "to", "at", "in",
                         "on", "with", "is", "it", "s"})


def _words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", re.sub(r"['’]s\b", "", text.casefold()))


def _text_support(value: str, message: str) -> str:
    """"ok" when every word of the value is in the message (any order), "echo" when only some are
    (ask the customer), "reject" when none of its meaningful words are."""
    said = set(_words(message))
    words = _words(value)
    if words and all(word in said for word in words):
        return "ok"
    meaningful = [w for w in words if w not in _STOP_WORDS]
    return "echo" if any(w in said for w in meaningful) else "reject"


def _evidence_ok(evidence: str, message: str) -> bool:
    return bool(evidence.strip()) and _norm(evidence) in _norm(message)


def screen_proposal(
    proposal: UnderstandingProposal,
    message: str,
    validated: Mapping[str, Any],
) -> ScreenedProposal:
    """Evidence and consistency checks; returns only screened candidates."""
    screened = ScreenedProposal(
        intent=proposal.intent,
        needs_clarification=proposal.needs_clarification,
        question_topic=proposal.question.topic if proposal.question else None,
        action=proposal.action,
        edit_field=proposal.edit_field,
        unavailable_items=[item.strip()[:80] for item in proposal.unavailable_items if item.strip()],
    )
    if len(proposal.fields) > MAX_CANDIDATES or len(proposal.catalogue_references) > MAX_REFERENCES:
        screened.rejected.append(("*", "too_many_items"))
        return screened
    values_by_field: dict[str, set[str]] = {}
    for candidate in proposal.fields:
        if not candidate.negated:
            values_by_field.setdefault(candidate.field, set()).add(
                _norm(normalize_enum(candidate.field, candidate.value)))
    contradictory = {name for name, values in values_by_field.items() if len(values) > 1}

    for candidate in proposal.fields:
        name, value = candidate.field, normalize_enum(candidate.field, candidate.value.strip())
        if name in contradictory:
            screened.rejected.append((name, "contradictory"))
            continue
        if candidate.negated:
            screened.negated[name] = value
            continue
        if candidate.source == "context":
            reference = candidate.context_field
            if reference is None or validated.get(reference) in (None, ""):
                screened.rejected.append((name, "context_reference_missing"))
                continue
            if _norm(str(validated[reference])) != _norm(value):
                screened.rejected.append((name, "context_value_mismatch"))
                continue
        elif name in _TEXT_FIELDS:
            # Free-text fields: the model may lift the value out of a whole paragraph
            # and tidy it; every word must come from the message, otherwise ask before using it.
            support = _text_support(value, message)
            if support == "echo" and name in _DESCRIPTIVE_FIELDS:
                screened.clarifications[name] = value
                continue
            if support != "ok":
                screened.rejected.append((name, "evidence_not_in_message"))
                continue
        elif not _evidence_ok(candidate.evidence, message):
            screened.rejected.append((name, "evidence_not_in_message"))
            continue
        else:
            reason = _value_consistency(name, value, candidate.evidence)
            if reason == "needs_echo":
                screened.clarifications[name] = value
                continue
            if reason:
                screened.rejected.append((name, reason))
                continue
        screened.candidates[name] = value
        if candidate.operation == "correct":
            screened.corrections.add(name)

    for reference in proposal.catalogue_references:
        if reference.action != "ask" and not reference.label.strip():
            screened.rejected.append(("catalogue_reference", "empty_label"))
            continue
        screened.references.append(reference)
    return screened


def _value_consistency(name: str, value: str, evidence: str) -> str | None:
    """Return None when the value is supported by the quoted evidence."""
    if name in {"event_date", "delivery_date"}:
        if _iso(value, date=True) is None:
            return "invalid_value"
        explicit = _explicit_in_evidence(evidence, date=True)
        if explicit is None:
            return "needs_echo"  # relative/yearless/vague: never applied silently
        # "10th December 2024, sorry, 2026": the words hold more than one date, so the model's
        # reading is checked with the customer ("Did you mean …?") instead of being dropped
        return None if explicit == _iso(value, date=True) else "needs_echo"
    if name in {"eating_time", "delivery_time_from"}:
        if _iso(value, date=False) is None:
            return "invalid_value"
        explicit = _explicit_in_evidence(evidence, date=False)
        if explicit is None:
            return "needs_echo"
        return None if explicit == _iso(value, date=False) else "value_differs_from_evidence"
    if name == "packs_count":
        if not re.fullmatch(r"\d+", value):
            return "not_a_whole_number"
        number = _number_in(evidence)
        return None if number == int(value) else "value_differs_from_evidence"
    if name == "customer_email":
        return None if _norm(value) in _norm(evidence) else "value_not_in_evidence"
    if name in _TEXT_FIELDS:
        return None if _norm(value) in _norm(evidence) else "value_not_in_evidence"
    if name in _DIGIT_FIELDS:
        digits = re.sub(r"\D", "", value)
        return None if digits and digits in re.sub(r"\D", "", evidence) else "value_not_in_evidence"
    if name in _ENUM_EVIDENCE:
        pattern = _ENUM_EVIDENCE[name].get(value.strip().upper())
        if pattern is None or not pattern.search(evidence):
            return "value_not_supported_by_evidence"
        if _NEGATION.search(evidence):
            return "negated_evidence"
        return None
    if name in {"lift_available", "parking_available", "setup_required"}:
        return None if value.strip().lower() in {"yes", "no", "true", "false"} else "not_yes_no"
    return None


def _iso(value: str, *, date: bool) -> str | None:
    return parse_customer_date(value) if date else parse_customer_time(value)
