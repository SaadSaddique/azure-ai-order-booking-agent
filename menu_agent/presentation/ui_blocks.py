"""Display blocks for the web chat (additive ``ui`` field of the ``/chat`` response).

Presentation only: the same facts the text reply already gives, shaped for cards, a dish
picker and small forms. Nothing here decides or changes the order. Every button in the
browser sends an ordinary chat message (a label, "Add …", a question, or "Guests: 40"), so
the backend validates it exactly as if the customer had typed it. Other channels
(WhatsApp, voice) keep using the text reply.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from ..domain import fulfilment, pricing
from ..domain import recommendation as recs
from ..domain.budget import dollars
from ..domain.catalogue import SUGGESTIONS, identity, label, norm
from ..domain.field_specs import (
    COPY_FROM,
    DIFFERENT_ADDRESS,
    FIELD_BY_NAME,
    SAME_AS_BILLING,
    address_lookup_on,
    asked_after_catalogue,
    label_for,
    skip_allowed,
)
from ..integrations.llm import menu_recommender
from ..prompts.rules import NO_MODEL_MENUS
from . import replies

# Intake fields that can be answered together in one small form (title, hint, submit, fields).
# Each value is sent as the plain answer when the assistant asks that question (see frontend/app.js).
FORMS: dict[str, tuple[str, str, str, tuple[str, ...]]] = {
    "customer": ("Your details", "Who the order is for.", "Confirm details", ("customer_name", "customer_email")),
    "event": ("Tell us about the event", "This drives the menu recommendations.", "Looks good",
              ("occasion", "event_date", "packs_count", "eating_time", "budget_per_pax")),
    # for every order, after the event details
    "billing": ("Billing details", "Who the bill is addressed to, and where it goes.", "Confirm details",
                ("billing_attention", "billing_phone", "billing_address", "billing_postal_code")),
    "delivery": ("Delivery details", "How the food reaches you. Address fields are for delivery only.",
                 "Confirm details",
                 ("delivery_type", "delivery_date", "delivery_time_from", "delivery_address",
                  "delivery_postal_code", "delivery_attention", "delivery_phone", "lift_available",
                  "special_instruction")),
}
INPUT_TYPES = {"event_date": "date", "delivery_date": "date", "eating_time": "time", "delivery_time_from": "time",
               "packs_count": "number", "customer_email": "email", "delivery_phone": "tel", "billing_phone": "tel",
               "delivery_type": "select", "lift_available": "select",
               "special_instruction": "textarea"}
SELECT_OPTIONS = {"delivery_type": ["Delivery", "Self-collect"], "lift_available": ["Yes", "No"]}
FULL_WIDTH = {"occasion", "billing_address", "delivery_address", "special_instruction"}
SUBHEADINGS = {"delivery_type": "Fulfilment", "delivery_address": "Address and contact",
               "lift_available": "At the venue"}
FIELD_HINTS = {"occasion": "e.g. birthday party, team meeting", "packs_count": "Number of guests",
               "budget_per_pax": "SGD per guest, e.g. 20 or 20-25",
               "delivery_postal_code": "6 digits", "delivery_phone": "e.g. 9123 4567",
               "billing_postal_code": "6 digits", "billing_phone": "e.g. 9123 4567",
               "special_instruction": "Access, timing or other notes"}
# the form's occasion ideas are the decided occasion list (no "Skip": the field is optional)
OCCASION_IDEAS = [choice for choice in replies.OCCASION_CHOICES if choice != "Skip"]
MESSAGE_LABELS = {"customer_name": "Name", "customer_email": "Email", "billing_attention": "Billing attention",
                  "billing_phone": "Billing phone", "billing_address": "Billing address",
                  "billing_postal_code": "Billing postal code",
                  "occasion": "Occasion", "event_date": "Event date", "packs_count": "Guests",
                  "eating_time": "Eating time", "budget_per_pax": "Budget per guest",
                  "delivery_type": "Fulfilment", "delivery_date": "Delivery date",
                  "delivery_time_from": "Delivery time", "delivery_address": "Delivery address",
                  "delivery_postal_code": "Postal code", "delivery_attention": "Delivery contact",
                  "delivery_phone": "Phone", "lift_available": "Lift",
                  "special_instruction": "Notes"}
DELIVERY = {"delivery_type": "DELIVERY"}
DELIVERY_ONLY_CARD = "Delivery only"   # a buffet card, while delivery or self-collect isn't chosen
ADDRESS_CHOICE = "delivery_address_choice"   # not a field; its answer is sent as the delivery address
# DIFFERENT_ADDRESS: domain/field_specs.py (one wording for the web form and the WhatsApp button)


_KEEP_CAPS = {"BBQ", "CNY", "VIP", "HQ", "MOE", "GST", "DIY", "ALC"}


def display_name(text: str) -> str:
    """"INTERNATIONAL_BUFFET_10+1" → "International Buffet 10+1" for the card; the message keeps the label."""
    words = str(text).replace("_", " ").split()
    if not any(w.isupper() and len(w) > 1 for w in words) and "_" not in str(text):
        return str(text)

    def word(w: str) -> str:
        letters = "".join(c for c in w if c.isalpha())
        if not letters or not letters.isupper() or len(letters) == 1 or letters in _KEEP_CAPS:
            return w
        return w[0] + w[1:].lower() if not w[0].isalpha() else w.capitalize()

    return " ".join(word(w) for w in words)


def _open(draft: Mapping[str, Any], name: str) -> bool:
    """Not answered or skipped yet."""
    return draft.get(name) in (None, "") and name not in (draft.get("skipped_fields") or [])


def _missing(draft: Mapping[str, Any], name: str) -> bool:
    return FIELD_BY_NAME[name].applies(draft) and _open(draft, name)


def _field_default(draft: Mapping[str, Any], name: str) -> str:
    """A field's suggested value from data already collected, so the user confirms rather than re-enters it
    (``COPY_FROM``: the delivery/collection date defaults to the event date, the delivery contact and
    phone to the billing ones). Empty when there is nothing obvious to copy. Only a default: the field stays
    editable and is never made required by it."""
    source = COPY_FROM.get(name)
    value = draft.get(source) if source else None
    return str(value) if value not in (None, "") else ""


def _field(draft: Mapping[str, Any], name: str, when: str | None = None) -> dict[str, Any]:
    """``when``: the field is shown (and asked) only when the fulfilment choice in the form is that value."""
    state = {**draft, **DELIVERY} if when else draft
    wording = label_for(name, state) if name in {"delivery_date", "delivery_time_from"} else None
    shown = {"customer_name": "Company name" if draft.get("contact_type") == "COMPANY" else "Your name",
             "packs_count": "Number of guests", "delivery_type": "Delivery or self-collect",
             "delivery_date": "Delivery or collection date", "delivery_time_from": "Delivery or collection time",
             "lift_available": "Lift available", "special_instruction": "Special instructions"
             }.get(name) or label_for(name, draft)
    required = not skip_allowed(name, state)
    options, hint = SELECT_OPTIONS.get(name, []), FIELD_HINTS.get(name, "")
    if name in POSTAL_OF.values() and address_lookup_on():
        hint = ONE_ADDRESS_HINT
    if name == "delivery_type" and fulfilment.not_collectable(draft.get("menu_record") or {}):
        options, hint = ["Delivery"], fulfilment.DELIVERY_ONLY  # a buffet has no self-collect
    return {"name": name, "label": shown, "message_label": wording or MESSAGE_LABELS.get(name, name),
            "input": INPUT_TYPES.get(name, "text"), "options": options,
            "required": required and not when, "required_when": "Delivery" if when and required else "",
            "when": {"field": "delivery_type", "value": when} if when else None,
            "full": name in FULL_WIDTH, "group": SUBHEADINGS.get(name, ""),
            "hint": hint, "ideas": OCCASION_IDEAS if name == "occasion" else [],
            "default": _field_default(draft, name)}


def intake_block(draft: Mapping[str, Any]) -> dict[str, Any] | None:
    """A small form when the current question is the first open one of a group of related fields, else a typed
    input. The group's answered fields stay in the form (``done``), so the card fills in until it is complete."""
    stage = draft.get("stage")
    if stage not in FIELD_BY_NAME or draft.get("pending_confirmation"):
        return None
    for title, hint, submit, names in FORMS.values():
        fields = []
        choosing = "delivery_type" in names and _missing(draft, "delivery_type")
        for name in names:
            if asked_after_catalogue(name, draft):
                continue  # the time comes once the delivery type is chosen (the menu's rule fills it)
            if _one_address_field(draft, name):
                continue  # one address field; its postal code is looked up
            if _missing(draft, name):
                fields.append(_field(draft, name))
            elif choosing and _open(draft, name) and FIELD_BY_NAME[name].applies({**draft, **DELIVERY}):
                fields.append(_field(draft, name, when="Delivery"))  # delivery-only, shown once chosen
            elif FIELD_BY_NAME[name].applies(draft) and not _open(draft, name):
                fields.append(_field(draft, name) | {"done": True})  # answered or skipped: shown filled in
        asking = [field for field in fields if not field.get("done")]
        if asking and asking[0]["name"] == stage and len(fields) > 1:
            for field in asking:  # e.g. the delivery time: optional for collection, required for delivery
                if choosing and not field["required"] and not skip_allowed(field["name"], {**draft, **DELIVERY}):
                    field["required_when"] = "Delivery"
            _address_choice(draft, fields)
            return {"type": "form", "title": title, "hint": hint, "fields": fields, "submit": submit}
    if stage in INPUT_TYPES or stage in FIELD_HINTS:
        return {"type": "form", "title": "", "hint": "", "fields": [_field(draft, stage)], "submit": "Send"}
    return None


# with the postal code lookup on, the web form has one address field (the postal code
# alone, or the full address); the postal code field shows only if it is still open once the address is in
POSTAL_OF = {"billing_postal_code": "billing_address", "delivery_postal_code": "delivery_address"}
ONE_ADDRESS_HINT = "Postal code (we'll look it up), or the full address"


def _one_address_field(draft: Mapping[str, Any], name: str) -> bool:
    return name in POSTAL_OF and address_lookup_on() and _open(draft, POSTAL_OF[name])


def _address_choice(draft: Mapping[str, Any], fields: list[dict[str, Any]]) -> None:
    """an open delivery address gets "Same as billing address / A different address";
    the address and postal code fields show only for a different address."""
    at = next((i for i, f in enumerate(fields) if f["name"] == "delivery_address" and not f.get("done")), None)
    if at is None or draft.get("billing_address") in (None, ""):
        return
    address = dict(fields[at])
    show = {"field": ADDRESS_CHOICE, "value": DIFFERENT_ADDRESS}
    for field in fields:
        if field["name"] in {"delivery_address", "delivery_postal_code"} and not field.get("done"):
            field["when"] = [*([field["when"]] if field["when"] else []), show]
            field["required_when"] = ""
    fields.insert(at, {**address, "name": ADDRESS_CHOICE, "answers": "delivery_address", "label": "Delivery address",
                       "input": "select", "options": [SAME_AS_BILLING, DIFFERENT_ADDRESS], "full": True,
                       "hint": "", "when": address["when"], "required_when": address["required_when"]})


def buttons_block(buttons: list[tuple[str, str]], *, title: str = "", text: str = "",
                  primary: str | None = None) -> dict[str, Any] | None:
    """A simple prompt with 1-8 tappable buttons, for a yes/no or short multiple-choice question (e.g.
    "individual or company?"). Each ``(label, value)`` becomes a button whose ``value`` is sent as the turn's
    message when clicked, so the backend validates it exactly like typed text. ``primary`` emphasises the one
    button with that value. Presentation only, additive to the text reply; returns None when no button is given.

    Shape: ``{"type": "buttons", "title", "text", "buttons": [{"label", "value"}, ...], "primary"?}``.
    """
    shaped = [{"label": str(label), "value": str(value)}
              for label, value in buttons if str(label).strip() and str(value).strip()]
    if not shaped:
        return None
    block: dict[str, Any] = {"type": "buttons", "title": title, "text": text, "buttons": shaped[:8]}
    if primary:
        block["primary"] = str(primary)
    return block


def group_cards(draft: Mapping[str, Any], groups: list[dict], menus: Mapping[str, list[dict]]) -> dict[str, Any]:
    who = recs.profile(draft)
    groups, menus = fulfilment.offered_groups(groups, menus, draft)  # no buffets for self-collection
    structured = any(recs.attributes(m) for listed in menus.values() for m in listed)
    shown = [g for g in groups if menus.get(g["reference_code"])] if structured else groups
    ranked = menu_recommender.recommend_groups(draft, shown, menus) if structured else []
    picked = {identity(p.group): rank for rank, p in enumerate(ranked)}
    # only the 3 most related groups are shown; without picks, the first 3 that suit
    shown = [p.group for p in ranked] or [g for g in shown if recs.recommendable(g, draft)][:recs.MAX_GROUPS]
    cards = []
    for group in shown:
        listed = menus.get(group["reference_code"]) or []
        fitting = [m for m in listed if recs.fits(m, who.guests)]
        prices = [p for p in (recs.price(m) for m in fitting or listed) if p is not None]
        facts = [f"{len(listed)} menu{'s' if len(listed) != 1 else ''}"] if listed else []
        if prices:
            facts.append(f"from {dollars(min(prices))}")
        note = ""
        if who.guests and listed and not fitting:
            note = f"Every menu here needs more than {who.guests} guests"
        elif who.guests and len(fitting) < len(listed):
            facts.append(f"{len(fitting)} suit {who.guests} guests")
        if not note and fulfilment.listing_note([group], draft):
            note = DELIVERY_ONLY_CARD
        # the card sends the name it shows ("High Tea", not "HIGH_TEA"), so the chat shows it
        # the title is the group's shown name ("Mini Buffet / Party Sets"); the value
        # sends a name the matcher knows (the shown name is matched too, typed)
        cards.append({"title": replies.group_name(group), "value": display_name(label(group)), "facts": facts,
                      "note": note,
                      # a few of its menus, for the WhatsApp list row
                      "examples": [display_name(label(m)) for m in (fitting or listed)[:3]],
                      "recommended": identity(group) in picked, "rank": picked.get(identity(group), len(picked)),
                      "available": bool(fitting) or not who.guests,
                      "info": f"What menus are in {replies.group_name(group)}?"})
    cards.sort(key=lambda c: (c.pop("rank"), not c["available"]))
    return {"type": "choice_cards", "level": "menu_group", "title": "Choose a style of menu",
            "subtitle": replies.suggested_line("menu groups", who.occasion, who.guests).rstrip(":"), "cards": cards}


def menu_cards(draft: Mapping[str, Any], menus: list[dict]) -> dict[str, Any]:
    who = recs.profile(draft)
    menus = fulfilment.offered(menus, draft)  # no buffet menus for self-collection
    # cached, the text reply asked already; the picks already shown, when the order has them
    model = menu_recommender.shown(draft, menus) or menu_recommender.recommend(draft, menus)
    ranked = [record for record, _ in model.picks] if model is not None else []  # no model: none recommended
    reasons = {identity(record): why for record, why in model.picks} if model is not None else {}
    picked = {identity(m): rank for rank, m in enumerate(ranked)}
    # every related menu the model picked (no fixed number); no "show more"
    shown = ranked or recs.order_menus(menus, who)[:NO_MODEL_MENUS]
    cards = []
    for menu in shown:
        fits = recs.fits(menu, who.guests)
        cards.append({"title": display_name(label(menu)), "value": display_name(label(menu)),
                      "facts": recs.menu_details(menu).split(" · ")
                      if recs.menu_details(menu) else [],
                      "recommended": identity(menu) in picked, "rank": picked.get(identity(menu), len(picked)),
                      "reason": reasons.get(identity(menu), ""),
                      "available": fits,
                      "note": (f"Needs at least {recs.min_pax(menu)} guests" if not fits
                               else DELIVERY_ONLY_CARD if fulfilment.listing_note([menu], draft) else ""),
                      "info": f"What does {display_name(label(menu))} include?"})
    cards.sort(key=lambda c: (c.pop("rank"), not c["available"]))
    record = draft.get("menu_group_record") or {}
    group = replies.group_name(record) if record.get("reference_label") else "this group"
    block = {"type": "choice_cards", "level": "menu", "title": f"Menus in {group}",
             "subtitle": replies.suggested_line("menus", who.occasion, who.guests).rstrip(":"), "cards": cards}
    return block


def dish_picker(draft: Mapping[str, Any], dishes: list[dict]) -> dict[str, Any]:
    menu = draft.get("menu_record") or {}
    shown = {tuple(i) for i in draft.get(SUGGESTIONS) or []}
    chosen = {identity(d) for d in draft.get("dishes") or []}
    counts: dict[str, int] = {}
    for dish in dishes:
        counts[norm(label(dish))] = counts.get(norm(label(dish)), 0) + 1
    sections = recs.by_category(dishes) or [("Dishes", dishes)]

    def item(dish: dict) -> dict[str, Any]:
        # premium dishes are labelled in the list, never named in the price rows
        return {"label": label(dish), "suggested": identity(dish) in shown, "selected": identity(dish) in chosen,
                "extra": replies.premium_tag(dish), "unique": counts[norm(label(dish))] == 1}

    return {"type": "dish_picker", "title": display_name(label(menu)) if menu else "Choose your dishes",
            "facts": recs.menu_details(menu).split(" · ") if menu and recs.menu_details(menu) else [],
            "target": recs.item_count(menu) if menu else None, "suggested": len(shown),
            "selected": len(chosen), "sections": [{"name": n, "dishes": [item(d) for d in s]} for n, s in sections]}


def addon_picker(draft: Mapping[str, Any], found: list[Any]) -> dict[str, Any]:
    """The add-on step: categories with their items, each with a price and a quantity box. The
    browser sends one message, "Add-ons:" then one "2 x Name" line per change (0 removes), and the backend
    reads it like typed text. ``found`` are ``domain.addons.Category``."""
    current = {identity(a): pricing.addon_quantity(a) for a in draft.get("addons") or [] if isinstance(a, Mapping)}

    def item(record: Mapping[str, Any]) -> dict[str, Any]:
        price = pricing.addon_price(record)
        # "code" keeps each item's quantity its own in the browser
        return {"code": str(record.get("reference_code") or label(record)), "label": label(record),
                "price": pricing.show(price) if price else "Price on request",
                "min": pricing.addon_min_quantity(record), "quantity": current.get(identity(record), 0)}

    return {"type": "addon_picker", "title": "Add-ons", "facts": ["Priced per item", "Optional"],
            "chosen": sum(1 for q in current.values() if q > 0),
            "sections": [{"name": c.name, "items": [item(r) for r in c.items]} for c in found]}


_FORM_LINE = re.compile(r"^\s*([^:\n]{2,60}):\s*(.*?)\s*$")


def form_answers(message: str, draft: Mapping[str, Any]) -> dict[str, str]:
    """a combined form answer from the web form, one "Label: value" line per field
    ("Delivery address: Same as billing address"), read back as {field: value}. Labels are the form's own
    (shown label, message label, field label); an unknown line is left to the model. {} when the message is not a
    form answer (fewer than two such lines)."""
    labels: dict[str, str] = {}
    for name in FIELD_BY_NAME:
        field = _field(draft, name)
        for wording in (field["label"], field["message_label"], label_for(name, draft)):
            labels.setdefault(str(wording).strip().lower(), name)
    found: dict[str, str] = {}
    for line in str(message or "").splitlines():
        match = _FORM_LINE.match(line)
        name = labels.get(match.group(1).strip().lower()) if match else None
        if name and match.group(2):
            found[name] = match.group(2)
    return found if len(found) >= 2 else {}

