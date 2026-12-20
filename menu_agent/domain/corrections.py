"""Fallback parser for corrections of earlier details ("make it 30 guests", "change the date to ...").

Used when there is no model proposal (the model's ``correct`` operations take priority).
It proposes candidate values only; the validators decide. (Moved from ``ChatService`` on.)
"""

from __future__ import annotations

import re

from menu_agent.domain.context_extractor import extract_context

# Fields that a correction phrase may change.
REVIEW_EDITABLE_FIELDS = ("occasion", "event_date", "packs_count", "eating_time", "budget_per_pax", "delivery_type")
_COUNT_WORDS = r"\b(?:guest|guests|people|persons|pax|pack|packs)\b"


def review_correction_candidates(message: str) -> dict[str, str]:
    """Obvious correction values in ``message`` (never trusted without validation)."""
    lowered = message.lower()
    candidates = extract_context(message)

    count = re.search(r"\b(?:guest|guests|people|persons|pax|pack|packs)"
                      r"(?:\s+(?:count|number))?\s*(?:to|of|is|=)?\s*(-?\d+)\b", lowered)
    if count and re.search(_COUNT_WORDS, lowered):
        candidates["packs_count"] = count.group(1)
    elif "packs_count" in candidates and not re.search(_COUNT_WORDS, lowered):
        candidates.pop("packs_count", None)

    occasion = re.search(r"\boccasion\b\s*(?:to|as|is|=)\s*(.+?)(?:[.!?]|$)", message, flags=re.IGNORECASE)
    if occasion:
        candidates["occasion"] = occasion.group(1).strip()

    date_target = re.search(r"\b(?:event\s+date|date)\b", lowered)
    if date_target and "event_date" not in candidates:
        date_value = re.search(r"\b(?:event\s+date|date)\b\s*(?:to|as|is|=)\s*(.+?)(?:[.!?]|$)",
                               message, flags=re.IGNORECASE)
        if date_value:
            candidates["event_date"] = date_value.group(1).strip()
    if not date_target:
        candidates.pop("event_date", None)

    if re.search(r"\b(?:eating|meal)\s+time\b", lowered):
        time_value = re.search(r"\b(?:eating|meal)\s+time\b\s*(?:to|as|is|=|of)\s*(.+?)(?:[.!?]|$)",
                               message, flags=re.IGNORECASE)
        if time_value:
            candidates["eating_time"] = time_value.group(1).strip()
    else:
        candidates.pop("eating_time", None)

    return {field: str(value) for field, value in candidates.items()
            if field in REVIEW_EDITABLE_FIELDS and field != "delivery_type"}
