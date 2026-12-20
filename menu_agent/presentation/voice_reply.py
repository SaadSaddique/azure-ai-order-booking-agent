"""What a voice call says: the chat reply made pleasant to hear.

Presentation only, like the web ``ui`` blocks: the chat text, cards and WhatsApp are unchanged; the web voice
call (``frontend/voice.js``) reads ``voice_reply`` from the /chat response instead of the reply.

* "(Optional)" becomes a natural sentence.
* Menu groups, menus, dishes and add-ons are never read one by one: the voice says they are on the screen
  and how to choose ("I've picked 3 menu styles…"). What was just added is said as a count.
* The review is not read out: the voice asks the customer to check it on the screen and say what to change,
  or confirm.
* After the order is placed: thanks, the reference, and that the call ends (the page then hangs up).
* the address question is asked without the example (a caller repeated it back);
  the example is read only after an address that was wrong or incomplete, as one spoken sentence.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from ..domain.validation.billing_information import ADDRESS_FORMAT, EXAMPLE_ADDRESS
from .ui_blocks import display_name

OPTIONAL = re.compile(r"\s*\((?:Optional|optional)\)\.?")
OPTIONAL_SPOKEN = " It's optional, so feel free to skip it if you like."
_LIST_LINE = re.compile(r"^\s*(?:[•\-*]|\d+\.)\s+")
_CHANGE = re.compile(r"^(?:Added|Removed|Replaced|Add-ons updated|Already selected)\b")
PICKING_STAGES = ("menu_group", "menu", "dish", "addon")
REVIEW_STAGE = "complete"
# the example in the address questions, left out when first asking on a call
_ASKING_EXAMPLE = re.compile(r",\s*for example: 12 Marina View(?:, Asia Square Tower 1)?, #08-33\.")
_ASKING_FORM = f"What's the delivery address? {ADDRESS_FORMAT}"
ASKING_SPOKEN = "What's the delivery address? Please include the block or house number and the street."
ADDRESS_FORMAT_SPOKEN = ("Please say the full address: the block or house number and the street, then the building, "
                         "floor and unit if there is one. For example: 12 Marina View, Asia Square Tower 1, "
                         "unit 08-33.")
REVIEW_SPOKEN = ("Your order is ready on your screen. Please check it and tell me if you'd like to change anything, "
                 "or say confirm to place it.")


def _paragraphs(reply: str) -> list[str]:
    return [p.strip() for p in re.split(r"\n\s*\n", reply or "") if p.strip()]


def _kept(paragraph: str) -> bool:
    """A paragraph worth saying at a picking step: no list, no "Selected so far", no change list."""
    lines = paragraph.splitlines()
    if any(_LIST_LINE.match(line) for line in lines):
        return False
    first = lines[0] if lines else ""
    return not (first.startswith(("Selected so far", "All dishes", "Here's your order")) or _CHANGE.match(first))


def _plural(count: int, word: str) -> str:
    return f"{count} {word}{'' if count == 1 else 's'}"


def _name(record: Any, fallback: str) -> str:
    label = (record or {}).get("reference_label") if isinstance(record, Mapping) else None
    return display_name(str(label or fallback or "")).replace("_", " ")


def _step(state: Mapping[str, Any], ui: Mapping[str, Any] | None, changed: bool) -> str:
    stage = state.get("stage")
    ui = ui or {}
    if stage == "menu_group":
        count = len(ui.get("cards") or [])
        styles = f"I've picked {_plural(count, 'menu style')}" if count else "I've picked some menu styles"
        return f"{styles} that suit your order. They're on your screen; just tell me which one you'd like."
    if stage == "menu":
        group = _name(state.get("menu_group_record"), state.get("menu_group") or "this group")
        return (f"Here are the menus in {group} that suit your order. Have a look on your screen and tell me "
                "which one you'd like.")
    if stage == "dish":
        chosen = len(state.get("dishes") or [])
        menu = _name(state.get("menu_record"), state.get("menu") or "your menu")
        if not chosen:
            return (f"The dishes for {menu} are on your screen. Choose the ones you like, or say "
                    "\"add the suggestions\".")
        return (f"You've chosen {chosen} dish{'' if chosen == 1 else 'es'} so far. Pick any more on your "
                "screen, or say done when you're finished.")
    if stage == "addon":
        chosen = sum(1 for a in state.get("addons") or [] if isinstance(a, Mapping))
        if changed or chosen:
            return (f"You've added {_plural(chosen, 'add-on')}. Anything else from the add-ons on your screen? "
                    "Or say no more add-ons.")
        return ("There are some add-ons you can add. They're on your screen; tell me which ones you'd like, or say "
                "no add-ons.")
    return ""


def spoken_address(text: str) -> str:
    """a call asks for an address without the example, and reads the example only after a wrong one."""
    text = text.replace(_ASKING_FORM, ASKING_SPOKEN)  # "A different address": asking, not a wrong address
    text = _ASKING_EXAMPLE.sub(".", text)
    text = text.replace(ADDRESS_FORMAT, ADDRESS_FORMAT_SPOKEN)
    return text.replace(EXAMPLE_ADDRESS, "That's our example address. Please tell me your own address.")


def voice_reply(reply: str, state: Mapping[str, Any], ui: Mapping[str, Any] | None = None,
                order_persistence: str | None = None) -> str:
    """The words a voice call says for this reply."""
    if order_persistence == "saved" and state.get("order_status") == "CONFIRMED":
        reference = state.get("fabric_order_id") or state.get("booking_reference")
        said = f" Your reference is {reference}." if reference else ""
        return ("Thank you for your order! Your order is confirmed and has been sent to our booking "
                f"team.{said} I'll end the call now. Goodbye!")
    stage = state.get("stage")
    if state.get("guest_minimum_asked"):  # the keep-or-menus question is said as written
        return OPTIONAL.sub(OPTIONAL_SPOKEN, reply or "").strip()
    reply = spoken_address(reply or "")
    if stage in PICKING_STAGES:
        paragraphs = _paragraphs(reply)
        changed = any(_CHANGE.match(p) for p in paragraphs)
        kept = [p for p in paragraphs if _kept(p)]
        return " ".join([*kept, _step(state, ui, changed)]).strip()
    if stage == REVIEW_STAGE and state.get("order_status") != "CONFIRMED":
        kept = [p for p in _paragraphs(reply) if _kept(p) and "confirm" not in p.lower()]
        return " ".join([*kept, REVIEW_SPOKEN]).strip()
    return OPTIONAL.sub(OPTIONAL_SPOKEN, reply or "").strip()
