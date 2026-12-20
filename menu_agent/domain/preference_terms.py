"""Catering words a customer uses ("halal", "vegetarian", "lunch"), kept on the draft as
``recommendation_terms`` to rank menu groups, menus and dishes later. Pure functions.

Moved unchanged from ``basic_qa.recommendation_service`` when the old Chroma
recommendation service was removed; only these two helpers were still in use.
"""

from __future__ import annotations

import re

SUPPORTED_TERMS = frozenset({
    "buffet", "banquet", "bento", "breakfast", "brunch", "catering",
    "cocktail", "corporate", "dinner", "event", "food", "gathering",
    "halal", "high tea", "lunch", "meeting", "office", "party",
    "tea", "vegetarian", "vegan", "wedding", "western", "asian",
    "italian", "indian", "japanese", "chinese", "seafood", "dessert",
    "thai", "malay", "peranakan", "nonya", "korean", "vietnamese", "mexican",
    "healthy", "spicy",
    "menu", "menus", "pax", "people", "guests", "packs",
})


def _lowered(message: str) -> str:
    return re.sub(r"\s+", " ", message.lower()).strip()


def extract_supported_terms(message: str) -> list[str]:
    """The supported terms in the message, longest first ("high tea" before "tea")."""
    lowered = _lowered(message)
    return [term for term in sorted(SUPPORTED_TERMS, key=lambda item: (-len(item), item))
            if re.search(rf"(?<!\w){re.escape(term)}(?!\w)", lowered)]


def retracted_terms(message: str) -> set[str]:
    """Terms the customer turned down: "sorry, not vegetarian", "no seafood", "non-veg"."""
    lowered = re.sub(r"\s+", " ", message.lower())
    return {term for term in SUPPORTED_TERMS if re.search(
        rf"\b(?:not|no|non|without|don'?t want|do not want)[ -](?:a |an |any )?{re.escape(term)}(?!\w)", lowered)}


def updated_terms(previous: list[str] | None, message: str) -> list[str]:
    """The draft's terms after this message: new terms added, turned-down terms removed, order kept."""
    retracted = retracted_terms(message)
    return [term for term in dict.fromkeys([*(previous or []), *extract_supported_terms(message)])
            if term not in retracted]
