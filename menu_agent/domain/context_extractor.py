"""Small, deterministic extraction helpers for natural customer messages.

This module proposes values only. ChatService remains responsible for validating
the proposals and deciding which state changes are allowed.
"""

from __future__ import annotations

import re

from .validation.event_delivery import parse_customer_date, parse_customer_time

_COUNT_PATTERN = re.compile(
    r"\b(\d+)\s*(?:people|persons|guests|pax|packs|boys|girls|friends|kids|children|adults|staff|colleagues|"
    r"attendees)\b|\b(?:for|of)\s+(\d+)\b",
    re.IGNORECASE,
)
_AMBIGUOUS_COUNT_PATTERN = re.compile(
    r"\b(?:about|around|approximately|between)?\s*\d+\s*"
    r"(?:or|and|to|-)\s*\d+\s*(?:people|persons|guests|pax|packs)\b",
    re.IGNORECASE,
)


def count_input_has_multiple_values(message: str) -> bool:
    """Return whether a message gives a range or alternatives for a count."""
    if not isinstance(message, str):
        return False
    return bool(_AMBIGUOUS_COUNT_PATTERN.search(message))


def extract_context(message: str) -> dict[str, str]:
    """Extract obvious booking values without treating free text as trusted data."""
    text = message.strip()
    lowered = text.lower()
    result: dict[str, str] = {}

    # A bare catalogue term such as "menu group" is not evidence that the
    # customer wants to start a catering order.  Keep the positive intake
    # vocabulary, while leaving catalogue-only or instructional text to the
    # opening intent boundary.
    if lowered in {"menu", "menu catering"} or re.search(
        r"\b(catering|lunch|dinner|breakfast|buffet|meal|food)\b", lowered
    ):
        result["order_type"] = "MENU"

    if re.search(r"\b(company|corporate|business)\b(?!@)", lowered):
        result["contact_type"] = "COMPANY"
    elif re.search(r"\b(person|individual|private customer|myself|for me|just me)\b(?!@)", lowered):
        result["contact_type"] = "PERSON"

    email = re.search(r"\b[^\s@]+@[^\s@]+\.[^\s@]+\b", text)
    if email:
        result["customer_email"] = email.group(0)

    name = re.search(
        r"\b(?:my name is|name is|i am|i'm)\s+([A-Za-z][A-Za-z .'-]{1,99})",
        text,
        flags=re.IGNORECASE,
    )
    if name:
        candidate = re.split(
            r"\s+(?:and|for|with)\s+",
            name.group(1),
            maxsplit=1,
            flags=re.IGNORECASE,
        )[0].strip(" .,;")
        introducer = name.group(0).casefold()
        first_word = candidate.casefold().split(maxsplit=1)[0] if candidate else ""
        non_name_predicates = {
            "available",
            "certain",
            "happy",
            "interested",
            "looking",
            "planning",
            "ready",
            "sorry",
            "sure",
            "trying",
            "uncertain",
            "unsure",
        }
        uncertainty_phrase = re.search(
            r"\b(?:not\s+sure|not\s+certain)\b", candidate, flags=re.IGNORECASE
        )
        if (
            candidate
            and not (
                introducer.startswith(("i am ", "i'm "))
                and (first_word in non_name_predicates or uncertainty_phrase)
            )
        ):
            result["customer_name"] = candidate

    count = _COUNT_PATTERN.search(lowered)
    if count and not count_input_has_multiple_values(text):
        result["packs_count"] = next(value for value in count.groups() if value)

    # What the event is comes before the meal: "a birthday dinner" is a birthday.
    occasion = re.search(r"\b(birthday|anniversary|christmas|chinese new year|hari raya|deepavali)\b", lowered) or re.search(
        r"\b(lunch|dinner|breakfast|corporate event|office event|wedding|party|meeting)\b",
        lowered,
    )
    if occasion:
        result["occasion"] = occasion.group(1)

    parsed_date = parse_customer_date(text)
    if parsed_date:
        result["event_date"] = parsed_date

    parsed_time = parse_customer_time(text)
    if parsed_time:
        result["eating_time"] = parsed_time

    if re.search(r"\bself[- ]?collect|collection|pick ?up\b", lowered):
        result["delivery_type"] = "SELF_COLLECT"
    elif re.search(r"\bdeliver(?:y|ed)?\b", lowered):
        result["delivery_type"] = "DELIVERY"

    return result
