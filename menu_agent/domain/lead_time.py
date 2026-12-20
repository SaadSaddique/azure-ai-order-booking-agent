"""the delivery or collection time follows the menu's rule in the booking system.

Client: "Collection time should follow the menus if not filled in by customer". The booking system keeps the rules
(how many minutes before eating, by menu, menu group, delivery type and guests); the Menu Agent asks it
(``integrations/booking_handoff/lead_time_client.py``) once the menu group, menu, delivery type and guests are
known, and again when one of them changes. The answer is kept on the order (``delivery_lead_time``).

* delivery and self-collection alike, the rule's time (eating time less the rule's
  minutes) is filled in and shown on the review, where it can be changed. A time the customer gave is never
  replaced.
* the delivery details, the time with them, come after the menu, dishes and add-ons
  (``field_specs.asked_after_catalogue``); the time waits for the delivery type, so the rule fills it first.
* No rule (``available: false``), or the booking system couldn't be asked: nothing is filled and nothing is
  suggested ( 1 hour before eating is gone). A delivery is asked its time before the review; a
  self-collection stays empty and the team sets it.
* Seminar packages: the first part's menu (the morning break) is asked about, as it is delivered first.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Mapping
from typing import Any

from . import seminar, validators

logger = logging.getLogger(__name__)

LEAD_TIME = "delivery_lead_time"    # {"key": [group, menu, type, guests], "minutes": int | None}
FILLED = "collection_time_filled"   # the collection time filled from the rule (a different one is the customer's)
FIELD = "delivery_time_from"
TYPES = ("DELIVERY", "SELF_COLLECT")

Lookup = Callable[[str, str, str, int], "int | None"]


def request_key(state: Mapping[str, Any]) -> list[Any] | None:
    """What the booking system is asked: [menu group, menu, delivery type, guests]; None until all are known."""
    group, menu = state.get("menu_group"), state.get("menu")
    kind = str(state.get("delivery_type") or "").upper()
    try:
        guests = int(str(state.get("packs_count")))
    except ValueError:
        return None
    if not group or not menu or kind not in TYPES or guests < 1:
        return None
    parts = seminar.parts(state.get("menu_record") if isinstance(state.get("menu_record"), Mapping) else None)
    if parts and parts[0].get("menu_id"):
        menu = parts[0]["menu_id"]
    return [str(group), str(menu), kind, guests]


def known_offset(state: Mapping[str, Any]) -> tuple[bool, int | None]:
    """(answered for this order as it stands, minutes or None for "no rule")."""
    stored, key = state.get(LEAD_TIME), request_key(state)
    if key is not None and isinstance(stored, Mapping) and stored.get("key") == key:
        minutes = stored.get("minutes")
        return True, minutes if isinstance(minutes, int) and not isinstance(minutes, bool) else None
    return False, None


def time_before(state: Mapping[str, Any], minutes: int) -> str | None:
    """The eating time less ``minutes`` ("HH:MM"); None without an eating time, or before the earliest time (07:00)
    or the day before."""
    match = re.fullmatch(r"(\d{1,2}):(\d{2})(?::\d{2})?", str(state.get("eating_time") or "").strip())
    if not match:
        return None
    total = int(match.group(1)) * 60 + int(match.group(2)) - minutes
    earliest = re.fullmatch(r"(\d{1,2}):(\d{2})", validators.policy().earliest_time)
    if total < 0 or (earliest and total < int(earliest.group(1)) * 60 + int(earliest.group(2))):
        return None
    return f"{total // 60:02d}:{total % 60:02d}"


def suggested_minutes(state: Mapping[str, Any]) -> int | None:
    """The minutes before eating to suggest: the rule's; None when there is no rule or it isn't known."""
    known, minutes = known_offset(state)
    return minutes if known else None


def before_words(minutes: int) -> str:
    """90 -> "1 hour 30 minutes" (how long before eating, as the agent says it)."""
    hours, rest = divmod(minutes, 60)
    words = [f"{hours} hour{'s' if hours != 1 else ''}"] if hours else []
    if rest or not hours:
        words.append(f"{rest} minute{'s' if rest != 1 else ''}")
    return " ".join(words)


def refresh(state: dict[str, Any], lookup: Lookup | None) -> None:
    """Ask the booking system when the order's menu, delivery type or guests are new, then fill the collection time."""
    key = request_key(state)
    if key is not None and lookup is not None and not known_offset(state)[0]:
        try:
            minutes = lookup(*key)
        except Exception as error:  # noqa: BLE001 - asked again on a later turn; the reason, never a secret
            logger.warning("lead_time_unavailable category=%s", type(error).__name__)
        else:
            state[LEAD_TIME] = {"key": key, "minutes": minutes}
    fill_time(state)


def collection_note(state: Mapping[str, Any], before: str | None) -> str | None:
    """a self-collection whose time was set from the rule only after the collection
    date was asked (the booking system answered late) is told it in this reply. None when the date question, which
    says the time itself, is this turn's question, or nothing new was set."""
    current = state.get(FILLED)
    if (not current or current == before or str(state.get("delivery_type") or "").upper() != "SELF_COLLECT"
            or state.get(FIELD) != current or state.get("stage") == "delivery_date"):
        return None
    from .field_specs import clock  # local: field_specs imports this module
    return f"Your order will be ready for collection at {clock(current)}."


def fill_time(state: dict[str, Any]) -> None:
    """A delivery, or a self-collection that isn't asked a time, gets the rule's time; a time the customer
    gave is kept. A filled time goes when it no longer applies (another menu without a rule, a new eating time that
    rules it out)."""
    filled, current = state.get(FILLED), state.get(FIELD)
    ours = filled is not None and current == filled
    if current not in (None, "") and not ours:
        return  # the customer's own time
    wanted = None
    kind = str(state.get("delivery_type") or "").upper()
    if kind == "DELIVERY" or (kind == "SELF_COLLECT" and not validators.policy().require_collection_time):
        known, minutes = known_offset(state)
        if known and minutes is not None:
            wanted = time_before(state, minutes)
            if wanted and validators.value_problem(FIELD, wanted, state):
                wanted = None
    if wanted:
        state[FIELD], state[FILLED] = wanted, wanted
    elif ours:
        state[FIELD] = None
        state.pop(FILLED, None)
