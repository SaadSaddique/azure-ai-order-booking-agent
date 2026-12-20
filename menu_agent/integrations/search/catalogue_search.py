"""Recommendation data from the catalogue vector store.

Menus: the model gets its menus from the store (name, price, minimum guests, items and dishes), so
it can match on what is inside a menu. Three searches: what the customer wants, the best within the
budget, and the cheapest just above it, because the prompt's "closest alternative" rule needs them.

Groups: the model picks them from the store's entries (name and the menus inside) using the rules
in ``domain.recommendation``.

The approved list from ``MenuService`` only decides what may be offered, and a failed search
falls back to it. SQLite or Fabric still re-checks every selection before booking.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from menu_agent.domain.access import ActorContext

from ...domain import recommendation as recs
from ...domain.budget import parse_budget
from ...domain.catalogue import label

logger = logging.getLogger(__name__)

SEARCH_SIZE = 12
BUDGET_SIZE = 5
ABOVE_BUDGET_SIZE = 3
ABOVE_BUDGET_REACH = 1.5   # "just above": up to half as much again
GROUP_SEARCH_SIZE = 30     # every group: the rules decide, the search only reads them
MENU_NAMES_SHOWN = 300     # characters of a group's menu names given to the model
DISHES_SHOWN = 400         # characters of a menu's dishes given to the model

# Captured catering words that describe the event or the format, not what the customer wants to eat.
_NOT_A_PREFERENCE = frozenset({
    "banquet", "bento", "breakfast", "brunch", "buffet", "catering", "cocktail", "corporate", "dinner", "event",
    "food", "gathering", "guests", "high tea", "lunch", "meeting", "menu", "menus", "office", "packs", "party",
    "pax", "people", "tea", "wedding",
})

_retriever: Any = None
# who this turn is for, set once per turn (``searching_as``). Customers search the public menus,
# Sales Managers the private ones; the rules are the same. Unset means a customer (public), fail-closed.
_searcher: ContextVar[ActorContext | None] = ContextVar("menu_agent_searcher", default=None)


@contextmanager
def searching_as(actor: ActorContext) -> Iterator[None]:
    token = _searcher.set(actor)
    try:
        yield
    finally:
        _searcher.reset(token)


def searcher() -> ActorContext:
    return _searcher.get() or ActorContext.anonymous_customer()


def configure_vector_catalogue(retriever: Any) -> None:
    """Attach the retriever (app start-up); ``None`` switches the store off."""
    global _retriever
    _retriever = retriever


def preference(draft: Mapping[str, Any]) -> str:
    """What the customer said they want: food words they used and their special instruction."""
    terms = [t for t in draft.get("recommendation_terms") or [] if t not in _NOT_A_PREFERENCE]
    return " ".join([*terms, str(draft.get("special_instruction") or "").strip()]).strip()


def _query(draft: Mapping[str, Any], fallback: str = "", message: str = "") -> str:
    words = [str(draft.get("occasion") or "").strip(), preference(draft), message.strip()]
    return " ".join(filter(None, words)) or fallback


def _search(query: str, domain: str, top_k: int, equals: dict[str, Any] | None = None,
            at_most: dict[str, float] | None = None) -> list[Any]:
    return _retriever.invoke(query, actor=searcher(), reference_domain=domain, top_k=top_k,
                             equals=equals, at_most=at_most)


def _dishes(text: str) -> str:
    return text.split("Dishes: ", 1)[1][:DISHES_SHOWN] if "Dishes: " in text else ""


def _offered(document: Any) -> dict[str, Any]:
    """A menu for the model, entirely from the store's entry."""
    facts = document.metadata
    return {"code": facts["reference_code"], "name": facts["reference_label"], "price": facts.get("price"),
            "min_guests": facts.get("minPax"), "items": facts.get("noItem") or None,
            "dishes": _dishes(document.page_content)}


def menu_candidates(draft: Mapping[str, Any], menus: list[Mapping[str, Any]], group: str) -> list[dict] | None:
    """The chosen group's menus from the store, or ``None`` when it can't answer.

    ``menus`` are the approved, orderable menus: nothing else can come back.
    """
    if _retriever is None or not menus:
        return None
    guests = recs.profile(draft).guests
    room = {"minPax": guests} if guests else {}
    equals = {"menu_group_code": str(draft.get("menu_group"))}
    query = _query(draft, f"{group} menu")
    budget = parse_budget(str(draft.get("budget_per_pax"))) if draft.get("budget_per_pax") else None
    try:
        found = _search(query, "MENU", SEARCH_SIZE, equals, room)
        if budget is not None:
            found += _search(query, "MENU", BUDGET_SIZE, equals, {**room, "price": budget.high})
            above = _search(query, "MENU", SEARCH_SIZE, equals, {**room, "price": budget.high * ABOVE_BUDGET_REACH})
            found += sorted((d for d in above if d.metadata.get("price", 0) > budget.high),
                            key=lambda d: d.metadata["price"])[:ABOVE_BUDGET_SIZE]
    except Exception as error:  # noqa: BLE001 - the model still gets the approved menus
        logger.warning("vector_menus_failed category=%s", type(error).__name__)
        return None
    allowed = {str(menu.get("reference_code")) for menu in menus}
    unique = {d.metadata["reference_code"]: d for d in reversed(found) if d.metadata["reference_code"] in allowed}
    return [_offered(d) for d in reversed(unique.values())] or None


def group_candidates(draft: Mapping[str, Any], groups: list[Mapping[str, Any]]) -> list[dict] | None:
    """The groups for the model, read from the store in catalogue order (a tie keeps that order).

    ``groups`` are the approved groups with a menu for the guest count: nothing else can come back.
    """
    if _retriever is None or not groups:
        return None
    try:
        found = _search(_query(draft, "catering menu groups"), "MENU_GROUP", GROUP_SEARCH_SIZE)
    except Exception as error:  # noqa: BLE001 - the model still gets the approved groups
        logger.warning("vector_groups_failed category=%s", type(error).__name__)
        return None
    entries = {d.metadata["reference_code"]: d for d in found}
    if not entries:
        return None
    offered = []
    for group in groups:
        code = str(group.get("reference_code"))
        document = entries.get(code)
        text = document.page_content if document else ""
        offered.append({"code": code, "name": document.metadata["reference_label"] if document else label(group),
                        "menus": text.split("Menus: ", 1)[1][:MENU_NAMES_SHOWN] if "Menus: " in text else ""})
    return offered
