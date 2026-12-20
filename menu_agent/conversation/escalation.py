"""When a turn calls a CSO into the customer's WhatsApp chat.

Only for turns whose ``channel`` carries ``"cso": True``: the WhatsApp webhook sets it with ``MENU_AGENT_CSO_HANDOFF``
on (not on the web, a phone-only call or a call linked to the chat). The channel then raises the invite
(``channels/whatsapp/cso.py``); this module only says why.

* ``allergy`` / ``halal``: the customer disclosed the need (``nodes/dietary.py`` sets ``cso_invite``).
* ``validation_failures``: the customer's answer was refused and asked again (``validation_rejected``) this many
  turns in a row, at any steps (``MENU_AGENT_CSO_REJECTED_TURNS``, default 5, owner). The channel then
  *offers* a CSO (Talk to our team / Try again) instead of calling one in.
* ``stuck_step``: the same order question was asked again, with nothing taken from the answers, this many turns in a
  row (``MENU_AGENT_CSO_STUCK_TURNS``, default 3).

A question, a look around the menus or an answer the rules handled (``customer_handled``) neither counts nor resets.
Any progress resets both counts. The counts live in the draft (``cso_streak``) between turns.
"""

from __future__ import annotations

import os
from typing import Any

from ..domain.policies import is_intake_stage
from .nodes import dietary

STREAK = "cso_streak"
# who handled the order, kept in the draft so the booking hand-off carries it
CSO_INVOLVED, CSO_ACTOR, CONFIRMED_BY = "cso_involved", "cso_actor_id", "confirmed_by"
STUCK_SETTING, REJECTED_SETTING = "MENU_AGENT_CSO_STUCK_TURNS", "MENU_AGENT_CSO_REJECTED_TURNS"
NEUTRAL_NODES = frozenset({"answer_question", "explore", "price_breakdown", "customer_request"})


def _turns(name: str, default: int = 3) -> int:
    try:
        return max(2, int(os.getenv(name, "").strip() or default))
    except ValueError:
        return default


def cso_turn(channel: dict[str, Any] | None) -> bool:
    """This turn may call a CSO in."""
    return bool((channel or {}).get("cso"))


def cso_marks(draft: dict[str, Any], channel: dict[str, Any] | None) -> None:
    """, before the turn (as Sales Manager): a turn of the order with a CSO in the chat
    (``channel["cso_active"]``) ends a halal/allergy pause (the CSO deals with the needs) and records the CSO;
    ``cso_confirm``: the CSO is confirming. ``confirmed_by`` is ``cso`` only for that turn's order: any other turn of
    an order not yet confirmed drops it (the customer then confirms it themselves)."""
    channel = channel or {}
    confirming = bool(channel.get("cso_active") and channel.get("cso_confirm"))
    if draft.get("order_status") != "CONFIRMED":
        if confirming:
            draft[CONFIRMED_BY] = "cso"
        else:
            draft.pop(CONFIRMED_BY, None)
    if not channel.get("cso_active"):
        return
    dietary.lift_hold(draft)
    draft[CSO_INVOLVED] = True
    if channel.get("cso_actor_id"):
        draft[CSO_ACTOR] = str(channel["cso_actor_id"])


def invite_for_turn(draft: dict[str, Any], result: dict[str, Any], stage_before: str | None) -> str | None:
    """Why this turn calls a CSO in, or None. ``draft``: the order after the turn (its counts are updated);
    ``result``: the turn's graph values."""
    if not cso_turn(result.get("channel")):
        return None
    if result.get("cso_invite"):
        draft.pop(STREAK, None)
        return str(result["cso_invite"])
    if draft.get("order_status") == "CONFIRMED":
        draft.pop(STREAK, None)
        return None
    nodes = {entry.get("node") for entry in result.get("trace") or []}
    if nodes & NEUTRAL_NODES or result.get("customer_handled") or result.get("exploring"):
        return None
    stage = draft.get("stage")
    rejected = bool(result.get("validation_rejected"))
    took = bool(result.get("applied_fields") or result.get("corrections"))
    if not rejected and (took or stage != stage_before):
        draft.pop(STREAK, None)
        return None
    streak = dict(draft.get(STREAK) or {})
    streak["rejected"] = int(streak.get("rejected") or 0) + 1 if rejected else 0
    # fix: a refused answer counts only towards validation_failures (offered after 5); "stuck" is a
    # question asked again with nothing refused (unclear answers). Before, 3 refusals at one question also made 3
    # stuck turns, so stuck_step called a CSO in before the offer could come.
    if not rejected:
        same = stage == stage_before and is_intake_stage(stage)
        streak["stuck"] = (int(streak.get("stuck") or 0) + 1 if streak.get("stage") == stage else 1) if same else 0
        streak["stage"] = stage
    streak.setdefault("stuck", 0)
    if streak["rejected"] >= _turns(REJECTED_SETTING, 5):
        draft.pop(STREAK, None)
        return "validation_failures"
    if streak["stuck"] >= _turns(STUCK_SETTING):
        draft.pop(STREAK, None)
        return "stuck_step"
    draft[STREAK] = streak
    return None
