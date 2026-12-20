"""Self-collection is not offered for buffet menus.

A buffet menu is a menu of the BUFFET menu group, or any menu with "buffet" in its name (for example the GeBIZ,
festive and mini buffets). Both are settings, not word lists in the code:

* ``MENU_AGENT_NO_COLLECT_GROUPS``: menu group codes whose menus can't be collected (default ``BUFFET``)
* ``MENU_AGENT_NO_COLLECT_WORDS``: words that, in a menu's name, mark it as one (default ``buffet``)

For a self-collection order, these menus are left out of what is suggested and listed (a group whose menus are all
left out is not shown), a menu among them can't be chosen, and the order can't switch to self-collection while one
is chosen. Delivery orders and orders whose fulfilment isn't known yet see every menu.

the delivery details are asked after the menu, so most customers choose a menu before
saying how they get it. Buffets are listed with a note that they are delivery only; once one is chosen the order is
a delivery (the delivery form offers no self-collection), and asking to collect it gets the two ways forward.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from typing import Any

SELF_COLLECT = "SELF_COLLECT"
NOT_FOR_COLLECTION = "Self-collection isn't available for buffet menus"
DELIVERY_ONLY = "Buffet menus are delivery only."
DELIVERED = "Buffet menus are delivery only, so this order will be delivered."


def _setting(name: str, default: str) -> tuple[str, ...]:
    raw = os.getenv(name)
    value = default if raw is None else raw
    return tuple(part.strip() for part in value.split(",") if part.strip())


def _groups() -> set[str]:
    return {code.upper() for code in _setting("MENU_AGENT_NO_COLLECT_GROUPS", "BUFFET")}


def _words() -> tuple[str, ...]:
    return tuple(word.lower() for word in _setting("MENU_AGENT_NO_COLLECT_WORDS", "buffet"))


def _name(record: Mapping[str, Any]) -> str:
    text = " ".join(str(record.get(key) or "") for key in ("reference_label", "reference_label_2"))
    return re.sub(r"[_\W]+", " ", text).lower()  # "INTERNATIONAL_BUFFET_10+1" -> "international buffet 10 1"


def not_collectable(record: Mapping[str, Any]) -> bool:
    """True for a buffet menu group, or a menu of one, or a menu with a buffet word in its name."""
    if not isinstance(record, Mapping) or not record:
        return False
    groups = _groups()
    if record.get("reference_domain") == "MENU_GROUP":
        return str(record.get("reference_code") or "").upper() in groups
    if str(record.get("parent_code") or "").upper() in groups:
        return True
    name = _name(record)
    return any(re.search(rf"\b{re.escape(word)}\b", name) for word in _words())


def self_collect(draft: Mapping[str, Any]) -> bool:
    return draft.get("delivery_type") == SELF_COLLECT


def offered(records: list[dict], draft: Mapping[str, Any]) -> list[dict]:
    """The records this order can have: all of them, less the buffet ones for self-collection."""
    if not self_collect(draft):
        return list(records)
    return [record for record in records if not not_collectable(record)]


def offered_groups(groups: list[dict], menus: Mapping[str, list[dict]] | None,
                   draft: Mapping[str, Any]) -> tuple[list[dict], dict[str, list[dict]] | None]:
    """The groups and their menus this order can have: for self-collection, no buffet group, no buffet menu, and no
    group whose menus were all buffet menus (a group listed without menus stays as it was)."""
    groups = offered(groups, draft)
    if menus is None:
        return groups, None
    kept = {code: offered(listed, draft) for code, listed in menus.items()}
    code = "reference_code"
    return [g for g in groups if kept.get(g.get(code)) or not menus.get(g.get(code))], kept


def menu_problem(menu: Mapping[str, Any] | None, draft: Mapping[str, Any]) -> str | None:
    """Why this menu can't be chosen for this order, or None."""
    if self_collect(draft) and menu and not_collectable(menu):
        return (f"{NOT_FOR_COLLECTION}. Please choose another menu, or switch to delivery to keep this one.")
    return None


def switch_problem(state: Mapping[str, Any]) -> str | None:
    """Why the order can't switch to self-collection (its chosen menu is a buffet menu), or None."""
    menu = state.get("menu_record")
    if isinstance(menu, Mapping) and not_collectable(menu):
        return (f"{NOT_FOR_COLLECTION}, and your menu is one. Please choose delivery, or choose a different menu "
                "first to collect it yourself.")
    return None


def listing_note(records: list[dict], draft: Mapping[str, Any]) -> str:
    """a note when buffets are listed and the order's fulfilment isn't chosen yet, else ""."""
    if draft.get("delivery_type") or not any(not_collectable(record) for record in records):
        return ""
    return DELIVERY_ONLY


def delivery_only(draft: dict[str, Any]) -> str | None:
    """a buffet order with no fulfilment chosen becomes a delivery; returns what to tell the customer."""
    menu = draft.get("menu_record")
    if draft.get("delivery_type") or not isinstance(menu, Mapping) or not not_collectable(menu):
        return None
    draft["delivery_type"] = "DELIVERY"
    return DELIVERED
