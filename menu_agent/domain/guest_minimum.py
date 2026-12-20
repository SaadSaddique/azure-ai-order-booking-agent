"""the guest count below the chosen menu's minimum.

When the guests drop below the chosen menu's minimum (``minPax``), the order is not priced or confirmed as it
is. The customer is asked once: keep the menu at its minimum guest count, or see menus that suit the new count.

    "Deluxe Buffet needs at least 30 guests, and your order is now for 15. Would you like to keep 30 guests, or
    shall I suggest menus for 15 guests?"   [Keep 30 guests] [Menus for 15 guests]

A new number typed instead is checked again in the same way. The question is open while ``PENDING`` is in the
draft (``{"stage": the step to go back to}``). Python only; the model is not asked.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from .catalogue import label
from .recommendation import fits, min_pax

PENDING = "guest_minimum_asked"
KEEP, MENUS = "keep", "menus"

_KEEP = re.compile(r"\b(?:keep|yes|yeah|yep|sure|ok(?:ay)?|fine|stay|stick)\b", re.IGNORECASE)
_MENUS = re.compile(r"\b(?:menus|suggest|recommend|other|another|different|change|new menu|no|nope|show)\b",
                    re.IGNORECASE)


def guests(draft: Mapping[str, Any]) -> int | None:
    try:
        return int(str(draft.get("packs_count")).strip())
    except (TypeError, ValueError):
        return None


def shortfall(draft: Mapping[str, Any]) -> tuple[int, int] | None:
    """(the menu's minimum, the guests) when a menu is chosen and the guests are below its minimum, else None."""
    menu = draft.get("menu_record")
    count = guests(draft)
    if not isinstance(menu, Mapping) or count is None or fits(menu, count):
        return None
    return int(min_pax(menu) or 0), count


def ask(draft: dict[str, Any], back_to: str | None) -> str:
    """Open the question (the draft remembers the step to go back to) and return it."""
    draft[PENDING] = {"stage": back_to or draft.get("stage")}
    return question(draft)


def question(draft: Mapping[str, Any]) -> str:
    short = shortfall(draft)
    if short is None:
        return ""
    minimum, count = short
    return (f"{label(draft['menu_record'])} needs at least {minimum} guests, and your order is now for {count}. "
            f"Would you like to keep {minimum} guests, or shall I suggest menus for {count} guests?")


def choices(draft: Mapping[str, Any]) -> list[str]:
    """The two buttons (each at most 20 characters for WhatsApp: guests are at most 200)."""
    short = shortfall(draft)
    if short is None:
        return []
    minimum, count = short
    return [f"Keep {minimum} guests", f"Menus for {count} guests"]


def reading(message: str, draft: Mapping[str, Any]) -> str | None:
    """``KEEP``, ``MENUS`` or None (not an answer to the question)."""
    text = " ".join(str(message or "").split()).strip(" .!").lower()
    keep_chip, menus_chip = ([c.lower() for c in choices(draft)] + ["", ""])[:2]
    if text and text == keep_chip:
        return KEEP
    if text and text == menus_chip:
        return MENUS
    wants_menus = bool(_MENUS.search(text))
    if _KEEP.search(text) and not wants_menus:
        return KEEP
    return MENUS if wants_menus else None
