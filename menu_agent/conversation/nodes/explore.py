""""Explore menus" on WhatsApp, for customers who only want to look around.

The customer taps "Explore menus" (or says "just browsing") instead of New / Existing customer and sees every
public menu group, then the menus of a group, then the dishes of a menu, ten list rows at a time with "More" and
a way back up. Nothing is suggested and nothing is asked: no details are needed to look.

"Order this menu" (under a menu's dishes) starts a normal order that keeps that menu: New / Existing customer,
then the usual details, then the menu-group recommendation is skipped and the customer goes straight to the menu's
dishes if it still suits their guest count (``catalogue.take_explored_menu``). "Start an order" starts the usual
order with recommendations. Every row and button carries the codes it stands for, so a tap on an older message (even
after the conversation expired) opens or orders the right menu.

The model is not called while exploring: taps are exact, and typed navigation ("back", "more", a group or menu
name, "start an order") is matched by rules, so nothing typed here can be saved as an order detail.

 "Explore menus" also works in the middle of an unconfirmed order (it only
worked before the first order question, so mid-order it listed group codes and "We'll choose the menu right after a
few order details"). The order is kept as it is; every list and the dishes view carry "Back to my order", which
asks the pending question again. "Order this menu" puts the menu in the order (replacing a menu group or menu
already chosen, with its dishes and add-ons) and the order carries on from there.

exploring starts with the kind of catering, "Takeaway" or "Buffets & events" (two
buttons), and then lists only that kind's groups: Takeaway is Mini Buffet / Party Sets, Bento, Packed Meal and
Festive Takeaway (in that order); every other group is Buffets & events, Buffet first. The catalogue has no such field:
the split is ours (``TAKEAWAY_GROUPS``) and only changes what Explore shows.
"""

from __future__ import annotations

import re

from menu_agent.integrations.fabric.connection import FabricConnectionError

from ...domain import recommendation as recs
from ...domain.catalogue import clear_group, identity, label, resume_stage
from ...domain.state import OrderDraft
from ...presentation.copy import (
    EXPLORE_BACK,
    EXPLORE_GONE,
    EXPLORE_HELP,
    EXPLORE_IN_ORDER_WELCOME,
    EXPLORE_KIND_FACTS,
    EXPLORE_KINDS,
    EXPLORE_START,
    EXPLORE_WELCOME,
    explore_order_menu,
    explore_switch_menu,
)
from ...presentation.replies import group_aliases, group_name, quick_replies
from ...presentation.ui_blocks import display_name
from ...services.customer_session import on_whatsapp
from ..state import GraphDeps, GraphState, actor_from_state
from .catalogue import (
    EXPLORED_MENU,  # the menu "Order this menu" keeps; taken at the menu-group step
)
from .catalogue_selection import catalogue_failure

EXPLORE = "explore"  # draft: {"level": "kinds" | "groups" | "menus" | "dishes", "kind", "group", "menu", "page"}
IN_ORDER = "explore_in_order"  # draft flag, exploring from an order already started
EXPLORE_BUTTON = "Explore menus"
GROUP_ID, MENU_ID, ORDER_ID = "Explore group: ", "Explore menu: ", "Order menu: "
MORE_GROUPS, MORE_MENUS, ALL_GROUPS = "More menu groups", "More menus", "All menu groups"
OTHER_MENUS, START_ORDER = "Other menus", "Start an order"
BACK_TO_ORDER = "Back to my order"
NEW_OR_EXISTING = ["New customer", "Existing customer"]
GROUP_ROWS, MENU_ROWS = 8, 8  # a WhatsApp list has 10 rows: the rest are "More" and the other kind / all groups
# Takeaway or Buffets & events first; the takeaway groups in the order shown
TAKEAWAY, BUFFETS = "Takeaway", "Buffets & events"
KINDS = {"takeaway": TAKEAWAY, "buffet": BUFFETS}
TAKEAWAY_GROUPS = ("MINI_TAKEAWAY", "BENTO", "PACKED_MEAL", "FESTIVE_TKY")
BUFFETS_FIRST = ("BUFFET",)
# a group's own name ("Bento", "Party sets") opens that group, so only the kinds' own words are here
_KIND_WORDS = {"takeaway": re.compile(r"\btake[ -]?aways?\b", re.IGNORECASE),
               "buffet": re.compile(r"\b(?:full )?buffets?\b|\bevents?\b", re.IGNORECASE)}
_SEPARATOR = " | "

_BROWSE = re.compile(r"\b(?:explore|exploring|just (?:looking|browsing|checking)|browse|browsing|window shopping|"
                     r"look(?:ing)? around|see (?:your|the|all) menus?|show me (?:your|the|all) menus?)\b",
                     re.IGNORECASE)
_ORDER = re.compile(r"\b(?:start (?:an |my |the )?order|i (?:want|would like|'d like) to order|place (?:an )?order|"
                    r"order now|new order|make an order)\b", re.IGNORECASE)
_GROUPS = re.compile(r"^\s*(?:back to )?(?:all )?(?:menu )?groups?\s*[.!]?\s*$|^\s*(?:other|all) (?:menu )?groups\b"
                     r"|^\s*menu groups\b", re.IGNORECASE)
_BACK = re.compile(r"^\s*(?:go )?back\s*[.!]?\s*$", re.IGNORECASE)
_MENUS = re.compile(r"^\s*(?:back to )?(?:the )?(?:other )?menus\s*[.!]?\s*$", re.IGNORECASE)
_MORE = re.compile(r"^\s*(?:show )?(?:me )?more\b|^\s*next\b", re.IGNORECASE)
# in an order only plain browse words start exploring ("show me the menus" stays a catalogue question)
_BROWSE_IN_ORDER = re.compile(r"\b(?:explore|exploring|browse|browsing|just (?:looking|browsing))\b", re.IGNORECASE)
_BACK_TO_ORDER = re.compile(r"\b(?:back to (?:my |the )?order|(?:continue|resume) (?:with )?(?:my |the )?order|"
                            r"carry on (?:with )?(?:my |the )?order)\b", re.IGNORECASE)


def _codes(text: str, prefix: str) -> list[str]:
    return [part.strip() for part in text[len(prefix):].split(_SEPARATOR.strip())]


def wants_explore(state: GraphState, draft: dict) -> bool:
    """This WhatsApp turn is for exploring: already exploring, a tap from an explore message (any time), or
    "Explore menus" / "just browsing" in an order that isn't confirmed (at any step, not only before the
    order has started)."""
    if not on_whatsapp(state.get("channel")):
        return False
    message = (state["message"] or "").strip()
    if draft.get(EXPLORE) or message.startswith((GROUP_ID, MENU_ID, ORDER_ID)):
        return True
    if draft.get("order_status") == "CONFIRMED":
        return False
    if message == EXPLORE_BUTTON:
        return True
    words = _BROWSE if draft.get("stage") == "order_type" else _BROWSE_IN_ORDER
    return bool(words.search(message))


def _in_order(draft: dict) -> bool:
    """an order has started (its first question was asked or answered)."""
    return draft.get("stage") not in (None, "", "order_type")


def leaves_for_order(state: GraphState, draft: dict) -> bool:
    """A tap on an older "New customer" / "Existing customer" button while exploring: the order starts there."""
    return bool(draft.get(EXPLORE)) and (state["message"] or "").strip() in NEW_OR_EXISTING


def _groups(deps: GraphDeps, actor) -> list[dict]:
    return list(deps.catalogue.menu_groups(actor))


def kind_of(group: dict) -> str:
    """"takeaway" for the takeaway groups, "buffet" for every other group."""
    return "takeaway" if str(group.get("reference_code") or "").upper() in TAKEAWAY_GROUPS else "buffet"


def _of_kind(groups: list[dict], kind: str) -> list[dict]:
    """the kind's groups, in our order first (the takeaway order; Buffet first), the rest as listed."""
    first = TAKEAWAY_GROUPS if kind == "takeaway" else BUFFETS_FIRST
    chosen = [g for g in groups if kind_of(g) == kind]
    rank = {code: index for index, code in enumerate(first)}
    return sorted(chosen, key=lambda g: rank.get(str(g.get("reference_code") or "").upper(), len(rank)))


def _kind_said(message: str) -> str | None:
    """the kind a message names: the button, or words like "takeaway" / "buffet" (only one of them)."""
    for kind, title in KINDS.items():
        if message.strip().lower() == title.lower():
            return kind
    said = [kind for kind, words in _KIND_WORDS.items() if words.search(message)]
    return said[0] if len(said) == 1 else None


def _find(records: list[dict], code: str | None) -> dict | None:
    return next((r for r in records if code and str(r.get("reference_code")) == code), None)


def _named(records: list[dict], message: str, normalize) -> dict | None:
    """The one record whose name the message gives (the shown name, "High Tea" for HIGH_TEA, counts too)."""
    text = f" {normalize(message)} "
    hits = [r for r in records if any(
        value and f" {normalize(value)} " in text
        for value in (label(r), display_name(label(r)), str(r.get("reference_code") or "").replace("_", " "),
                      *group_aliases(r)))]  # "Mini Buffet / Party Sets" too
    return hits[0] if len(hits) == 1 else None


def _name(record: dict) -> str:
    return display_name(label(record))


def _group_title(record: dict) -> str:
    """a group's shown name ("Mini Buffet / Party Sets" for MINI_TAKEAWAY)."""
    return group_name(record)


def _page(records: list, size: int, page: int) -> tuple[list, int, bool]:
    """The records on ``page`` (back to the first page past the end), the page used, and whether more follow."""
    page = page if 0 <= page * size < len(records) else 0
    shown = records[page * size:(page + 1) * size]
    return shown, page, (page + 1) * size < len(records)


def _group_card(deps: GraphDeps, actor, group: dict) -> dict:
    menus = list(deps.catalogue.menus(group["reference_code"], actor))
    prices = [p for p in (recs.price(m) for m in menus) if p is not None]
    facts = [f"{len(menus)} menu{'s' if len(menus) != 1 else ''}"]
    if prices:
        facts.append(f"from ${min(prices):,.2f}".replace(".00", ""))
    return {"title": _group_title(group), "value": f"{GROUP_ID}{group['reference_code']}", "facts": facts}


_BACK_CARD = {"title": BACK_TO_ORDER, "value": BACK_TO_ORDER, "facts": ["Carry on where you left off"]}


def _render(deps: GraphDeps, actor, view: dict, intro: str = "", in_order: bool = False
            ) -> tuple[str, dict | None, list[str], dict]:
    """The reply, the list (as choice cards), the buttons and the view actually shown. ``in_order``: one
    row of each list is "Back to my order" (a WhatsApp list has 10 rows)."""
    spare = 1 if in_order else 0
    groups = _groups(deps, actor)
    group = _find(groups, view.get("group"))
    if view.get("level") in {"menus", "dishes"} and group is None:  # the group is gone: back to the kinds
        view, intro = {"level": "kinds"}, EXPLORE_GONE
    if view.get("level") == "dishes":
        menus = list(deps.catalogue.menus(group["reference_code"], actor))
        menu = _find(menus, view.get("menu"))
        if menu is None:
            view, intro = {"level": "menus", "group": group["reference_code"], "page": 0}, EXPLORE_GONE
        else:
            return _dishes(deps, actor, group, menu, intro, in_order) + (view,)
    if view.get("level") == "menus":
        menus = list(deps.catalogue.menus(group["reference_code"], actor))
        shown, page, more = _page(menus, MENU_ROWS - spare, int(view.get("page") or 0))
        view = {**view, "page": page}
        cards = [{"title": _name(m), "value": f"{MENU_ID}{group['reference_code']}{_SEPARATOR}{m['reference_code']}",
                  "facts": recs.menu_details(m).split(" · ") if recs.menu_details(m) else []} for m in shown]
        if more:
            cards.append({"title": MORE_MENUS, "value": MORE_MENUS, "facts": ["See the next menus"]})
        cards.append({"title": ALL_GROUPS, "value": ALL_GROUPS,
                      "facts": [f"Back to the {KINDS[kind_of(group)]} menu groups"]})
        if in_order:
            cards.append(dict(_BACK_CARD))
        first = page * (MENU_ROWS - spare) + 1
        where = f" ({first}-{first + len(shown) - 1} of {len(menus)})" if len(menus) > MENU_ROWS - spare else ""
        title = _group_title(group)
        text = (f"{title} has {len(menus)} menu{'s' if len(menus) != 1 else ''}{where}. "
                "Tap one to see its dishes.") if menus else f"{title} has no menus right now."
        ui = {"type": "choice_cards", "level": "menu", "title": f"Menus in {title}", "cards": cards}
        return "\n\n".join(p for p in (intro, text) if p), ui, [], {**view, "kind": kind_of(group)}
    kind = view.get("kind") if view.get("kind") in KINDS else (kind_of(group) if group is not None else None)
    if view.get("level") != "groups" or kind is None:  # the kind of catering first
        buttons = [TAKEAWAY, BUFFETS, BACK_TO_ORDER if in_order else START_ORDER]
        return "\n\n".join(p for p in (intro, EXPLORE_KINDS) if p), None, buttons, {"level": "kinds"}
    listed = _of_kind(groups, kind)
    shown, page, more = _page(listed, GROUP_ROWS - spare, int(view.get("page") or 0))
    view = {"level": "groups", "kind": kind, "page": page}
    cards = [_group_card(deps, actor, g) for g in shown]
    if more:
        cards.append({"title": MORE_GROUPS, "value": MORE_GROUPS, "facts": ["See the next menu groups"]})
    other = "buffet" if kind == "takeaway" else "takeaway"
    cards.append({"title": KINDS[other], "value": KINDS[other], "facts": [EXPLORE_KIND_FACTS[other]]})
    if in_order:
        cards.append(dict(_BACK_CARD))
    first = page * (GROUP_ROWS - spare) + 1
    where = f" ({first}-{first + len(shown) - 1} of {len(listed)})" if len(listed) > GROUP_ROWS - spare else ""
    text = (f"Here are our {KINDS[kind]} menu groups{where}. Tap one to see its menus." if listed
            else f"We have no {KINDS[kind]} menus right now.")
    ui = {"type": "choice_cards", "level": "menu_group", "title": f"{KINDS[kind]} menu groups", "cards": cards}
    return "\n\n".join(p for p in (intro, text) if p), ui, [], view


def _dishes(deps: GraphDeps, actor, group: dict, menu: dict, intro: str, in_order: bool = False
            ) -> tuple[str, None, list[str]]:
    dishes = list(deps.catalogue.dishes(menu["reference_code"], group["reference_code"], actor, validated_menu=menu))
    facts = recs.menu_details(menu)
    lines = [f"{_name(menu)}{f' ({facts})' if facts else ''}"]
    sections = recs.by_category(dishes)
    if sections:
        for name, records in sections:
            lines.append(f"\n{name}:\n" + "\n".join(f"• {label(d)}" for d in records))
    elif dishes:
        lines.append("\n" + "\n".join(f"• {label(d)}" for d in dishes))
    else:
        lines.append("\nThis menu has no dishes listed right now.")
    lines.append("\nLike it? Tap Order this menu to use it in your order. Type \"menu groups\" to see every group."
                 if in_order else "\nLike it? Tap Order this menu. Type \"menu groups\" to see every group.")
    order = f"{ORDER_ID}{group['reference_code']}{_SEPARATOR}{menu['reference_code']}"
    return "\n\n".join(p for p in (intro, "\n".join(lines)) if p), None, \
        [order, OTHER_MENUS, BACK_TO_ORDER if in_order else START_ORDER]


def _start_order(draft: dict, reply: str, state: GraphState, deps: GraphDeps) -> tuple[str, dict | None, list[str]]:
    """The order starts, and its first question follows at once (the number identifies the customer;
    nothing is asked about who is ordering on any channel)."""
    from .identify_customer import (
        next_question,  # here: identify_customer imports this module
    )

    draft.pop(EXPLORE, None)
    draft.pop(IN_ORDER, None)
    draft["order_type"] = "MENU"
    draft["stage"] = resume_stage(draft)
    return "\n\n".join(p for p in (reply, next_question(deps, draft, state)) if p), None, quick_replies(draft)


def _order_menu(deps: GraphDeps, actor, draft: dict, message: str, state: GraphState | None = None
                ) -> tuple[str, dict | None, list[str]] | None:
    """"Order this menu": the order starts and keeps the menu; None when the menu is no longer offered."""
    codes = _codes(message, ORDER_ID)
    group = _find(_groups(deps, actor), codes[0] if codes else None)
    menu = _find(list(deps.catalogue.menus(group["reference_code"], actor)), codes[1]) \
        if group is not None and len(codes) > 1 else None
    if menu is None:
        return None
    if not draft.get(IN_ORDER):
        draft[EXPLORED_MENU] = {"group": group["reference_code"], "menu": menu["reference_code"]}
        return _start_order(draft, explore_order_menu(_name(menu)), state, deps)
    # in an order, the menu goes into it, replacing a group or menu chosen before (with its dishes)
    previous = draft.get("menu_record")
    if previous and identity(previous) == identity(menu) and draft.get("menu_group") == group["reference_code"]:
        return _start_order(draft, f"{_name(menu)} is already the menu in your order.", state, deps)
    if draft.get("menu_group") or draft.get("menu"):
        clear_group(draft)
    draft[EXPLORED_MENU] = {"group": group["reference_code"], "menu": menu["reference_code"]}
    return _start_order(draft, explore_switch_menu(_name(menu), _name(previous) if previous else None), state, deps)


def explore(state: GraphState, deps: GraphDeps) -> dict:
    draft = state["order"].to_legacy()
    actor = actor_from_state(state)
    message = (state["message"] or "").strip()
    entering = not draft.get(EXPLORE)
    if entering:  # from an order already started, the way back is offered throughout
        draft.pop(IN_ORDER, None)
        if _in_order(draft):
            draft[IN_ORDER] = True
    in_order = bool(draft.get(IN_ORDER))
    view = dict(draft.get(EXPLORE) or {"level": "kinds"})
    try:
        shown: tuple[str, dict | None, list[str]] | None = None
        welcome = EXPLORE_IN_ORDER_WELCOME if in_order else EXPLORE_WELCOME
        intro = welcome if entering and not message.startswith((GROUP_ID, MENU_ID, ORDER_ID)) else ""
        if in_order and (message in {BACK_TO_ORDER, START_ORDER} or _BACK_TO_ORDER.search(message)
                         or _ORDER.search(message)):
            shown = _start_order(draft, EXPLORE_BACK, state, deps)  # the order as it was
        elif message.startswith(ORDER_ID):
            shown = _order_menu(deps, actor, draft, message, state)
            if shown is None:  # no longer offered: its group's menus, or every group
                view, intro = {"level": "menus", "group": (_codes(message, ORDER_ID) or [None])[0], "page": 0}, \
                    EXPLORE_GONE
        elif message == START_ORDER or _ORDER.search(message):
            shown = _start_order(draft, EXPLORE_START, state, deps)
        elif message.startswith(GROUP_ID):
            view = {"level": "menus", "group": _codes(message, GROUP_ID)[0], "page": 0}
        elif message in {TAKEAWAY, BUFFETS}:  # a button (typed words: with the names below)
            view = {"level": "groups", "kind": _kind_said(message), "page": 0}
        elif message.startswith(MENU_ID):
            codes = _codes(message, MENU_ID)
            view = {"level": "dishes", "group": codes[0], "menu": codes[-1], "page": 0}
        elif message in {MORE_GROUPS, MORE_MENUS} or (_MORE.search(message) and not entering):
            view = {**view, "page": int(view.get("page") or 0) + 1}
        elif message == ALL_GROUPS or _GROUPS.search(message) or (_BACK.match(message) and view["level"] == "menus"):
            view = {"level": "groups", "kind": view.get("kind"), "page": 0}  # the same kind's groups
        elif _BACK.match(message) and view["level"] == "groups":
            view = {"level": "kinds"}
        elif message == OTHER_MENUS or _MENUS.match(message) or (_BACK.match(message) and view["level"] == "dishes"):
            view = {"level": "menus", "group": view.get("group"), "page": 0} if view.get("group") \
                else {"level": "kinds"}
        elif not entering:  # a typed menu or group name, or something we can't read here
            groups = _groups(deps, actor)
            group = _find(groups, view.get("group"))
            menus = list(deps.catalogue.menus(group["reference_code"], actor)) if group is not None else []
            menu = _named(menus, message, deps.catalogue.normalize)
            named_group = None if menu is not None else _named(groups, message, deps.catalogue.normalize)
            if menu is not None:
                view = {"level": "dishes", "group": group["reference_code"], "menu": menu["reference_code"]}
            elif named_group is not None:
                view = {"level": "menus", "group": named_group["reference_code"], "page": 0}
            elif _kind_said(message):  # "takeaway", "buffets" typed anywhere
                view = {"level": "groups", "kind": _kind_said(message), "page": 0}
            else:
                intro = EXPLORE_HELP
        if shown is None:
            reply, ui, chips, view = _render(deps, actor, view, intro, in_order)
            draft[EXPLORE] = view
        else:
            reply, ui, chips = shown
    except FabricConnectionError as error:
        return catalogue_failure(state, deps, error)
    return {
        "order": OrderDraft.from_legacy(draft),
        "reply_parts": [reply],
        "explore_view": {"ui": ui, "quick_replies": chips},
        "trace": [{"node": "explore", "level": (draft.get(EXPLORE) or {}).get("level", "order")}],
    }


__all__ = ["BACK_TO_ORDER", "BUFFETS", "EXPLORE", "EXPLORED_MENU", "EXPLORE_BUTTON", "IN_ORDER", "ORDER_ID",
           "TAKEAWAY", "TAKEAWAY_GROUPS", "explore", "kind_of", "leaves_for_order", "wants_explore"]
