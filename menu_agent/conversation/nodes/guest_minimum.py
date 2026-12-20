"""the answer to "keep N guests, or menus for M guests?" (deterministic).

* Keep: the guest count becomes the menu's minimum; the menu and dishes stay and the order goes back to the step
  it was on (the review is rebuilt by ``revalidate_catalogue``).
* Menus: the menu and its dishes are removed (add-ons and details stay) and the same group's menus that suit the
  new guest count are shown; when none of them do, the menu groups are recommended again.
* Anything else: the question is asked again. A new guest count goes through ``edit_order`` instead, which checks
  it the same way.
"""

from __future__ import annotations

from menu_agent.integrations.fabric.connection import FabricConnectionError

from ...domain import guest_minimum
from ...domain import recommendation as recs
from ...domain.catalogue import clear_menu, label
from ...domain.field_specs import CATALOGUE_STAGES
from ...domain.state import OrderDraft
from ...presentation import replies
from ..state import GraphDeps, GraphState, actor_from_state
from .catalogue import clear_group, menu_prompt, stage_prompt
from .catalogue_selection import catalogue_failure


def guest_minimum_answer(state: GraphState, deps: GraphDeps) -> dict:
    draft = state["order"].to_legacy()
    pending = draft.get(guest_minimum.PENDING) or {}
    back = pending.get("stage") or draft.get("stage")
    short = guest_minimum.shortfall(draft)
    choice = guest_minimum.reading(state["message"], draft) if short is not None else guest_minimum.KEEP
    if choice is None:
        return _result(draft, [guest_minimum.question(draft)], "asked_again")
    draft.pop(guest_minimum.PENDING, None)
    actor = actor_from_state(state)
    try:
        if choice == guest_minimum.KEEP:
            parts = []
            if short is not None:
                minimum, count = short
                draft["packs_count"] = minimum
                parts.append(replies.updated([("packs_count", "Guests", count, minimum)]))
            draft["stage"] = back
            if back in CATALOGUE_STAGES:
                parts.append(stage_prompt(deps, draft, actor))
            return _result(draft, parts, "kept")  # at the review, revalidate_catalogue adds the review
        return _result(draft, _menus_for(deps, draft, actor, short[1]), "menus")
    except FabricConnectionError as error:
        return catalogue_failure(state, deps, error)


def _menus_for(deps: GraphDeps, draft: dict, actor, count: int) -> list[str]:
    menu = draft.get("menu_record") or {}
    group = draft.get("menu_group_record") or {}
    clear_menu(draft)
    removed = f"Sure, I've removed {label(menu)} and its dishes."
    menus = list(deps.catalogue.menus(draft["menu_group"], actor)) if draft.get("menu_group") else []
    suited = [m for m in menus if recs.fits(m, count)]
    if suited:
        draft["stage"] = "menu"
        return [removed, menu_prompt(draft, suited)]
    name = replies.group_name(group) if group else "this group"
    clear_group(draft)
    draft["stage"] = "menu_group"
    return [removed, f"No {name} menu takes {count} guests, so here are other options.",
            stage_prompt(deps, draft, actor)]


def _result(draft: dict, parts: list[str], result: str) -> dict:
    return {"order": OrderDraft.from_legacy(draft), "reply_parts": [p for p in parts if p],
            "trace": [{"node": "guest_minimum", "result": result, "stage": draft.get("stage")}]}
