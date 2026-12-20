"""Decide model eligibility and build the minimized context (deterministic)."""

from __future__ import annotations

from menu_agent.integrations.fabric.connection import FabricConnectionError

from ...domain.context import build_context_projection
from ...domain.policies import is_confirmation, needs_no_model
from ...presentation import replies
from ...services.confirmation import BLOCKING_STATUSES
from ..state import GraphDeps, GraphState, actor_from_state


def _catalogue_options(state: GraphState, deps: GraphDeps, draft: dict) -> list[str]:
    stage = draft.get("stage")
    actor = actor_from_state(state)
    catalogue = deps.catalogue
    try:
        if stage == "menu_group":
            groups = catalogue.menu_groups(actor)
            # the name the customer was shown too ("Mini Buffet / Party Sets" for MINI_TAKEAWAY)
            shown = [replies.GROUP_NAMES[code] for g in groups
                     if (code := str(g.get("reference_code") or "").upper()) in replies.GROUP_ALIASES]
            return [*catalogue.labels(groups), *shown]
        if stage == "menu" and draft.get("menu_group"):
            # Every menu: a name left out reads as "not on the menu" to the model.
            menus = catalogue.menus(draft["menu_group"], actor)
            return catalogue.labels(menus, limit=len(menus))
        if stage in {"dish", "addon", "complete"} and draft.get("menu"):
            # review too: edits like "change sandwich to biscuit" need the menu's dishes
            return catalogue.labels(catalogue.dishes(
                draft["menu"], draft.get("menu_group"), actor, validated_menu=draft.get("menu_record")), limit=60)
    except FabricConnectionError:
        return []  # the catalogue node reports the failure; the model just sees no options
    return []


def _addon_labels(state: GraphState, deps: GraphDeps, draft: dict) -> list[str]:
    """Add-on names for the model at the add-on step and the review, each name once."""
    if draft.get("stage") not in {"addon", "complete"}:
        return []
    try:
        items = deps.catalogue.addons(draft.get("menu_group"), actor_from_state(state))
        return sorted({str(r.get("reference_label")) for r in items if r.get("reference_label")},
                      key=str.lower)
    except FabricConnectionError:
        return []


def _suggested_labels(state: GraphState, deps: GraphDeps, draft: dict) -> list[str]:
    shown = [tuple(i) for i in draft.get("dish_suggestions") or []]
    try:
        dishes = deps.catalogue.dishes(draft["menu"], draft.get("menu_group"), actor_from_state(state),
                                       validated_menu=draft.get("menu_record"))
    except (FabricConnectionError, KeyError):
        return []
    by_id = {(str(d.get("reference_domain")), str(d.get("reference_code")), str(d.get("parent_code"))):
             str(d.get("reference_label")) for d in dishes}
    return [by_id[i] for i in shown if i in by_id]


def build_context(state: GraphState, deps: GraphDeps) -> dict:
    draft = state["order"].to_legacy()
    confirmed = draft.get("order_status") == "CONFIRMED"
    eligible = (
        deps.understanding is not None
        and not is_confirmation(state["message"])
        and (
            (state.get("submission_status") not in BLOCKING_STATUSES and not confirmed)
            # after confirmation the model only reads customer requests (a new order, my orders)
            or (confirmed and bool(state.get("customers_on")))
        )
    )
    if not eligible:
        return {"model_eligible": False, "context": {},
                "trace": [{"node": "build_context_projection", "eligible": False}]}
    options = _catalogue_options(state, deps, draft)
    if needs_no_model(state["message"], draft, options):
        return {"model_eligible": False, "context": {},
                "trace": [{"node": "build_context_projection", "eligible": False, "exact_answer": True}]}
    suggested = _suggested_labels(state, deps, draft) if draft.get("dish_suggestions") else []
    context = build_context_projection(draft, catalogue_options=options, suggested=suggested,
                                       addon_options=_addon_labels(state, deps, draft))
    return {
        "model_eligible": True,
        "context": context.model_dump(),
        "trace": [{"node": "build_context_projection", "eligible": True,
                   "history_turns": len(context.history), "options": len(context.catalogue_options)}],
    }
