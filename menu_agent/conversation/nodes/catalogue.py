"""Catalogue flow on the graph path: menu group → menu → dishes → review.

``resolve_catalogue_request`` loads the approved records for the turn from
``MenuService`` (the DEV reference table), classifies the message into one
``CatalogueRequest`` and the router sends it to exactly one action node.

Authority rules:
* every record that can be selected comes from the backend lists loaded in
  this turn; model catalogue references only *point at* one of those records;
* questions, negations and unresolved/ambiguous references never mutate state;
* records are identified by ``(reference_domain, reference_code, parent_code)``;
* the review is always rebuilt from the current draft after revalidation.
"""

from __future__ import annotations

import difflib
import re
from typing import Any

from menu_agent.domain.validation.menu_order_items import validate_catalogue_record
from menu_agent.integrations.fabric.connection import FabricConnectionError
from menu_agent.services.submission import order_revision

from ...domain import catalogue_matching as match
from ...domain import fulfilment, lead_time, pricing, seminar
from ...domain import recommendation as recs
from ...domain.budget import dollars, parse_budget
from ...domain.catalogue import (
    CHANGE_BILLING_ADDRESS,
    CHANGE_DELIVERY_ADDRESS,
    DISHES_FINISHED,
    LAST_CHANGE,
    MENU_PICKS,
    SUGGESTIONS,
    SUGGESTIONS_SEEN,
    WHICH_ADDRESS,
    WHICH_ADDRESS_QUESTION,
    CatalogueRequest,
    accepts_suggestions,
    asks_why,
    change_target,
    clear_group,
    clear_menu,
    customer_terms,
    dish_limits,
    field_edit_request,
    field_to_change,
    has_add_wording,
    identity,
    is_finish,
    is_frustrated,
    is_negative,
    is_only_asking,
    is_removal,
    is_vague_addition,
    label,
    mentions_catalogue,
    norm,
    rebind_dishes,
    refers_to_current,
    replacement_split,
    strip_lead_in,
    suggest_dishes,
    update_field_parts,
    wants_more_suggestions,
    wants_preview,
    wants_suggestions,
    wants_switch,
)
from ...domain.field_specs import FIELD_BY_NAME, REVIEW_STAGE, label_for
from ...domain.policies import _REQUEST as _REQUEST_FORM
from ...domain.policies import is_confirmation, is_question
from ...domain.state import OrderDraft
from ...integrations.booking_handoff.lead_time_client import lead_time_lookup
from ...integrations.llm import menu_recommender
from ...presentation import replies
from ...presentation.copy import (
    DIETARY_DISCLAIMER,
    DIETARY_WORDS,
    SALES_HELP,
    off_topic_line,
)
from ...prompts import rules as prompt_rules
from ..state import GraphDeps, GraphState, actor_from_state
from .addons import addon_prompt, offer_or_review
from .catalogue_selection import catalogue_failure
from .catalogue_selection import catalogue_selection as legacy_catalogue_step
from .readiness_gate import gate

_STRIP_FOR_MATCH = re.compile(
    r"\b(?:remove|delete|drop|take|off|out|unselect|deselect|exclude|get\s+rid\s+of|"
    r"don'?t|do\s+not|no\s+longer|not|want|need|like|without|please|can|could|may|i|we|"
    r"you|the|my|that|this|it)\b",
    re.IGNORECASE,
)
_SHOW_SELECTED = {"show selected dishes", "show my dishes", "current dishes", "view dishes",
                  "what dishes did i select", "what have i selected", "show my selection"}
NO_DISHES_YET = "Please choose at least one dish before we continue."
REVIEW_UNCHANGED = "Your order hasn't changed. Reply Confirm when you're ready, or tell me what to change."


# --------------------------------------------------------------------------
# Loading and matching
# --------------------------------------------------------------------------


def _named(records: list[dict], name: Any) -> list[dict]:
    """Records called ``name``, by label first: in the catalogue the code ``$4.50_SET_A`` is labelled
    ``$6.00_SET_A``, while the menu labelled ``$4.50_SET_A`` has another code, so a code can't outrank a label."""
    wanted = norm(name)
    if not wanted:
        return []
    return ([r for r in records if norm(r.get("reference_label")) == wanted]
            or [r for r in records if norm(r.get("reference_code")) == wanted]
            # a group's shown name ("Mini Buffet / Party Sets" for MINI_TAKEAWAY) or another name for it
            or [r for r in records if r.get("reference_domain") in (None, "MENU_GROUP")
                and wanted in {norm(alias) for alias in replies.group_aliases(r)}])


def _find(records: list[dict], code: Any, parent: Any = None) -> dict | None:
    for record in records:
        if norm(record.get("reference_code")) == norm(code) and (
            parent is None or norm(record.get("parent_code")) == norm(parent)
        ):
            return record
    return None


def _matches(message: str, records: list[dict], original: str | None = None) -> tuple[list[dict], list[str], list[str]]:
    """Exact approved label/code matching (legacy authority helper), ordering phrases removed.

    A code made only of letters (e.g. "TEA") is matched only when it is the whole
    message; inside a sentence it would shadow a longer label ("remove tea" must not
    select "Tea and Coffee" through its code; latest-run #33). Codes with digits,
    "_" or "+" (the DEV catalogue style) are always matched.
    """
    whole = norm(original if original is not None else message)
    proxies, back = [], {}
    for index, record in enumerate(records):
        code = str(record.get("reference_code") or "")
        if code and not re.search(r"[\d_+]", code) and norm(code) != whole:
            proxy = {**record, "reference_code": f"zzcode{index}qx"}  # unique, never typed by a customer
        else:
            proxy = record
        back[id(proxy)] = record
        proxies.append(proxy)
    hits, ambiguous, unresolved = match.dish_matches(strip_lead_in(message), proxies)
    return [back[id(hit)] for hit in hits], ambiguous, unresolved


def _without(message: str, records: list[dict], keep: list[dict] | None = None) -> str:
    """Remove approved menu/group labels so their words are not read as dish names.

    A label inside one of the ``keep`` names (the menu's dishes) stays: run, the COCKTAIL group cut
    "Ice Jelly with Fruit Cocktail" to "Ice Jelly with Fruit", so a 12-dish request matched nothing.
    """
    def pattern(text: str) -> str:
        return rf"(?<![A-Za-z0-9]){re.escape(text)}(?![A-Za-z0-9])"

    kept: list[str] = []

    def hold(found: re.Match) -> str:
        kept.append(found.group(0))
        return f" zzkeep{len(kept) - 1}qx "

    for record in sorted(keep or [], key=lambda r: -len(label(r))):
        if label(record):
            message = re.sub(pattern(label(record)), hold, message, flags=re.IGNORECASE)
    for record in sorted(records, key=lambda r: -len(label(r))):
        if label(record):
            message = re.sub(pattern(label(record)), " ", message, flags=re.IGNORECASE)
    for index, text in enumerate(kept):
        message = message.replace(f" zzkeep{index}qx ", text)
    return message


def _distinctive_matches(message: str, records: list[dict], generic: list[dict]) -> list[dict]:
    """Records whose distinctive label words all appear in the message ("high tea" -> "High Tea Buffet").

    Words shared with the parent/group labels ("buffet") are not distinctive. Used only
    when exact matching found nothing; a single match is required.
    """
    words = set(norm(strip_lead_in(message)).split())
    common = {w for g in generic for w in norm(label(g)).split()}
    hits = []
    for record in records:
        distinctive = {w for w in norm(label(record)).split() if w not in common and len(w) > 2}
        if distinctive and distinctive <= words:
            hits.append(record)
    return hits if len(hits) == 1 else []


_STOP_WORDS = {"and", "the", "of", "with", "a", "an", "in", "on", "for"}


def _model_refs(state: GraphState, kind: str, records: list[dict]) -> tuple[list[dict], set[str]]:
    """Model references resolved to exactly one approved record each (else ignored)."""
    hits: list[dict] = []
    actions: set[str] = set()
    said = set(norm(state["message"]).split())
    for reference in state["interpretation"].get("references") or []:
        if reference.get("kind") != kind:
            continue
        found = _named(records, reference.get("label"))
        combined = len(found) == 1 and re.search(r"\band\b|&|,", label(found[0]), re.IGNORECASE)
        label_words = {w for w in norm(label(found[0])).split() if w not in _STOP_WORDS} if combined else set()
        if label_words & said and not label_words <= said:
            continue  # one part of a combined item ("remove tea" vs "Tea and Coffee"): Python asks instead
        if len(found) == 1:
            hits.append(found[0])
            actions.add(reference.get("action") or "select")
    return hits, actions


def _unique(records: list[dict]) -> list[dict]:
    seen: set = set()
    out = []
    for record in records:
        if identity(record) not in seen:
            seen.add(identity(record))
            out.append(record)
    return out


def _load(state: GraphState, deps: GraphDeps) -> dict[str, Any]:
    actor = actor_from_state(state)
    draft = state["order"].to_legacy()
    catalogue = deps.catalogue
    groups = catalogue.menu_groups(actor)
    group = _find(groups, draft.get("menu_group")) if draft.get("menu_group") else None
    menus = catalogue.menus(group["reference_code"], actor) if group else []
    menu = _find(menus, draft.get("menu"), group["reference_code"]) if group and draft.get("menu") else None
    dishes = (catalogue.dishes(menu["reference_code"], group["reference_code"], actor, validated_menu=menu)
              if menu else [])
    return {"groups": groups, "group": group, "menus": menus, "menu": menu, "dishes": dishes}


# --------------------------------------------------------------------------
# Customer-facing prompts (conversation-quality pass; see presentation/replies.py)
# --------------------------------------------------------------------------


def _recommended(records: list[dict], draft: dict, message: str = "", limit: int = 3) -> list[dict]:
    """Fallback for catalogues without erp attributes: options whose label shares a word with the
    occasion or what the customer said (no invented reasons)."""
    group = (draft.get("menu_group_record") or {}).get("reference_label") or ""
    terms = customer_terms(draft, message) - set(norm(group).split())  # "buffet" picked the group, not a menu
    scored = [(len(set(norm(label(r)).split()) & terms), index, r) for index, r in enumerate(records)
              if r.get("reference_domain") != "MENU_GROUP" or recs.recommendable(r, draft)]  # CORPORATE only when it suits
    return [r for score, _, r in sorted(scored, key=lambda x: (-x[0], x[1])) if score > 0][:limit]


def _structured(records: list[dict]) -> bool:
    """True for the erp catalogue (records carry extra_attributes such as minPax)."""
    return any(recs.attributes(r) for r in records)


def _why(draft: dict, message: str = "") -> str:
    summary = recs.profile(draft, message).summary()
    if not summary:
        return ""
    return f" {summary}" if summary.startswith("for ") else f" ({summary})"


def _group_menus(deps: GraphDeps, actor, groups: list[dict]) -> dict[str, list[dict]]:
    """Approved menus of every group (for group recommendations and to hide groups with no menus)."""
    return {g["reference_code"]: deps.catalogue.menus(g["reference_code"], actor) for g in groups}


def _group_details(pick: recs.GroupPick) -> str:
    count = f"{pick.menus} menu{'s' if pick.menus != 1 else ''}"
    return f"{count}, from {dollars(pick.from_price)}" if pick.from_price else count


def group_prompt(draft: dict, groups: list[dict], message: str = "", show_all: bool = False,
                 menus: dict[str, list[dict]] | None = None) -> str:
    """Menu groups: only the 3 most related (no "also available", no "show more"). The model
    picks them with the group rules; without a model answer, the first 3 groups that suit the order.
    ``show_all`` is kept for callers and no longer lists more."""
    ask = "Which one would you like? You can also ask what a group includes."
    groups, menus = fulfilment.offered_groups(groups, menus, draft)  # no buffets for self-collection
    ask = " ".join(part for part in (ask, fulfilment.listing_note(groups, draft)) if part)
    if menus is None or not _structured([m for listed in menus.values() for m in listed]):
        shown = _recommended(groups, draft, message) or groups
        return replies.choice_step("Let's choose the style of menu.", shown[:recs.MAX_GROUPS], [],
                                   _why(draft, message), ask, limit=recs.MAX_GROUPS, name=replies.group_name)
    shown = [g for g in groups if menus.get(g["reference_code"]) and recs.recommendable(g, draft)]
    picks = menu_recommender.recommend_groups(draft, shown, menus)
    details = {identity(p.group): _group_details(p) for p in picks}
    chosen = [p.group for p in picks] or shown[:recs.MAX_GROUPS]
    who = recs.profile(draft, message)
    return replies.choice_step("Let's choose the style of menu.", chosen, chosen if picks else [],
                               _why(draft, message), ask, limit=recs.MAX_GROUPS, more="",
                               details=lambda record: details.get(identity(record), ""),
                               lead=replies.suggested_line("menu groups", who.occasion, who.guests),
                               name=replies.group_name)


def shown_menus(draft: dict, menus: list[dict], message: str = "", reuse: bool = False) -> tuple[list[dict], Any]:
    """The menus shown for a group: every related menu the model picked (no fixed number);
    without a model answer, the first ``NO_MODEL_MENUS`` that suit the guest count. Returns (menus, the model's
    recommendation).

    ``reuse`` lists the picks already shown for the group again, without a model call
    (``menu_recommender.shown``)."""
    picked = menu_recommender.shown(draft, menus) if reuse else None
    if picked is None:
        picked = menu_recommender.recommend(draft, menus)
        menu_recommender.remember(draft, picked)
    if picked is not None and picked.picks:
        return [record for record, _ in picked.picks], picked
    who = recs.profile(draft, message)
    return recs.order_menus(menus, who)[:prompt_rules.NO_MODEL_MENUS], picked


def menu_prompt(draft: dict, menus: list[dict], message: str = "", show_all: bool = False,
                reuse: bool = False) -> str:
    """The menus of the chosen group: only the most related (see ``shown_menus``); no "show more"."""
    record = draft.get("menu_group_record") or {}
    group = replies.group_name(record) if record.get("reference_label") else "this group"
    ask = "Which menu would you like? Ask me what any menu includes."
    title = f"Here are the menus in {group}."
    menus = fulfilment.offered(menus, draft)  # no buffet menus for self-collection
    chosen, picked = shown_menus(draft, menus, message, reuse=reuse)
    ask = " ".join(part for part in (ask, fulfilment.listing_note(chosen, draft)) if part)
    reasons = {identity(record): why for record, why in picked.picks} if picked is not None else {}
    if picked is not None and picked.festive_unavailable:
        title += " There are no festive menus in this group right now, so these are the closest options."
    if picked is not None and (picked.festive_unavailable or picked.only_closest):
        ask = f"{ask} {SALES_HELP}"  # only the closest options exist, so Sales is offered

    def details(menu: dict) -> str:
        return " · ".join(part for part in (recs.menu_details(menu), reasons.get(identity(menu), "")) if part)

    recommended = chosen if reasons else []
    who = recs.profile(draft, message)
    return replies.choice_step(title, chosen, recommended, _why(draft, message) if reasons else "", ask,
                               limit=len(chosen), details=details, more="" if reasons else None,
                               lead=replies.suggested_line("menus", who.occasion, who.guests))


def _dish_name(dish: dict) -> str:
    name = recs.CATEGORY_NAMES.get(recs.category(dish) or "")
    tags = [t for t in (name, replies.premium_tag(dish)) if t]  # premium dishes are labelled
    return f"{label(dish)} ({', '.join(tags)})" if tags else label(dish)


def dish_prompt(draft: dict, dishes: list[dict], intro: str | None = None, full: bool = True) -> str:
    selected = list(draft.get("dishes") or [])
    limit = recs.item_count(draft.get("menu_record") or {})  # "Choose up to 6 dishes", "2 of 6"
    if not full:
        return replies.dish_followup(selected, recs.numbered_dishes(dishes), limit)
    shown = draft.get(SUGGESTIONS) or []
    by_id = {identity(d): d for d in dishes}
    suggested = [by_id[tuple(i)] for i in shown if tuple(i) in by_id]  # in course order
    menu = (draft.get("menu_record") or {}).get("reference_label") or "your menu"
    text = replies.dish_step(menu, dishes, selected, suggested, draft.get("occasion"), intro,
                             sections=recs.by_category(dishes), describe=_dish_name, limit=limit)
    diet = recs.profile(draft).diet
    if suggested and diet and recs.by_category(dishes):
        wanted = ", ".join(sorted(d.replace("_", " ") for d in diet))
        text += f"\nThe suggestions leave out dishes that clearly don't fit ({wanted}). {DIETARY_DISCLAIMER}"
    return text


EXPLORED_MENU = "explored_menu"  # {"group", "menu"} from "Order this menu" (conversation/nodes/explore.py)


EXPLORED_BUDGET = "explored_budget_asked"  # "keep it, or menus within your budget?" is open
KEEP_MENU, BUDGET_MENUS = "Keep this menu", "Menus in my budget"
_KEEP = re.compile(r"\b(?:keep|yes|yeah|sure|ok(?:ay)?|fine|that one|i(?:'ll| will) take it)\b", re.IGNORECASE)
_WITHIN = re.compile(r"\b(?:budget|cheaper|change|other|another|no|nope)\b", re.IGNORECASE)


def _explored(deps: GraphDeps, draft: dict, actor) -> tuple[dict | None, list[dict], dict | None]:
    """The explored menu's group, the group's menus and the menu (None when no longer offered)."""
    chosen = draft.get(EXPLORED_MENU) or {}
    group = next((g for g in deps.catalogue.menu_groups(actor) if str(g.get("reference_code")) == chosen.get("group")),
                 None)
    if group is None:
        return None, [], None
    menus = list(deps.catalogue.menus(group["reference_code"], actor))
    return group, menus, next((m for m in menus if str(m.get("reference_code")) == chosen.get("menu")), None)


def take_explored_menu(deps: GraphDeps, draft: dict, actor, *, keep_price: bool = False) -> str | None:
    """the order reaches the menu-group step with a menu the customer chose while
    exploring. The recommendation is skipped: the menu is selected and its dishes shown, if it is still offered and
    suits the guest count (only the hard limits are checked). None: no explored menu, or its group is gone (the usual
    menu-group step follows).

    a menu too small for the guests stays chosen, and is taken as soon as the guests suit it;
    meanwhile the group's menus that do suit are shown. a menu above the budget is
    taken without asking (``keep_price`` is kept for a conversation saved with question open)."""
    if not draft.get(EXPLORED_MENU):
        return None
    group, menus, menu = _explored(deps, draft, actor)
    if group is None:
        draft.pop(EXPLORED_MENU, None)
        return None
    name, guests = replies.group_name(group), draft.get("packs_count")
    draft.update(menu_group=group["reference_code"], menu_group_record=group, stage="menu")
    if menu is None:
        draft.pop(EXPLORED_MENU, None)
        return f"Sorry, the menu you chose isn't on offer any more. Here are the other menus in {name}.\n\n" \
               f"{menu_prompt(draft, menus)}"
    not_offered = fulfilment.menu_problem(menu, draft)  # an explored buffet menu, self-collection
    if not_offered:
        draft.pop(EXPLORED_MENU, None)
        if not fulfilment.offered(menus, draft):  # none of the group's menus: the menu groups instead
            clear_group(draft)
            draft["stage"] = "menu_group"
            return f"{not_offered}\n\n{stage_prompt(deps, draft, actor)}"
        return f"{not_offered}\n\n{menu_prompt(draft, menus)}"
    if not recs.fits(menu, guests):
        why = f"{label(menu)} needs at least {recs.min_pax(menu)} guests, and your order is for {guests}."
        others = [m for m in menus if identity(m) != identity(menu) and recs.fits(m, guests)]
        if others:
            return (f"{why} Change the number of guests to keep it, or pick another {name} menu that suits "
                    f"{guests} guests.\n\n{menu_prompt(draft, others)}")
        smallest = min((recs.min_pax(m) for m in menus if recs.min_pax(m)), default=None)
        return (f"{why} Every {name} menu needs at least {smallest} guests. Change the number of guests to keep "
                f"{label(menu)}, or say \"other menu groups\" to see the rest.")
    # a menu above the budget is kept as chosen; nothing is asked (``keep_price``
    # stays for conversations saved with the question open)
    draft.pop(EXPLORED_MENU, None)
    draft.pop(EXPLORED_BUDGET, None)
    dishes = deps.catalogue.dishes(menu["reference_code"], group["reference_code"], actor, validated_menu=menu)
    draft.update(menu=menu["reference_code"], menu_record=menu, dishes=[], addons=[],
                 catalogue_reconfirmation_required=False, stage="dish")
    draft[DISHES_FINISHED] = False
    draft[SUGGESTIONS], draft[SUGGESTIONS_SEEN] = [], []
    if not dishes:
        return f"{label(menu)} has no dishes to choose from right now. Say \"done\" to continue without dishes."
    _pick_suggestions(draft, dishes, "")
    facts = recs.menu_details(menu)
    return dish_prompt(draft, dishes, intro=f"Here's the menu you chose: {label(menu)}"
                                            f"{f' ({facts})' if facts else ''}. Pick your dishes:")


def answer_explored_budget(deps: GraphDeps, draft: dict, actor, message: str) -> str | None:
    """the answer to "keep it, or see menus within your budget?". Keep: the menu is taken. Within budget:
    the group's menus that suit the budget and the guests, or the menu groups (the usual recommendation, which uses
    the budget) when the group has none. None: not an answer; the explored menu is asked about again later."""
    text = " ".join(str(message or "").split())
    keep = text.lower() == KEEP_MENU.lower() or (bool(_KEEP.search(text)) and not _WITHIN.search(text))
    within = text.lower() == BUDGET_MENUS.lower() or (not keep and bool(_WITHIN.search(text)))
    if not keep and not within:
        return None
    draft.pop(EXPLORED_BUDGET, None)
    if keep:
        return take_explored_menu(deps, draft, actor, keep_price=True)
    group, menus, _menu = _explored(deps, draft, actor)
    draft.pop(EXPLORED_MENU, None)
    budget = parse_budget(str(draft.get("budget_per_pax") or ""))
    guests = draft.get("packs_count")
    suited = [m for m in menus if recs.fits(m, guests)
              and (amount := pricing.budget_price(m, guests)) is not None  # a set per guest
              and (budget is None or float(amount) <= budget.high)]
    if group is not None and suited:
        draft.update(menu_group=group["reference_code"], menu_group_record=group, stage="menu")
        return f"Here are the {replies.group_name(group)} menus within your budget.\n\n{menu_prompt(draft, suited)}"
    clear_group(draft)
    draft["stage"] = "menu_group"
    where = f"There are no {replies.group_name(group)} menus within your budget, so here are other options." \
        if group is not None else ""
    return "\n\n".join(part for part in (where, stage_prompt(deps, draft, actor)) if part)


def stage_prompt(deps: GraphDeps, draft: dict, actor, message: str = "") -> str:
    """The question for the current catalogue step (replaces the legacy prompt_for_stage text)."""
    stage = draft.get("stage")
    catalogue = deps.catalogue
    explored = draft.get(EXPLORED_MENU) or {}
    if explored and not draft.get("menu") and (stage == "menu_group" or (
            stage == "menu" and draft.get("menu_group") == explored.get("group"))):  # chosen while exploring
        taken = take_explored_menu(deps, draft, actor)
        if taken is not None:
            return taken
    if stage == "menu_group":
        groups = catalogue.menu_groups(actor)
        return group_prompt(draft, groups, message, menus=_group_menus(deps, actor, groups))
    if stage == "menu" and draft.get("menu_group"):
        return menu_prompt(draft, catalogue.menus(draft["menu_group"], actor), message)
    if stage == "addon":
        prompt = addon_prompt(deps, draft, actor)
        if prompt is not None:
            return prompt
    if stage in {"dish", "addon"} and draft.get("menu"):
        return dish_prompt(draft, catalogue.dishes(draft["menu"], draft.get("menu_group"), actor,
                                                   validated_menu=draft.get("menu_record")))
    return catalogue.prompt_for_stage(draft, actor)


# --------------------------------------------------------------------------
# Classification
# --------------------------------------------------------------------------


def _is_question(state: GraphState, message: str, other_records: bool = False) -> bool:
    if is_only_asking(message) or asks_why(message):
        return True
    if is_removal(message) or (has_add_wording(message) and not is_question(message)):
        return False
    if other_records and wants_switch(message):  # "can we switch to <another menu> instead?"
        return False
    if change_target(message) and _REQUEST_FORM.search(message):  # "Can I change the dishes?"
        return False  # an explicit edit request outranks a model ask_question label (live finding)
    model_ask = any(r.get("action") == "ask" for r in state["interpretation"].get("references") or [])
    return is_question(message) or state["interpretation"]["intent"] == "question" or model_ask


def _group_choice(state: GraphState, deps: GraphDeps, stage: str, chosen: dict, reason: str = "") -> CatalogueRequest:
    """A chosen group, plus its menu when the message also names exactly one of its menus."""
    menus_of_group = deps.catalogue.menus(chosen["reference_code"], actor_from_state(state))
    named = _unique(_matches(state["message"], menus_of_group)[0] + _model_refs(state, "menu", menus_of_group)[0])
    if len(named) == 1:
        return CatalogueRequest(action="select_menu", stage=stage, group=chosen, menu=named[0], reason=reason)
    return CatalogueRequest(action="select_group", stage=stage, group=chosen, reason=reason)


def _explicit(message: str, record: dict) -> bool:
    """Replacing a current selection needs change wording or the exact name alone."""
    return wants_switch(message) or norm(message) == norm(label(record))


# dishes chosen by their numbers in the dish list ("1, 4, 7", "remove 3", "swap 2 for 11")
_NUMS = r"(\d{1,3}(?:\s*(?:,|&|\band\b)?\s*\d{1,3})*)"
_DISH_WORD = r"(?:dish(?:es)?|numbers?|no\.?|#)?\s*"
_ADD_NUMBERS = re.compile(rf"^\s*(?:please\s+)?(?:add|include|i(?:'d| would) like|i want)?\s*{_DISH_WORD}{_NUMS}\s*[.!]?\s*$",
                          re.IGNORECASE)
_REMOVE_NUMBERS = re.compile(rf"^\s*(?:please\s+)?(?:remove|delete|drop|take\s+out)\s*{_DISH_WORD}{_NUMS}\s*[.!]?\s*$",
                             re.IGNORECASE)
_SWAP_NUMBERS = re.compile(rf"^\s*(?:please\s+)?(?:swap|replace|change)\s*{_DISH_WORD}(\d{{1,3}})\s*(?:for|with|to|by)\s*"
                           rf"{_DISH_WORD}(\d{{1,3}})\s*[.!]?\s*$", re.IGNORECASE)


def _numbered_request(message: str, stage: str, view: dict[str, Any]) -> CatalogueRequest | None:
    """A dish-step answer made of dish numbers, as a request; None for any other message (read as usual)."""
    if stage != "dish" or not view.get("dishes"):
        return None
    swap, remove, add = (_SWAP_NUMBERS.match(message), _REMOVE_NUMBERS.match(message), _ADD_NUMBERS.match(message))
    found = swap or remove or add
    if found is None:
        return None
    ordered = recs.numbered_dishes(view["dishes"])
    numbers = [int(n) for n in re.findall(r"\d+", " ".join(found.groups()))]
    wrong = [n for n in numbers if not 1 <= n <= len(ordered)]
    if wrong:
        return CatalogueRequest(action="clarify", stage=stage, reason="dish_number",
                                unresolved=[str(n) for n in wrong], dishes=ordered)
    picked = _unique([ordered[n - 1] for n in numbers])
    if swap:
        return CatalogueRequest(action="replace_dishes", stage=stage, removed=[picked[0]], dishes=picked[1:2])
    return CatalogueRequest(action="remove_dishes" if remove else "add_dishes", stage=stage, dishes=picked)


def _classify(state: GraphState, deps: GraphDeps, view: dict[str, Any]) -> CatalogueRequest:
    """LLM-first: the model's typed action decides what the customer wants;
    Python checks it against approved records. The rule-based classifier below is only
    the fallback when no model proposal is available (outage, model off, or action "none")."""
    draft = state["order"].to_legacy()
    stage = state["order_before"].stage
    group, menu = view["group"], view["menu"]
    if stage in {"menu", "dish", REVIEW_STAGE} and draft.get("menu_group") and group is None:
        return CatalogueRequest(action="stale", stage=stage, reason="group_unavailable")
    if stage in {"dish", REVIEW_STAGE} and draft.get("menu") and menu is None:
        return CatalogueRequest(action="stale", stage=stage, reason="menu_unavailable", group=group)
    if state.get("proposal") is None and stage in {"menu_group", "menu"}:  # a clicked name, with no model turn
        named = _approved_by_name([state["message"].strip().rstrip(".!")], stage, view)
        if len(named) == 1 and stage == "menu_group":
            return _group_choice(state, deps, stage, named[0])
        if len(named) == 1:
            return CatalogueRequest(action="select_menu", stage=stage, group=group, menu=named[0])
    numbered = _numbered_request(state["message"], stage, view)  # numbers are read by Python, exactly
    if numbered is not None:
        return numbered
    return _from_model(state, deps, view) or _classify_fallback(state, deps, view)


def _refs(state: GraphState, kind: str, records: list[dict], actions: set[str]) -> tuple[list[dict], list[str]]:
    """Model references of ``kind`` with one of ``actions``: (approved records, unresolved labels)."""
    resolved, unresolved = [], []
    for reference in state["interpretation"].get("references") or []:
        if reference.get("kind") != kind or reference.get("action") not in actions:
            continue
        found, _ = _model_refs({**state, "interpretation": {**state["interpretation"], "references": [reference]}},
                               kind, records)
        if found:
            resolved += found
        else:
            unresolved.append(str(reference.get("label")))
    return _unique(resolved), unresolved


def _approved_by_name(items: list[str], stage: str, view: dict[str, Any]) -> list[dict]:
    """The approved records of this step named exactly by ``items``."""
    records = {"menu_group": view["groups"], "menu": view["menus"], "dish": view["dishes"]}.get(stage, [])
    return _unique([record for item in items for record in _named(records, item)])


def _from_model(state: GraphState, deps: GraphDeps, view: dict[str, Any]) -> CatalogueRequest | None:
    """Map the model's action onto a catalogue request; None means "use the fallback"."""
    if state.get("proposal") is None:
        return None
    interp = state["interpretation"]
    action = interp.get("action") or "none"
    if action in {"none", "answer", "affirm", "deny"} and not (
            action == "affirm" and view["menu"] and state["order"].to_legacy().get(SUGGESTIONS)):
        return None
    draft = state["order"].to_legacy()
    stage = state["order_before"].stage
    groups, group, menus, menu, dishes = (view[k] for k in ("groups", "group", "menus", "menu", "dishes"))

    def request(name: str, **kwargs: Any) -> CatalogueRequest:
        return CatalogueRequest(action=name, stage=stage, source="model", **kwargs)

    unavailable = list(interp.get("unavailable_items") or [])
    if unavailable and action == "select":  # the model can be wrong: the approved list decides
        named = _approved_by_name(unavailable, stage, view)
        if len(named) == len(unavailable) and (stage == "dish" or len(named) == 1):
            if stage == "menu_group":
                return _group_choice(state, deps, stage, named[0])
            if stage == "menu":
                return request("select_menu", group=group, menu=named[0])
            if stage == "dish":
                return request("add_dishes", dishes=named)
    if unavailable and action in {"select", "replace", "remove", "add_all", "accept_suggestions"}:
        return request("clarify", reason="unavailable", unresolved=unavailable)  # nothing changes
    if action == "out_of_scope":  # not the frustration reply
        return request("clarify", reason="off_topic")
    if action == "status":
        return request("clarify", reason="status")
    if action in {"select", "remove", "replace"} and not interp.get("references"):
        return None  # the model named nothing usable: Python's own exact/distinctive matching decides
    if action == "confirm_order":
        return request("clarify", reason="review_first") if stage != REVIEW_STAGE else request("review")
    if action == "ask_question":
        return _question_request(state, view, request)
    if action == "edit_field" and interp.get("edit_field") in FIELD_BY_NAME:
        name = field_to_change(state["message"], draft, interp["edit_field"])  # billing or delivery
        if name == WHICH_ADDRESS:
            return request("clarify", reason=WHICH_ADDRESS)
        if not FIELD_BY_NAME[name].applies(draft):
            return request("clarify", reason="field_not_applicable", field_name=name)
        return request("edit_field", field_name=name)
    if action == "change_group":
        wanted, _ = _refs(state, "menu_group", [g for g in groups if not group or identity(g) != identity(group)],
                          {"select", "replace_with"})
        return _group_choice(state, deps, stage, wanted[0], "switch") if len(wanted) == 1 else request("change_group")
    if action == "change_menu":
        wanted, _ = _refs(state, "menu", [m for m in menus if not menu or identity(m) != identity(menu)],
                          {"select", "replace_with"})
        if len(wanted) == 1:
            return request("select_menu", group=group, menu=wanted[0], reason="switch")
        return request("change_menu") if stage in {"dish", REVIEW_STAGE} else request("clarify", reason="choose_one_menu")
    if action == "edit_dishes":
        return request("edit_dishes") if stage == REVIEW_STAGE else request("show_selected")
    if action in {"preview", "finish"}:
        if stage == REVIEW_STAGE:
            return request("review")
        if stage == "dish":
            return request("preview" if action == "preview" else "finish_dishes")
        return None
    if action == "add_all" and stage == "dish":
        return request("all_dishes")
    shown = draft.get(SUGGESTIONS) or []
    if stage in {"menu_group", "menu"} and action == "more_suggestions":  # "show more" / "other options"
        return request("suggest_dishes", reason="menus")
    if stage == "dish" and action in {"more_suggestions", "accept_suggestions", "reject_suggestion", "affirm"}:
        if action == "more_suggestions":
            return request("suggest_dishes", reason="more")
        if action in {"accept_suggestions", "affirm"}:
            return (request("accept_suggestions", dishes=[d for d in dishes if list(identity(d)) in shown])
                    if shown else request("suggest_dishes"))
        named, _ = _refs(state, "dish", [d for d in dishes if list(identity(d)) in shown], {"remove", "select"})
        return request("suggest_dishes", reason="reject_one", dishes=named) if named else \
            request("suggest_dishes", reason="rejected")
    if action == "decline":
        if stage == "dish" and shown:
            return request("suggest_dishes", reason="rejected")
        return request("clarify", reason="declined")
    if action == "replace" and stage in {"dish", REVIEW_STAGE}:
        old, _ = _refs(state, "dish", draft.get("dishes") or [], {"remove"})
        new, missing = _refs(state, "dish", dishes, {"replace_with", "select"})
        if len(old) == 1 and len(new) == 1:
            return request("replace_dishes", dishes=new, removed=old)
        return request("clarify", reason="unavailable" if missing else "replace_unclear", unresolved=missing)
    if action == "remove":
        if stage in {"dish", REVIEW_STAGE}:
            if menu and _refs(state, "menu", [menu], {"remove"})[0]:
                return request("change_menu")
            hits, missing = _refs(state, "dish", dishes, {"remove"})
            return request("remove_dishes", dishes=hits) if hits else \
                request("clarify", reason="remove_unknown", unresolved=missing or [state["message"]])
        return request("clarify", reason="declined")
    if action == "select":
        if stage == "menu_group":
            hits, _ = _refs(state, "menu_group", groups, {"select"})
            if len(hits) == 1:
                return _group_choice(state, deps, stage, hits[0])
            # a menu named directly at the group step: find its group among the approved ones
            return None
        if stage == "menu":
            hits, missing = _refs(state, "menu", menus, {"select"})
            if len(hits) == 1:
                return request("select_menu", group=group, menu=hits[0])
            other, _ = _refs(state, "menu_group", [g for g in groups if not group or identity(g) != identity(group)],
                             {"select"})
            if len(other) == 1:
                return _group_choice(state, deps, stage, other[0], "switch")
            return request("clarify", reason="unavailable" if missing else "choose_one_menu", unresolved=missing)
        hits, missing = _refs(state, "dish", dishes, {"select"})
        if hits and not missing:
            return request("add_dishes", dishes=hits)
        if missing:
            return request("clarify", reason="unavailable", unresolved=missing)
    return None


def _question_request(state: GraphState, view: dict[str, Any], request) -> CatalogueRequest:
    message = state["message"]
    groups, menus, menu, dishes = view["groups"], view["menus"], view["menu"], view["dishes"]
    model_groups, _ = _model_refs(state, "menu_group", groups)
    model_menus, _ = _model_refs(state, "menu", menus)
    model_dishes, _ = _model_refs(state, "dish", dishes)
    asked_groups = _unique(_matches(_without(message, menus), groups)[0] + model_groups)
    asked_menus = _unique(_matches(message, menus)[0] + model_menus)
    asked_dishes = _unique((_matches(_without(message, groups + menus, dishes), dishes)[0] if dishes else []) + model_dishes)
    if state["order_before"].stage == REVIEW_STAGE and not (asked_groups or asked_menus or asked_dishes
                                                            or mentions_catalogue(message)):
        return request("review")
    current_menu = menu if menu and asked_menus and identity(asked_menus[0]) == identity(menu) else None
    return request("question", group=(asked_groups or [None])[0], groups=asked_groups,
                   menu=None if current_menu else (asked_menus or [None])[0], dishes=asked_dishes)


# Fallback only: filler words around an item the customer named ("pls add biscuit in the menu" -> "biscuit").
_FILLER = {"pls", "please", "plz", "add", "in", "the", "menu", "a", "an", "some", "to", "my", "order", "can", "you",
           "i", "want", "would", "like", "change", "replace", "swap", "with", "for", "me", "also", "it", "this",
           "of", "and", "need", "get", "put", "include", "instead", "could", "we", "us"}


def _item_text(text: str) -> str:
    words = [w for w in norm(text).split() if w not in _FILLER]
    return " ".join(words)


# Fallback only: the exact "show more" hint printed under a long group/menu list.
_SHOW_MORE = {"show more", "more", "show all", "see all", "show me more", "more options"}


def _classify_fallback(state: GraphState, deps: GraphDeps, view: dict[str, Any]) -> CatalogueRequest:
    """Rule-based classifier: used only when no model proposal is available."""
    message = state["message"]
    draft = state["order"].to_legacy()
    stage = state["order_before"].stage
    groups, group, menus, menu, dishes = (view[k] for k in ("groups", "group", "menus", "menu", "dishes"))

    def request(action: str, **kwargs: Any) -> CatalogueRequest:
        return CatalogueRequest(action=action, stage=stage, **kwargs)

    # A saved selection that the backend no longer approves is recovered first.
    if stage in {"menu", "dish", REVIEW_STAGE} and draft.get("menu_group") and group is None:
        return request("stale", reason="group_unavailable")
    if stage in {"dish", REVIEW_STAGE} and draft.get("menu") and menu is None:
        return request("stale", reason="menu_unavailable", group=group)

    if stage in {"menu_group", "menu"} and norm(message) in _SHOW_MORE:  # the chip/hint text, verbatim
        return request("suggest_dishes", reason="menus")
    intent = state["interpretation"]["intent"]
    explicit_change = stage != "menu_group" and (change_target(message) or field_edit_request(message))
    if not explicit_change and (is_frustrated(message) or (
            intent in {"smalltalk", "out_of_scope", "unclear"} and not is_removal(message)
            and not _matches(message, groups + menus + dishes)[0])):
        # latest-run #28 (status reply); #31: explicit change requests come first
        off_topic = intent == "out_of_scope" and not is_frustrated(message)
        return request("clarify", reason="off_topic" if off_topic else "status")

    other_groups = [g for g in groups if group is None or identity(g) != identity(group)]
    group_hits, group_ambiguous, _ = _matches(message, other_groups if stage != "menu_group" else groups)
    menu_pool = [m for m in menus if menu is None or identity(m) != identity(menu)]
    menu_hits, menu_ambiguous, _ = _matches(message, menu_pool)
    model_menus, model_menu_actions = _model_refs(state, "menu", menus)
    model_groups, _ = _model_refs(state, "menu_group", groups)

    if stage in {"menu_group", "menu", "dish"} and is_confirmation(message):
        return request("clarify", reason="review_first")
    if stage == "menu" and wants_suggestions(message) and not menu_hits:
        return request("suggest_dishes", reason="menus")
    if stage == "dish":
        shown = draft.get(SUGGESTIONS) or []
        if shown and is_negative(message) and wants_suggestions(message):
            named = [d for d in _matches(_STRIP_FOR_MATCH.sub(" ", message), dishes, original=message)[0]
                     if list(identity(d)) in shown and identity(d) not in {identity(x) for x in draft.get("dishes") or []}]
            if named:  # "I don't like the pastries suggestion": drop just that suggestion
                return request("suggest_dishes", reason="reject_one", dishes=named)
            return request("suggest_dishes", reason="rejected")
        if shown and accepts_suggestions(message) and not _matches(message, dishes)[0]:
            return request("accept_suggestions", dishes=[d for d in dishes if list(identity(d)) in shown])
        if wants_more_suggestions(message):
            return request("suggest_dishes", reason="more")
        if wants_suggestions(message) and not _matches(message, dishes)[0]:
            return request("suggest_dishes")
        if wants_preview(message):
            return request("preview")

    if _is_question(state, message, bool(menu_hits or (group_hits and stage != "menu_group"))):
        asked_groups = _unique(_matches(_without(message, menus), groups)[0] + model_groups)
        asked_menus = _unique(_matches(message, menus)[0] + model_menus)
        asked_dishes = _matches(_without(message, groups + menus, dishes), dishes)[0] if dishes else []
        if stage == REVIEW_STAGE and not (asked_groups or asked_menus or asked_dishes
                                          or mentions_catalogue(message)):
            return request("review")  # not about the catalogue: the review conversation answers
        current_menu = menu if menu and asked_menus and identity(asked_menus[0]) == identity(menu) else None
        return request("question", group=(asked_groups or [None])[0],
                       menu=None if current_menu else (asked_menus or [None])[0],
                       dishes=asked_dishes)

    target = change_target(message) if stage != "menu_group" else None
    edit_field = field_to_change(message, draft)  # "the address" is the billing or the delivery one
    # also at the group step, so a new guest count can be given before anything is recommended
    if edit_field and target is None and not (stage == "menu_group" and group_hits):
        if edit_field == WHICH_ADDRESS:
            return request("clarify", reason=WHICH_ADDRESS)
        if not FIELD_BY_NAME[edit_field].applies(draft):
            return request("clarify", reason="field_not_applicable", field_name=edit_field)
        return request("edit_field", field_name=edit_field)
    if stage != "menu_group":
        if target == "dish" and stage == REVIEW_STAGE:
            return request("edit_dishes")
        if target == "menu_group" or (is_negative(message) and refers_to_current(message, "menu_group")):
            if len(group_hits) == 1 and not is_negative(message):
                return _group_choice(state, deps, stage, group_hits[0], "switch")
            return request("change_group")
        if stage in {"dish", REVIEW_STAGE}:
            wanted_menus = _unique(menu_hits + [m for m in model_menus if "select" in model_menu_actions])
            negative_menu = is_negative(message) and (refers_to_current(message, "menu") or (
                "remove" in model_menu_actions and model_menus and identity(model_menus[0]) == identity(menu)))
            if negative_menu or (target == "menu" and not wanted_menus):
                return request("change_menu")
            if len(wanted_menus) == 1 and not is_negative(message) and (
                    _explicit(message, wanted_menus[0]) or "select" in model_menu_actions):
                return request("select_menu", group=group, menu=wanted_menus[0], reason="switch")
            if (len(group_hits) == 1 and not menu_hits and not is_negative(message)
                    and _explicit(message, group_hits[0])):
                return _group_choice(state, deps, stage, group_hits[0], "switch")

    if stage == "menu_group":
        hits = _unique(group_hits + model_groups)
        if is_negative(message):
            return request("clarify", reason="declined", dishes=hits)
        if group_ambiguous or len(hits) > 1:
            return request("clarify", reason="choose_one_group")
        if len(hits) == 1:
            return _group_choice(state, deps, stage, hits[0])
        return request("clarify", reason="group_not_found")

    if stage == "menu":
        hits = _unique(menu_hits + [m for m in model_menus if "remove" not in model_menu_actions])
        if not hits and not is_negative(message):
            hits = _distinctive_matches(message, menus, groups)  # latest-run #25: "select high tea"
        if wants_suggestions(message) and not hits:
            return request("suggest_dishes", reason="menus")
        if is_negative(message):
            return request("clarify", reason="declined", dishes=hits)
        if menu_ambiguous or len(hits) > 1:
            return request("clarify", reason="choose_one_menu")
        if len(hits) == 1:
            return request("select_menu", group=group, menu=hits[0])
        if len(group_hits) == 1:
            choice = _group_choice(state, deps, stage, group_hits[0], "switch")
            if choice.action == "select_menu" or _explicit(message, group_hits[0]):
                return choice
        return request("clarify", reason="menu_not_found")

    # dish stage and review
    if stage == "dish" or (stage == REVIEW_STAGE and dishes):
        normalized = match.normalized_message(message)
        if stage == "dish" and normalized in _SHOW_SELECTED:
            return request("show_selected")
        if stage == "dish" and match.is_addon_request(message):
            return request("recommend", reason="addon")
        if stage == "dish" and match.is_all_dishes(message):
            if draft.get("dishes") and match.normalized_message(message) == "all":
                return request("clarify", reason="all_ambiguous")  # latest-run #35: "all" after selecting
            return request("all_dishes")
        if stage == "dish" and (match.is_finish_dishes(message) or is_finish(message)
                                or match.is_skip(message, allow_no=True)):
            return request("finish_dishes")
        split = replacement_split(_without(message, groups + menus, dishes + (draft.get("dishes") or [])))
        if split:
            selected = draft.get("dishes") or []
            out_hits = _matches(split[0], selected)[0] or _matches(split[0], dishes)[0]
            if not out_hits and _item_text(split[0]):  # "sandwich" for the selected "Sandwiches" (lookup only)
                close = _did_you_mean([_item_text(split[0])], selected)
                out_hits = [d for d in selected if label(d) in close[:1]]
            in_hits = _matches(split[1], dishes)[0]
            if len(out_hits) == 1 and len(in_hits) == 1:
                return request("replace_dishes", dishes=in_hits, removed=out_hits)
            if len(out_hits) == 1 and not in_hits and _item_text(split[1]):
                # #32 (fallback): the new dish is not on the menu, so nothing changes
                return request("clarify", reason="unavailable", unresolved=[_item_text(split[1])])
            if out_hits or in_hits:
                return request("clarify", reason="replace_unclear")
        removal = is_removal(message) or is_negative(message)
        match_text = _without(message, groups + menus, dishes)
        match_text = _STRIP_FOR_MATCH.sub(" ", match_text) if removal else match_text
        hits, ambiguous, unresolved = _matches(match_text, dishes, original=message)
        model_dishes, model_actions = _model_refs(state, "dish", dishes)
        if not hits and model_dishes:
            hits, unresolved = model_dishes, []
            removal = removal or model_actions == {"remove"}
        if ambiguous:
            return request("clarify", reason="ambiguous_dish", unresolved=ambiguous)
        if removal:
            if hits:
                return request("remove_dishes", dishes=_unique(hits))
            return request("clarify", reason="remove_unknown", unresolved=[match_text])
        if hits and unresolved:
            return request("clarify", reason="unresolved_dish", unresolved=unresolved, dishes=hits)
        if hits:
            return request("add_dishes", dishes=_unique(hits))
        if is_vague_addition(message):
            return request("clarify", reason="vague_addition")
        if has_add_wording(message) and _item_text(match_text):  # #33 (fallback): "add biscuit"
            return request("clarify", reason="unavailable", unresolved=[_item_text(match_text)])
        if stage == REVIEW_STAGE:
            return request("review")
        return request("clarify", reason="dish_not_found", unresolved=unresolved)
    return request("review")


def resolve_catalogue_request(state: GraphState, deps: GraphDeps) -> dict:
    try:
        view = _load(state, deps)
        request = _classify(state, deps, view)
    except FabricConnectionError as error:
        failure = catalogue_failure(state, deps, error)
        return {**failure, "catalogue_request": {"action": "failed"}}
    return {
        "catalogue_request": {"request": request, "view": view},
        "trace": [{"node": "resolve_catalogue_request", **request.summary()}],
    }


_ACTION_NODES = {
    "question": "answer_catalogue_question",
    "select_group": "select_menu_group",
    "select_menu": "select_menu",
    "add_dishes": "update_dishes",
    "remove_dishes": "update_dishes",
    "all_dishes": "update_dishes",
    "finish_dishes": "update_dishes",
    "show_selected": "update_dishes",
    "accept_suggestions": "update_dishes",
    "replace_dishes": "update_dishes",
    "suggest_dishes": "recommend_catalogue",
    "preview": "preview_order",
    "change_group": "change_catalogue_selection",
    "change_menu": "change_catalogue_selection",
    "edit_dishes": "change_catalogue_selection",
    "stale": "change_catalogue_selection",
    "edit_field": "edit_previous_information",
    "recommend": "catalogue_legacy_step",
    "clarify": "clarify_catalogue",
    "review": "review_order",
}
CATALOGUE_NODES = tuple(sorted(set(_ACTION_NODES.values()) - {"review_order"}))


def catalogue_router(state: GraphState) -> str:
    packed = state.get("catalogue_request") or {}
    if "request" not in packed:
        return "persist_turn"  # catalogue failure already composed the reply
    return _ACTION_NODES[packed["request"].action]


# --------------------------------------------------------------------------
# Action nodes
# --------------------------------------------------------------------------


def _req(state: GraphState) -> tuple[CatalogueRequest, dict[str, Any]]:
    packed = state["catalogue_request"]
    return packed["request"], packed["view"]


def _update(state: GraphState, draft: dict, node: str, parts: list[str], **extra: Any) -> dict:
    return {
        "order": OrderDraft.from_legacy(draft),
        "reply_parts": parts,
        "trace": [{"node": node, "stage": draft.get("stage"), **extra}],
    }


def _validated(records: list[dict], domain: str) -> str | None:
    for record in records:
        result = validate_catalogue_record(record, domain)
        if not result.valid:
            return result.message
    return None


def select_menu_group(state: GraphState, deps: GraphDeps) -> dict:
    request, _ = _req(state)
    draft = state["order"].to_legacy()
    group = request.group
    problem = _validated([group], "MENU_GROUP")
    if problem:
        return _update(state, draft, "select_menu_group", [problem], applied=False)
    parts: list[str] = []
    previous = draft.get("menu_group_record")
    if previous and identity(previous) != identity(group):
        removed = clear_group(draft)
        parts.append(f"I've changed the menu group to {label(group)}."
                     + (f" The previous menu and dishes ({', '.join(removed)}) were cleared." if removed
                        else " The previous menu selection was cleared."))
    try:
        menus = deps.catalogue.menus(group["reference_code"], actor_from_state(state))
    except FabricConnectionError as error:
        return catalogue_failure(state, deps, error)
    draft.pop(EXPLORED_MENU, None)  # the customer picked a group themselves
    draft.pop(EXPLORED_BUDGET, None)
    draft.pop(MENU_PICKS, None)  # the new group's own picks are shown next
    draft.update(menu_group=group["reference_code"], menu_group_record=group,
                 catalogue_reconfirmation_required=False, menu_recommendations=[],
                 recommendation_status="group_selected", stage="menu")
    parts.append(f"Good choice: {replies.group_name(group)}.")
    parts.append(menu_prompt(draft, menus, state["message"]))
    picked = menu_recommender.recommend(draft, menus)  # cached: the prompt asked already
    return _update(state, draft, "select_menu_group", parts, group=label(group),
                   recommended_from=picked.source if picked else "not recommended",
                   menu_prompt=picked.prompt if picked else None,
                   menu_checks=list(picked.problems) if picked else [])


def select_menu(state: GraphState, deps: GraphDeps) -> dict:
    request, view = _req(state)
    draft = state["order"].to_legacy()
    group, menu = request.group or view["group"], request.menu
    problem = _validated([group], "MENU_GROUP") or _validated([menu], "MENU")
    if problem:
        return _update(state, draft, "select_menu", [problem], applied=False)
    not_offered = fulfilment.menu_problem(menu, draft)  # no buffet menu for self-collection
    if not_offered:
        return _update(state, draft, "select_menu", [not_offered], applied=False)
    try:
        dishes = deps.catalogue.dishes(menu["reference_code"], group["reference_code"],
                                       actor_from_state(state), validated_menu=menu)
    except FabricConnectionError as error:
        return catalogue_failure(state, deps, error)
    # a menu chosen above the budget is taken as it is; "keep it, or see
    # menus within your budget?" is no longer asked. The guest minimum is question, after the menu is chosen.
    parts: list[str] = []
    previous_group = draft.get("menu_group_record")
    if previous_group and identity(previous_group) != identity(group):
        removed = clear_group(draft)
        parts.append(f"I've changed the menu group to {label(group)}."
                     + (f" Dishes from the previous menu were removed: {', '.join(removed)}." if removed else ""))
    kept, dropped = rebind_dishes(draft.get("dishes") or [], dishes) if draft.get("menu") else ([], [])
    draft.pop(EXPLORED_MENU, None)  # the customer picked a menu themselves
    draft.pop(EXPLORED_BUDGET, None)
    draft.update(menu_group=group["reference_code"], menu_group_record=group,
                 menu=menu["reference_code"], menu_record=menu, dishes=kept, addons=[],
                 catalogue_reconfirmation_required=False, stage="dish")
    draft[DISHES_FINISHED] = False
    if request.reason == "switch":
        parts.append(f"I've changed your menu to {label(menu)}.")
        if kept:
            parts.append(f"Still available on this menu and kept: {', '.join(label(d) for d in kept)}.")
        if dropped:
            parts.append(f"Not on this menu, so removed: {', '.join(dropped)}.")
    draft[SUGGESTIONS], draft[SUGGESTIONS_SEEN] = [], []
    if not dishes:
        parts.append(f"{label(menu)} has no dishes to choose from right now. Say \"done\" to continue without dishes.")
    else:
        _pick_suggestions(draft, dishes, state["message"])
        facts = recs.menu_details(menu)
        intro = None if request.reason == "switch" else (
            f"{label(menu)} it is{f' ({facts})' if facts else ''}! Here's what you can choose from:")
        parts.append(dish_prompt(draft, dishes, intro=intro))
    return _update(state, draft, "select_menu", parts, menu=label(menu), kept=len(kept), dropped=len(dropped))


def _pick_suggestions(draft: dict, available: list[dict], message: str) -> list[dict]:
    """Rank and remember approved dishes; nothing is selected. On the erp catalogue this is a
    balanced set sized by the menu's item count (``domain.recommendation``)."""
    terms = customer_terms(draft, message)
    picks = recs.balanced_set(available, draft.get("menu_record"), recs.profile(draft, message),
                              draft.get("dishes") or [], draft.get(SUGGESTIONS_SEEN) or [], terms)
    if picks is None:
        picks = suggest_dishes(available, draft.get("dishes") or [], draft.get(SUGGESTIONS_SEEN) or [], terms)
    draft[SUGGESTIONS] = [list(identity(d)) for d in picks]
    draft[SUGGESTIONS_SEEN] = list(draft.get(SUGGESTIONS_SEEN) or []) + draft[SUGGESTIONS]
    return picks


def _suggestion_text(draft: dict, available: list[dict], message: str, again: bool = False) -> str:
    return replies.suggestions(_pick_suggestions(draft, available, message), draft.get("occasion"), again,
                               describe=_dish_name, has_dishes=bool(available))


def recommend_catalogue(state: GraphState, deps: GraphDeps) -> dict:
    """Suggest approved menus (menu step) or dishes (dish step); nothing is selected."""
    _, view = _req(state)
    draft = state["order"].to_legacy()
    if state["order_before"].stage == "menu_group":
        try:
            menus = _group_menus(deps, actor_from_state(state), view["groups"])
        except FabricConnectionError as error:
            return catalogue_failure(state, deps, error)
        return _update(state, draft, "recommend_catalogue",
                       [group_prompt(draft, view["groups"], state["message"], menus=menus)],
                       suggested=0)
    if state["order_before"].stage == "menu":
        model = menu_recommender.recommend(draft, view["menus"])  # the reply below lists its picks
        picks = [record for record, _ in model.picks] if model is not None else []
        text = menu_prompt(draft, view["menus"], state["message"])  # the same picks, no more
        return _update(state, draft, "recommend_catalogue", [text], suggested=len(picks))
    request, _ = _req(state)
    shown = draft.get(SUGGESTIONS) or []
    current = [d for d in view["dishes"] if list(identity(d)) in shown]
    if request.reason == "reject_one":
        dropped = {tuple(identity(d)) for d in request.dishes}
        draft[SUGGESTIONS] = [i for i in shown if tuple(i) not in dropped]
        draft[SUGGESTIONS_SEEN] = list(draft.get(SUGGESTIONS_SEEN) or []) + [list(i) for i in dropped]
        remaining = [label(d) for d in view["dishes"] if list(identity(d)) in draft[SUGGESTIONS]]
        text = (f"Okay, I've taken {', '.join(label(d) for d in request.dishes)} off the suggestions."
                + (f"\nStill suggested: {', '.join(remaining)}." if remaining else "")
                + "\nSay \"other suggestions\" for more ideas, or name the dishes you want.")
        return _update(state, draft, "recommend_catalogue", [text], suggested=len(remaining))
    if request.reason == "rejected":
        draft[SUGGESTIONS] = []
        text = ("Okay, I won't add those suggestions. " + dish_prompt(draft, view["dishes"], full=False))
        return _update(state, draft, "recommend_catalogue", [text], suggested=0, rejected=len(current))
    if request.reason != "more" and current:  # asked again: repeat what is on offer
        text = "\n".join(["My current suggestions (not added yet):", replies.bullets([label(d) for d in current], True),
                          "Say \"add the suggestions\", pick any dish, or ask for \"other suggestions\"."])
    else:
        text = _suggestion_text(draft, view["dishes"], state["message"], again=request.reason == "more")
    return _update(state, draft, "recommend_catalogue", [text], suggested=len(draft.get(SUGGESTIONS) or []))


def preview_text(draft: dict) -> str:
    return replies.preview(draft)


def preview_order(state: GraphState, deps: GraphDeps) -> dict:
    draft = state["order_before"].to_legacy()
    return {"order": state["order_before"].model_copy(deep=True), "reply_parts": [preview_text(draft)],
            "trace": [{"node": "preview_order", "dishes": len(draft.get("dishes") or [])}]}


def update_dishes(state: GraphState, deps: GraphDeps) -> dict:
    request, view = _req(state)
    draft = state["order"].to_legacy()
    available = view["dishes"]
    at_review = state["order_before"].stage == REVIEW_STAGE
    selected = list(draft.get("dishes") or [])
    selected_ids = {identity(d) for d in selected}
    parts: list[str] = []
    action = request.action

    if action == "show_selected":
        return _update(state, draft, "update_dishes", [dish_prompt(draft, available, full=False)],
                       action=action)
    minimum, maximum = dish_limits()
    # a menu with an item count ("10 items") takes at most that many dishes; 12 were accepted
    limits = [limit for limit in (maximum, recs.item_count(draft.get("menu_record") or {})) if limit]
    maximum = min(limits) if limits else None
    if action == "finish_dishes":
        if not selected and available:  # "Done" with no dishes went on to add-ons
            return _update(state, draft, "update_dishes", [NO_DISHES_YET, dish_prompt(draft, available, full=False)],
                           action=action, applied=False)
        if minimum and len(selected) < minimum:
            text = (f"Please choose at least {minimum} dishes before finishing "
                    f"(currently {len(selected)}).")
            return _update(state, draft, "update_dishes", [text, dish_prompt(draft, available, full=False)],
                           action=action, applied=False)
        draft[DISHES_FINISHED] = True
        try:  # the add-on question comes once, before the review
            parts = [] if at_review else offer_or_review(deps, draft, actor_from_state(state))
        except FabricConnectionError as error:
            return catalogue_failure(state, deps, error)
        if at_review:
            draft["stage"] = REVIEW_STAGE
        return _update(state, draft, "update_dishes", parts, action=action)
    if action == "replace_dishes":
        old, new = request.removed[0], request.dishes[0]
        problem = _validated([new], "PACKAGE_DISH")
        if problem or identity(old) not in selected_ids or identity(new) in selected_ids:
            text = problem or (f"{label(old)} is not currently selected." if identity(old) not in selected_ids
                               else f"{label(new)} is already selected.")
            parts = [text] + ([REVIEW_UNCHANGED] if at_review else [dish_prompt(draft, available, full=False)])
            return _update(state, draft, "update_dishes", parts, action=action, applied=False)
        swapped = [new if identity(d) == identity(old) else d for d in selected]
        too_many = seminar.limit_problem(swapped)  # a swap into another part can overfill it
        if too_many:
            parts = [too_many] + ([REVIEW_UNCHANGED] if at_review else [dish_prompt(draft, available, full=False)])
            return _update(state, draft, "update_dishes", parts, action=action, applied=False)
        draft["dishes"] = swapped
        draft[LAST_CHANGE] = {"action": "replaced", "labels": [label(old), label(new)]}
        parts.append(f"Replaced {label(old)} with {label(new)}.")
        if at_review:
            draft["stage"] = REVIEW_STAGE
        else:
            parts.append(dish_prompt(draft, available, full=False))
        return _update(state, draft, "update_dishes", parts, action=action)
    if action == "all_dishes":
        if maximum and len(available) > maximum:
            return _update(state, draft, "update_dishes",
                           [f"This order allows at most {maximum} dishes, so I can't add all {len(available)}.",
                            dish_prompt(draft, available, full=False)], action=action, applied=False)
        problem = _validated(available, "PACKAGE_DISH") or seminar.limit_problem(available)
        if problem:
            return _update(state, draft, "update_dishes", [problem], action=action, applied=False)
        draft.update(dishes=list(available), stage=REVIEW_STAGE)
        draft[DISHES_FINISHED] = True
        try:
            follow = [] if at_review else offer_or_review(deps, draft, actor_from_state(state))
        except FabricConnectionError as error:
            return catalogue_failure(state, deps, error)
        return _update(state, draft, "update_dishes", [f"Added all {len(available)} dishes.", *follow],
                       action=action)
    if action == "remove_dishes":
        wanted = {identity(d) for d in request.dishes}
        remaining = [d for d in selected if identity(d) not in wanted]
        removed = [label(d) for d in selected if identity(d) in wanted]
        not_selected = [label(d) for d in request.dishes if identity(d) not in selected_ids]
        if not removed:
            text = (f"{', '.join(not_selected)} {'is' if len(not_selected) == 1 else 'are'} not currently selected, "
                    "so nothing was removed.")
            parts = [text] + ([] if at_review else [dish_prompt(draft, available, full=False)])
            if at_review:
                parts.append(REVIEW_UNCHANGED)
            return _update(state, draft, "update_dishes", parts, action=action, applied=False)
        draft["dishes"] = remaining
        draft[LAST_CHANGE] = {"action": "removed", "labels": removed}
        parts.append(f"Removed {', '.join(removed)}.")
    else:  # add_dishes / accept_suggestions
        if action == "accept_suggestions":
            draft[SUGGESTIONS] = []
            if not request.dishes:
                return _update(state, draft, "update_dishes",
                               ["Those suggestions are no longer available on your menu.",
                                dish_prompt(draft, available, full=False)], action=action, applied=False)
        problem = _validated(request.dishes, "PACKAGE_DISH")
        if problem:
            return _update(state, draft, "update_dishes", [problem], action=action, applied=False)
        added = [d for d in request.dishes if identity(d) not in selected_ids]
        duplicates = [label(d) for d in request.dishes if identity(d) in selected_ids]
        if not added:
            parts = [f"{', '.join(duplicates)} {'is' if len(duplicates) == 1 else 'are'} already selected."]
            parts += [REVIEW_UNCHANGED] if at_review else [dish_prompt(draft, available, full=False)]
            return _update(state, draft, "update_dishes", parts, action=action, applied=False)
        if maximum and len(selected) + len(added) > maximum:
            # say how many were asked and how many still fit, not only "remove one"
            left = max(0, maximum - len(selected))
            text = (f"This menu allows {maximum} dish{'es' if maximum != 1 else ''}, and you asked for {len(added)}"
                    + (f" with {len(selected)} already selected" if selected else "") + ", so nothing was added. "
                    + (f"Please choose up to {left}." if left else "Remove one before adding another."))
            parts = [text] + ([REVIEW_UNCHANGED] if at_review else [dish_prompt(draft, available, full=False)])
            return _update(state, draft, "update_dishes", parts, action=action, applied=False)
        too_many = seminar.limit_problem(selected + added)  # each part of a seminar package has its own limit
        if too_many:
            parts = [too_many] + ([REVIEW_UNCHANGED] if at_review else [dish_prompt(draft, available, full=False)])
            return _update(state, draft, "update_dishes", parts, action=action, applied=False)
        draft["dishes"] = selected + added
        draft[LAST_CHANGE] = {"action": "added", "labels": [label(d) for d in added]}
        parts.append(f"Added {', '.join(label(d) for d in added)}."
                     + (f" Already selected: {', '.join(duplicates)}." if duplicates else ""))
    if at_review:
        draft["stage"] = REVIEW_STAGE  # revalidate_catalogue rebuilds the review
    elif action in {"add_dishes", "accept_suggestions"} and _menu_full(draft):
        # the menu's dishes are all chosen, so the add-on question comes now (no "done")
        draft[DISHES_FINISHED] = True
        parts[-1] = replies.menu_complete(draft["dishes"], recs.numbered_dishes(available))  # by category
        try:
            parts += offer_or_review(deps, draft, actor_from_state(state))
        except FabricConnectionError as error:
            return catalogue_failure(state, deps, error)
        return _update(state, draft, "update_dishes", parts, action=action, menu_full=True)
    else:
        parts.append(dish_prompt(draft, available, full=False))
    return _update(state, draft, "update_dishes", parts, action=action)


def _menu_full(draft: dict) -> bool:
    """All the menu's dishes are chosen (its item count, e.g. 11 of 11); "pick freely" menus never are."""
    count = recs.item_count(draft.get("menu_record") or {})
    return bool(count) and len(draft.get("dishes") or []) >= count


def change_catalogue_selection(state: GraphState, deps: GraphDeps) -> dict:
    request, view = _req(state)
    draft = state["order"].to_legacy()
    actor = actor_from_state(state)
    parts: list[str] = []
    try:
        if request.action == "edit_dishes":
            draft["stage"] = "dish"
            draft[DISHES_FINISHED] = False
            parts.append(dish_prompt(draft, view["dishes"], full=False))
        elif request.action == "change_menu" or request.reason == "menu_unavailable":
            previous = draft.get("menu_record")
            removed = clear_menu(draft)
            draft["stage"] = "menu"
            if request.reason == "menu_unavailable":
                parts.append("The selected menu is no longer available under the selected menu group.")
            elif previous:
                parts.append(f"Okay, I've removed {label(previous)} from your order"
                             + (f", together with its dishes ({', '.join(removed)})." if removed else "."))
            menus = view["menus"] or deps.catalogue.menus(draft["menu_group"], actor)
            parts.append(menu_prompt(draft, menus))
        else:  # change_group or group_unavailable
            previous = draft.get("menu_group_record")
            clear_group(draft)
            draft["stage"] = "menu_group"
            if request.reason == "group_unavailable":
                parts.append("The selected menu group is no longer available.")
            elif previous:
                parts.append(f"Okay, I've cleared the {label(previous)} menu group and anything chosen under it.")
            parts.append(group_prompt(draft, view["groups"], menus=_group_menus(deps, actor, view["groups"])))
    except FabricConnectionError as error:
        return catalogue_failure(state, deps, error)
    return _update(state, draft, "change_catalogue_selection", parts, action=request.action,
                   reason=request.reason)


def edit_previous_information(state: GraphState, deps: GraphDeps) -> dict:
    """Re-ask an earlier intake field; the answer is validated like any intake answer."""
    request, _ = _req(state)
    draft = state["order"].to_legacy()
    name = request.field_name
    draft["stage"] = name
    parts = update_field_parts(name, draft)
    return _update(state, draft, "edit_previous_information", parts, field=name)


_CLARIFY = {
    "group_not_found": "I couldn't find that menu group.",
    "choose_one_group": "Please choose just one menu group.",
    "menu_not_found": "That menu is not available under the selected menu group.",
    "choose_one_menu": "Please choose just one menu.",
    "remove_unknown": "Which selected dish would you like to remove?",
    "vague_addition": "Which dish would you like to add? Only dishes on your selected menu can be added.",
    "review_first": "Before confirming, please finish your selection so I can show you the final review.",
    "replace_unclear": "Please tell me which selected dish to replace and which dish from your menu to use instead.",
    "all_ambiguous": ("Do you want me to add every dish on this menu, or are you finished choosing? "
                      "Say \"add all dishes\" or \"finish dishes\"."),
}


def _did_you_mean(unresolved: list[str], dishes: list[dict]) -> list[str]:
    """Close approved labels for unmatched words (typos such as "cofeeee"); nothing is selected."""
    labels = {label(d): label(d) for d in dishes}
    words = {w: label(d) for d in dishes for w in norm(label(d)).split() if len(w) > 2}
    found: list[str] = []
    for text in unresolved:
        for token in [text, *norm(text).split()]:
            close = difflib.get_close_matches(norm(token), [norm(x) for x in labels], n=1, cutoff=0.75) or \
                difflib.get_close_matches(norm(token), list(words), n=1, cutoff=0.7)
            if close:
                hit = next((lab for lab in labels if norm(lab) == close[0]), None) or words.get(close[0])
                if hit and hit not in found:
                    found.append(hit)
    return found


def _unavailable_text(items: list[str], view: dict[str, Any], deps: GraphDeps, actor) -> str:
    """'Biscuit isn't on High Tea Buffet' + where it is (approved data) + closest dishes. Nothing changes."""
    where = label(view["menu"]) if view["menu"] else (label(view["group"]) if view["group"] else "our menus")
    named = ", ".join(i.strip().capitalize() for i in items if i.strip()) or "That item"
    text = f"{named} isn't on {where}, so I haven't changed anything."
    elsewhere = _other_menus_with(" ".join(items), view, deps, actor) if view["menu"] else ""
    if elsewhere:
        text += f" {elsewhere}"
    guesses = _did_you_mean(items, view["dishes"]) if view["dishes"] else []
    if guesses:
        text += f" The closest on your menu: {', '.join(guesses)}."
    return text + " Would you like something else from the list?"


def _status_text(draft: dict, view: dict[str, Any]) -> str:
    menu = (draft.get("menu_record") or {}).get("reference_label")
    dishes = [label(d) for d in draft.get("dishes") or []]
    where = (f"your menu is {menu} with {', '.join(dishes) if dishes else 'no dishes selected yet'}" if menu
             else "we're choosing a menu")
    return f"Sorry if I got that wrong. So far {where}."


def clarify_catalogue(state: GraphState, deps: GraphDeps) -> dict:
    request, view = _req(state)
    draft = state["order"].to_legacy()
    stage = state["order_before"].stage
    reason = request.reason
    if reason == WHICH_ADDRESS:  # both addresses were given; the step's prompt follows the answer
        return {"order": state["order_before"].model_copy(deep=True), "reply_parts": [WHICH_ADDRESS_QUESTION],
                "buttons": [CHANGE_BILLING_ADDRESS, CHANGE_DELIVERY_ADDRESS],
                "trace": [{"node": "clarify_catalogue", "reason": reason}]}
    if reason == "declined":
        declined = ", ".join(label(d) for d in request.dishes)
        parts = [f"Okay, I won't select {declined}." if declined else "Okay, nothing was selected."]
    elif reason == "ambiguous_dish":
        parts = [(f"More than one dish matches {', '.join(request.unresolved)}. "
                  "Please use the full dish name.")]
    elif reason == "unresolved_dish":
        parts = [(f"I could not match: {', '.join(request.unresolved)}. No dishes were added, so please "
                  "choose only dishes from your selected menu.")]
    elif reason == "dish_not_found":
        parts = ["That dish is not available on your selected menu."]
    elif reason == "dish_number":
        parts = [(f"There's no dish {', '.join(request.unresolved)} on this menu: the dishes are numbered 1 to "
                  f"{len(request.dishes)}. Nothing was changed.")]
    elif reason == "status":
        parts = [_status_text(draft, view)]
    elif reason == "off_topic":
        parts = [off_topic_line(draft)]
    elif reason == "unavailable":
        parts = [_unavailable_text(request.unresolved, view, deps, actor_from_state(state))]
    elif reason == "field_not_applicable":
        name = request.field_name
        parts = [(f"Your order is set to self-collection, so the {label_for(name, draft).lower()} isn't "
                  "needed. Say \"change to delivery\" if you'd like it delivered.")]
    else:
        parts = [_CLARIFY[reason]]
    if reason in {"unresolved_dish", "dish_not_found", "remove_unknown"}:
        guesses = _did_you_mean(request.unresolved, view["dishes"])
        if guesses:
            unchanged = "Nothing has been changed yet." if reason == "remove_unknown" else "Nothing has been added yet."
            parts.append(f"Did you mean {' or '.join(guesses)}? {unchanged}")
    if stage == "menu_group":
        try:
            menus = _group_menus(deps, actor_from_state(state), view["groups"])
        except FabricConnectionError as error:
            return catalogue_failure(state, deps, error)
        parts.append(group_prompt(draft, view["groups"], menus=menus))
    elif stage == "menu":
        menu_text = menu_prompt(draft, view["menus"])
        if reason == "declined" and SALES_HELP not in menu_text:
            menu_text += f"\n{SALES_HELP}"  # the shown menus were turned down
        parts.append(menu_text)
    elif stage == "dish":
        parts.append(dish_prompt(draft, view["dishes"], full=False))
    elif reason == "unavailable":
        parts.append("Reply Confirm when you're ready, or tell me what to change.")  # "haven't changed" was said
    else:
        parts.append(REVIEW_UNCHANGED)
    return {
        "order": state["order_before"].model_copy(deep=True),  # clarification never mutates
        "reply_parts": parts,
        "trace": [{"node": "clarify_catalogue", "reason": reason}],
    }


ASK_WHICH = "Which one would you like? I can also tell you what's in any of them."
GROUP_DETAIL_LIMIT = 4  # up to this many menu groups, a general question lists each group's menus


def _listing(prefix: str, records: list[dict]) -> str:
    labels = [label(r) for r in records]
    return f"{prefix}:\n{replies.bullets(labels)}" if labels else f"{prefix}: nothing is available right now."


def answer_catalogue_question(state: GraphState, deps: GraphDeps) -> dict:
    """Answer from approved records only; never selects, never mutates."""
    request, view = _req(state)
    message = state["message"]
    stage = state["order_before"].stage
    draft = state["order_before"].to_legacy()
    actor = actor_from_state(state)
    catalogue = deps.catalogue
    parts: list[str] = []
    listed = False
    try:
        elsewhere = _other_menus_with(message, view, deps, actor) if not request.dishes and not request.menu else []
        if elsewhere:
            parts.append(elsewhere)
        elif request.dishes:
            menu_name = label(view["menu"]) if view["menu"] else "your selected menu"
            parts.append(f"{', '.join(label(d) for d in request.dishes)} "
                         f"{'is' if len(request.dishes) == 1 else 'are'} on {menu_name}.")
        elif request.menu:
            group = request.group or view["group"]
            dishes = catalogue.dishes(request.menu["reference_code"], group["reference_code"], actor,
                                      validated_menu=request.menu)
            parts.append(_listing(f"{label(request.menu)} includes", dishes))
        elif request.groups or request.group:
            # every group the question is about, in one answer ("what is in them")
            for group in request.groups or [request.group]:
                menus = catalogue.menus(group["reference_code"], actor)
                parts.append(_listing(f"{label(group)} includes these menus", menus))
            if stage == "menu_group":
                parts.append(ASK_WHICH)
                listed = True
        elif stage in {"dish", REVIEW_STAGE} and view["menu"]:
            parts.append(_listing(f"{label(view['menu'])} includes", view["dishes"]))
        elif stage == "menu":  # the listing is the answer and the question in one (no second list)
            count = len(view["menus"])
            parts.append(_listing(f"{label(view['group'])} has {count} menu{'s' if count != 1 else ''} at the moment"
                                  if view["group"] else "The menus in this group are", view["menus"]))
            parts.append(ASK_WHICH)
            listed = True
        elif len(view["groups"]) <= GROUP_DETAIL_LIMIT:  # few groups: say what each one includes
            for group in view["groups"]:
                parts.append(_listing(f"{label(group)} includes these menus",
                                      catalogue.menus(group["reference_code"], actor)))
            parts.append(ASK_WHICH)
            listed = True
        else:
            parts.append(_listing("Our menu groups are", view["groups"]))
            parts.append(ASK_WHICH)
            listed = True
        last = draft.get(LAST_CHANGE) or {}
        asked_action = ("removed" if re.search(r"\b(?:remov|delet|drop|took\s+(?:off|out))\w*", message, re.IGNORECASE)
                        else "added" if re.search(r"\badd\w*", message, re.IGNORECASE) else None)
        if asks_why(message) and asked_action and last.get("action") != asked_action:
            current = ", ".join(label(d) for d in draft.get("dishes") or []) or "no dishes"
            parts = [f"Nothing was {asked_action} just now. Your current selection is: {current}."]
        elif asks_why(message) and last.get("labels"):
            item = last["labels"][0]
            parts = [f"I {last['action']} \"{item}\" because your message matched that menu item. "
                     f"\"{item}\" is one item on the menu and can't be split into parts"
                     + (f"; say \"add {item.lower()}\" to put it back." if last["action"] == "removed" else ".")]
        if DIETARY_WORDS.search(message):
            parts.append(DIETARY_DISCLAIMER)
        if stage == REVIEW_STAGE:
            parts.append(REVIEW_UNCHANGED)
        elif stage == "dish":
            parts.append(dish_prompt(draft, view["dishes"], full=False))
        elif listed and parts[-1] == ASK_WHICH:
            pass  # already asked together with the list
        elif stage == "menu":
            parts.append(menu_prompt(draft, view["menus"], reuse=True))  # the same list, no model call
        else:
            parts.append(group_prompt(draft, view["groups"],
                                      menus=_group_menus(deps, actor_from_state(state), view["groups"])))
    except FabricConnectionError as error:
        return catalogue_failure(state, deps, error)
    return {
        "order": state["order_before"].model_copy(deep=True),  # questions never mutate
        "reply_parts": parts,
        "trace": [{"node": "answer_catalogue_question", "stage": stage}],
    }


def _other_menus_with(message: str, view: dict[str, Any], deps: GraphDeps, actor) -> str:
    """"Is chicken curry on this menu?": name the other approved menus (same group) that have it.

    Looks at most 15 sibling menus; answers only from approved records."""
    if not view["menu"] or not view["group"]:
        return ""
    found: dict[str, list[str]] = {}
    for menu in [m for m in view["menus"] if identity(m) != identity(view["menu"])][:15]:
        dishes = deps.catalogue.dishes(menu["reference_code"], view["group"]["reference_code"], actor,
                                       validated_menu=menu)
        for dish in _matches(message, dishes)[0]:
            found.setdefault(label(dish), []).append(label(menu))
    if not found:
        return ""
    current = label(view["menu"])
    return " ".join(f"{dish} isn't on {current}; it's on {', '.join(menus)}." for dish, menus in found.items())


def catalogue_legacy_step(state: GraphState, deps: GraphDeps) -> dict:
    """Recommendations and add-on notes keep using the existing handler."""
    result = legacy_catalogue_step(state, deps)
    result["trace"] = [{"node": "catalogue_legacy_step", "stage": result["order"].stage
                        if "order" in result else None}]
    return result


# --------------------------------------------------------------------------
# Revalidation and review handoff
# --------------------------------------------------------------------------


def revalidate_catalogue(state: GraphState, deps: GraphDeps) -> dict:
    """Before any review is shown, re-check the whole selection against the backend.

    Runs when the turn ends at the review stage after a change (or on arrival).
    The review text and review version are always rebuilt from current state.
    """
    order = state["order"]
    before = state["order_before"]
    changed = order.to_legacy() != before.to_legacy()
    if order.stage != REVIEW_STAGE or (before.stage == REVIEW_STAGE and not changed):
        return {"trace": [{"node": "revalidate_catalogue", "skipped": True}]}
    draft = order.to_legacy()
    actor = actor_from_state(state)
    parts = list(state.get("reply_parts") or [])
    try:
        result = deps.catalogue.menu_service.validate_state_catalogue(draft, actor)
        status = result["status"]
        if status == "group_unavailable":
            clear_group(draft)
            draft["stage"] = "menu_group"
            parts += ["The selected menu group is no longer available.",
                      group_prompt(draft, result["groups"])]
        elif status == "menu_unavailable":
            clear_menu(draft)
            draft["stage"] = "menu"
            parts += ["The selected menu is no longer available under the selected menu group.",
                      menu_prompt(draft, result["menus"])]
        elif status == "dishes_unavailable":
            available = {identity(d) for d in result["dishes"]}
            dropped = [label(d) for d in draft.get("dishes") or [] if identity(d) not in available]
            draft["dishes"] = [d for d in draft.get("dishes") or [] if identity(d) in available]
            draft["stage"] = "dish"
            draft[DISHES_FINISHED] = False
            parts += [f"These dishes are no longer available and were removed: {', '.join(dropped)}.",
                      dish_prompt(draft, result["dishes"])]
        else:
            if status == "addons_unavailable":  # drop add-ons no longer active or not offered with this menu
                active = {tuple(key) for key in result.get("active_addons") or []}
                dropped = [label(a) for a in draft.get("addons") or [] if identity(a) not in active]
                draft["addons"] = [a for a in draft.get("addons") or [] if identity(a) in active]
                parts.append(f"These add-ons are not available with this menu and were removed: {', '.join(dropped)}.")
            if status == "material_catalogue_changed":
                draft.update(menu_group_record=result["group"], menu_record=result["menu"],
                             dishes=result["selected_dishes"])
                parts.append("Some menu details have changed since you chose them, so please check the order again.")
            draft[DISHES_FINISHED] = True
            # the selection is checked first, so a withdrawn menu or dish is said before the delivery form
            delivered = fulfilment.delivery_only(draft)  # a buffet with no fulfilment chosen is a delivery
            lead_time.refresh(draft, lead_time_lookup())  # the menu's collection time, shown on the review
            blocked = gate(draft)  # no review while a required field is missing or a rule is broken
            if delivered:
                parts.append(delivered)
            if blocked:
                return {"order": OrderDraft.from_legacy(draft), "reply_parts": parts + blocked,
                        "trace": [{"node": "revalidate_catalogue", "status": "not_ready", "stage": draft["stage"]}]}
            parts.append(replies.review(draft))
    except FabricConnectionError as error:
        return catalogue_failure(state, deps, error)
    update = {
        "order": OrderDraft.from_legacy(draft),
        "reply_parts": parts,
        "trace": [{"node": "revalidate_catalogue", "status": status, "stage": draft["stage"]}],
    }
    if draft["stage"] == REVIEW_STAGE:
        update["review_version"] = order_revision(draft)
    return update
