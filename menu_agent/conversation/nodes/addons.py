"""Add-on step: after the dishes the customer is asked once whether they want add-ons;
they can also add, change or remove add-ons from the review.

Every add-on that can be chosen comes from the catalogue list loaded in this turn: only the add-ons of the
chosen menu group, public ones for customers and private ones for Sales Managers; the model's references
(kind "addon", with a quantity) only point at one of them, and the customer's own words are matched the same
way when the model is off. Quantities and minimums are checked here; prices come from ``domain.pricing``.
"""

from __future__ import annotations

import re
from typing import Any

from menu_agent.integrations.fabric.connection import FabricConnectionError
from menu_agent.services.submission import order_revision

from ...domain import addons, pricing
from ...domain.catalogue import label
from ...domain.field_specs import REVIEW_STAGE
from ...domain.state import OrderDraft
from ...presentation import replies, ui_blocks
from ..state import GraphDeps, GraphState, actor_from_state
from .catalogue_selection import catalogue_failure
from .review_order import review_text

ADDON_CATEGORY = "addon_category"   # draft key: the add-on category last shown (for same-name items)
# on WhatsApp a category's items are a list to tap; a tapped item asks how many
ADDON_ROW = "Add-on: "               # a list row's id: "Add-on: <category code> | <item code>"
ADDON_PENDING = "addon_pending"      # draft key: {"category", "code"} of the item whose quantity is asked
_ROW_SEPARATOR = " | "
_QUANTITY = re.compile(r"^\s*(?:x\s*)?(\d{1,4})\s*(?:x|pcs?|pieces?|sets?)?\s*[.!]?\s*$", re.IGNORECASE)


def load(deps: GraphDeps, draft: dict, actor) -> tuple[list[dict[str, Any]], list[addons.Category]]:
    """The add-ons offered, by category: in season for the event date, by their clean names."""
    items = deps.catalogue.addons(draft.get("menu_group"), actor)
    codes = sorted({str(i.get("parent_code") or "") for i in items})
    names = {code: ui_blocks.display_name(name) for code, name in deps.catalogue.addon_category_names(codes, actor).items()}
    found = addons.categories(items, names, draft.get("event_date"))
    return addons.numbered(found), found


def shown_category(draft: dict, found: list[addons.Category]) -> addons.Category | None:
    """The category on screen (the one opened last, or the only one): its numbers are the ones a customer types."""
    return next((c for c in found if c.code == draft.get(ADDON_CATEGORY)), found[0] if len(found) == 1 else None)


def addon_prompt(deps: GraphDeps, draft: dict, actor, intro: str | None = None) -> str | None:
    """The add-on question with the categories, or None when there are no add-ons to offer."""
    items, found = load(deps, draft, actor)
    if not items:
        return None
    shown = next((c for c in found if c.code == draft.get(ADDON_CATEGORY)), None)
    return replies.addon_step(found, addons.chosen(draft), shown, intro=intro,
                              page_number=int(draft.get(addons.ADDON_PAGE) or 0))


def offer_or_review(deps: GraphDeps, draft: dict, actor) -> list[str]:
    """Called when the dishes are finished: ask about add-ons once (or say there are none), then the review."""
    if draft.get(addons.ADDONS_OFFERED):
        draft["stage"] = REVIEW_STAGE
        return []
    draft[addons.ADDONS_OFFERED] = True
    prompt = addon_prompt(deps, draft, actor)
    if prompt is None:  # say so, not a silent jump to the review
        draft["stage"] = REVIEW_STAGE
        return [replies.NO_ADDONS]
    draft["stage"] = "addon"
    return [prompt]


def wants_addon_change(state: GraphState) -> bool:
    """At the review: a message about add-ons (the model named one, or the words say "add-on")."""
    references = state["interpretation"].get("references") or []
    return any(r.get("kind") == "addon" for r in references) or addons.mentions_addons(state["message"])


def wants_addons_later(state: GraphState) -> bool:
    """after "No add-ons", "I want add-ons" at the delivery details was read as
    the delivery date ("Sorry, I didn't catch that"). Once the menu is chosen and before the order is confirmed, a
    message about add-ons that isn't "no add-ons" opens the add-on step again; the details carry on after "Done"."""
    before = state["order_before"]
    draft = before.to_legacy()
    if before.stage in {"addon", REVIEW_STAGE} or not draft.get("menu") or draft.get("order_status") == "CONFIRMED":
        return False
    if state.get("applied_fields"):  # the message answered the question too: that answer is kept as usual
        return False
    message = state["message"] or ""
    return addons.mentions_addons(message) and not addons.is_no_addons(message)


def _update(draft: dict, parts: list[str], **extra: Any) -> dict:
    return {"order": OrderDraft.from_legacy(draft), "reply_parts": parts,
            "trace": [{"node": "update_addons", "stage": draft.get("stage"), **extra}]}


def _changes_text(changed: list[str], removed: list[str], problems: list[str], unknown: list[str]) -> list[str]:
    """What changed, then each item that was not added on its own line (easy to see)."""
    done = []
    if changed:
        done.append(f"Add-ons updated: {', '.join(changed)}.")
    if removed:
        done.append(f"Removed {', '.join(removed)}.")
    lines = [" ".join(done)] if done else []
    lines += problems
    if unknown:
        lines.append(f"I couldn't find {', '.join(repr(u) for u in unknown)} among the add-ons.")
    return ["\n".join(lines)] if lines else []


def update_addons(state: GraphState, deps: GraphDeps) -> dict:
    draft = state["order"].to_legacy()
    message = state["message"]
    interpretation = state["interpretation"]
    action = interpretation.get("action") or "none"
    at_review = state["order_before"].stage == REVIEW_STAGE
    references = [r for r in interpretation.get("references") or [] if r.get("kind") == "addon"]
    try:
        items, found = load(deps, draft, actor_from_state(state))
    except FabricConnectionError as error:
        return catalogue_failure(state, deps, error)
    draft[addons.ADDONS_OFFERED] = True
    if not items:
        draft["stage"] = REVIEW_STAGE
        if at_review:  # asked at the review: say so and show the review again (Confirm / change)
            try:
                review = review_text(state, deps, draft)
            except FabricConnectionError as error:
                return catalogue_failure(state, deps, error)
            return {**_update(draft, [replies.NO_ADDONS, review], action="none_available"),
                    "review_version": order_revision(draft)}
        return _update(draft, [replies.NO_ADDONS], action="none_available")

    # 1. no (more) add-ons: on to the review (revalidate_catalogue builds it)
    if not references and not at_review and (addons.is_no_addons(message) or action in {"decline", "finish"}):
        draft["stage"] = REVIEW_STAGE
        return _update(draft, [], action="finish")

    # "More": the next items of the category on screen
    shown = shown_category(draft, found)
    if message.strip().lower() in {"more", "show more", "next", "more add-ons"} and shown is not None:
        number = int(draft.get(addons.ADDON_PAGE) or 0) + 1
        draft[addons.ADDON_PAGE] = number if addons.page(shown, number)[1] else 0  # after the last page: the first
        draft[ADDON_CATEGORY], draft["stage"] = shown.code, "addon"
        return _update(draft, [replies.addon_step(found, addons.chosen(draft), shown, intro="",
                                                  page_number=draft[addons.ADDON_PAGE])], action="more")

    # 2. quantities: add-on numbers (of the category on screen), the model's references, else words
    preferred = draft.get(ADDON_CATEGORY)
    numbers = addons.read_numbers(message, list(shown.items)) if shown is not None else None
    if numbers is None and shown is None and addons.read_numbers(message, items) is not None:
        draft["stage"] = "addon"  # numbers before a category was opened: which category they mean is unknown
        return _update(draft, [replies.addon_step(found, addons.chosen(draft),
                                                  intro="Please open a category first; its items are numbered from 1.")],
                       action="numbers_without_category")
    request = numbers or (
        addons.from_references(references, items, preferred) if references
        else addons.read_request(message, items, preferred))
    if request.quantities or request.problems:
        changed, removed, problems = addons.apply(draft, request)
        parts = _changes_text(changed, removed, problems, request.unknown)
        if at_review:
            draft["stage"] = REVIEW_STAGE  # revalidate_catalogue rebuilds the review when something changed
            if not (changed or removed):
                parts.append(replies.review(draft))
            return _update(draft, parts, action="quantities", changed=len(changed) + len(removed))
        draft["stage"] = "addon"
        if changed and not (removed or problems or request.unknown):  # a short reply, the buttons do the rest
            return _update(draft, [replies.addons_added(changed)], action="quantities", changed=len(changed))
        parts.append(replies.addon_step(found, addons.chosen(draft), intro="Anything else from the add-ons?"))
        return _update(draft, parts, action="quantities", changed=len(changed) + len(removed))

    # 3. a category, "yes", or a question: show the add-ons (from the review too)
    category = addons.find_category(message, found)
    draft["stage"] = "addon"
    if category is not None:
        draft[ADDON_CATEGORY], draft[addons.ADDON_PAGE] = category.code, 0
        intro = ""  # the category heading says it ("Side Order add-ons (1–10 of 82):")
    else:
        intro = None
    unknown = [] if category is not None or addons.wants_addons(message) or addons.mentions_addons(message) \
        else request.unknown
    parts = _changes_text([], [], [], unknown)
    parts.append(replies.addon_step(found, addons.chosen(draft), category, intro=intro))
    return _update(draft, parts, action="show", category=category.code if category else None)


# --------------------------------------------------------------------------- WhatsApp list and quantity
def _item(found: list[addons.Category], category_code: str, code: str) -> dict[str, Any] | None:
    category = next((c for c in found if c.code == category_code), None)
    return next((i for i in category.items if str(i.get("reference_code")) == code), None) if category else None


def addon_tap(deps: GraphDeps, draft: dict, actor, message: str) -> list[str] | None:
    """Before the model, at the add-on step: a tapped list row (asks how many), the answer to "how many?" (the item
    is added), or "Other add-ons" (the categories). None: anything else, read as usual (an open "how many?" closes)."""
    text = " ".join(str(message or "").split())
    _, found = load(deps, draft, actor)
    if text.startswith(ADDON_ROW):
        draft.pop(ADDON_PENDING, None)
        category_code, _, code = text[len(ADDON_ROW):].partition(_ROW_SEPARATOR.strip())
        category_code, code = category_code.strip(), code.strip()
        record = _item(found, category_code, code)
        if record is None:
            return [replies.addon_step(found, addons.chosen(draft), shown_category(draft, found), intro="Sorry, that "
                                       "add-on isn't available any more.", page_number=int(draft.get(addons.ADDON_PAGE) or 0))]
        draft[ADDON_PENDING], draft[ADDON_CATEGORY] = {"category": category_code, "code": code}, category_code
        price = pricing.addon_price(record)
        return [replies.addon_quantity_question(label(record), pricing.show(price) if price else None,
                                                pricing.addon_min_quantity(record))]
    pending = draft.pop(ADDON_PENDING, None)
    if text.lower() == replies.OTHER_ADDONS.lower():
        draft.pop(ADDON_CATEGORY, None)
        draft[addons.ADDON_PAGE] = 0
        return [replies.addon_step(found, addons.chosen(draft), intro="")]
    number = _QUANTITY.match(text)
    if not pending or number is None:
        return None
    record = _item(found, str(pending.get("category")), str(pending.get("code")))
    if record is None:
        return None
    request = addons.AddonRequest()
    request.quantities.append((record, int(number.group(1))))
    changed, removed, problems = addons.apply(draft, request)
    if changed and not problems:
        return [replies.addons_added(changed)]
    if problems:
        draft[ADDON_PENDING] = pending  # e.g. under the minimum: asked again
    return _changes_text(changed, removed, problems, [])


def whatsapp_list(draft: dict, found: list[addons.Category]) -> dict[str, Any] | None:
    """The category on screen as a WhatsApp list: its items on this page (name, price), then More, Other
    add-ons and Done / No add-ons. None when no category is open or a quantity is being asked."""
    shown = shown_category(draft, found)
    if shown is None or draft.get(ADDON_PENDING):
        return None
    _, items, more = addons.page(shown, int(draft.get(addons.ADDON_PAGE) or 0))
    cards = []
    for record in items:
        price = pricing.addon_price(record)
        minimum = pricing.addon_min_quantity(record)
        facts = [pricing.show(price) if price else "Price on request", *([f"min {minimum}"] if minimum > 1 else [])]
        name = label(record)
        cards.append({"title": name, "value": f"{ADDON_ROW}{shown.code}{_ROW_SEPARATOR}{record.get('reference_code')}",
                      "facts": [name, *facts] if len(name) > 24 else facts})
    if more:
        cards.append({"title": addons.MORE, "value": addons.MORE, "facts": [f"More {shown.name} add-ons"]})
    if len(found) > 1:
        cards.append({"title": replies.OTHER_ADDONS, "value": replies.OTHER_ADDONS, "facts": ["Back to the categories"]})
    finish = replies.ADDONS_DONE if addons.chosen(draft) else replies.NO_ADDONS_CHIP
    cards.append({"title": finish, "value": finish, "facts": ["Review your order"]})
    return {"type": "choice_cards", "level": "addon", "title": f"{shown.name} add-ons", "cards": cards}
