"""Send messages through the WhatsApp Cloud API.

The only file that calls Meta to send; moving to Twilio later means replacing this one.
"""

from __future__ import annotations

import logging
import os

import httpx

from ...domain.validation.billing_information import (
    location_text as shared_location_text,
)
from .config import WhatsAppConfig, whatsapp_config

logger = logging.getLogger(__name__)

MAX_TEXT_CHARACTERS = 4096  # WhatsApp limit for one text message
TIMEOUT_SECONDS = 10.0


class WhatsAppSendError(RuntimeError):
    """Meta did not accept the message."""


def split_text(text: str, limit: int = MAX_TEXT_CHARACTERS) -> list[str]:
    """Pieces of at most ``limit`` characters, cut at a line break where possible."""
    pieces: list[str] = []
    rest = text.strip()
    while len(rest) > limit:
        cut = rest.rfind("\n", 0, limit)
        cut = cut if cut > 0 else limit
        pieces.append(rest[:cut].rstrip())
        rest = rest[cut:].lstrip()
    return [*pieces, rest] if rest else pieces


def send_text(to: str, text: str, config: WhatsAppConfig | None = None) -> None:
    """Send ``text`` to the WhatsApp number ``to`` (as Meta gave it in the webhook)."""
    for piece in split_text(text):
        send_payload({"messaging_product": "whatsapp", "recipient_type": "individual", "to": to,
                      "type": "text", "text": {"preview_url": False, "body": piece}}, config)


# the reply's quick replies as WhatsApp's own buttons (up to 3) or a list (up to 10 rows).
# A tap comes back with the option's id, which is the option's full text, so the agent reads it as if typed.
MAX_BUTTONS, MAX_BUTTON_TITLE = 3, 20
MAX_ROWS, MAX_ROW_TITLE, MAX_ROW_DESCRIPTION = 10, 24, 72
MAX_INTERACTIVE_BODY = 1024  # buttons and list messages
MAX_OPTION_ID = 200
LIST_BUTTON = "Choose"
# a button shows a shorter title for an option too long for one (20), and still sends the whole
# option, so "Same as billing address" is a button instead of a one-row list
BUTTON_TITLES = {"Same as billing address": "Same as billing",
                 "Get a call from our AI agent": "Get a call (free)",  # (live_call.GET_CALL)
                 "Change billing address": "Billing address",      # (domain/catalogue.WHICH_ADDRESS)
                 "Change delivery address": "Delivery address"}
# "Order menu: <group> | <menu>" (conversation/nodes/explore.py) shows as "Order this menu"
# and sends the codes, so a tap on an older message still orders that menu
BUTTON_PREFIX_TITLES = {"Order menu: ": "Order this menu"}


def button_title(option: str) -> str:
    if option in BUTTON_TITLES:
        return BUTTON_TITLES[option]
    return next((title for prefix, title in BUTTON_PREFIX_TITLES.items() if option.startswith(prefix)), option)


def choices_message(to: str, body: str, options: list[str]) -> dict | None:
    """Buttons when there are at most 3 short options, else a list of up to 10 rows; None when the options don't
    fit either (too many, or one too long to send back whole) or the body is too long."""
    options = [o for o in dict.fromkeys(str(o).strip() for o in options) if o]
    if not options or not body.strip() or len(body) > MAX_INTERACTIVE_BODY or len(options) > MAX_ROWS \
            or any(len(o) > MAX_OPTION_ID for o in options):
        return None
    if len(options) <= MAX_BUTTONS and all(len(button_title(o)) <= MAX_BUTTON_TITLE for o in options):
        action: dict = {"buttons": [{"type": "reply", "reply": {"id": o, "title": button_title(o)}}
                                    for o in options]}
        kind = "button"
    else:  # a long option is cut in the row title and shown whole in its description
        rows = [{"id": o, "title": o if len(o) <= MAX_ROW_TITLE else o[:MAX_ROW_TITLE - 1].rstrip() + "…",
                 **({"description": o[:MAX_ROW_DESCRIPTION]} if len(o) > MAX_ROW_TITLE else {})} for o in options]
        action, kind = {"button": LIST_BUTTON, "sections": [{"title": "Options", "rows": rows}]}, "list"
    return {"messaging_product": "whatsapp", "recipient_type": "individual", "to": to, "type": "interactive",
            "interactive": {"type": kind, "body": {"text": body}, "action": action}}


# the suggested menu groups (3) and menus (up to 10) as a list. Catalogue names can be
# longer than a row title (24): they are cut at a word, look-alikes keep their last word ("Baby's Full Month… A"),
# and the tap still sends the full name. Each row's line: price, minimum guests and why it suits (72).
MAX_CARD_ROWS = 10
CARD_SECTIONS = {"menu_group": "Menu styles", "menu": "Menus", "addon": "Add-ons",  # addon:
                 "order": "Your orders"}  # "My orders"
MORE_MENUS = "You can also type the name of any other menu."


def _cut(name: str, room: int) -> str:
    """The name cut at a word to fit ``room`` characters, ending with "…"."""
    text = name[:room - 1]
    if len(name) > room - 1 and name[room - 1] != " " and " " in text:
        text = text[:text.rfind(" ")]
    return text.rstrip(" -/(,.") + "…"


def short_titles(names: list[str], limit: int = MAX_ROW_TITLE) -> list[str]:
    """Row titles of at most ``limit`` characters that still tell the names apart: names that look the same once
    cut keep the words that differ ("Baby's Full Month… A", "Stamford… Mini Buffet")."""
    cut = [name if len(name) <= limit else _cut(name, limit) for name in names]
    titles = list(cut)
    for title in set(cut):
        group = [index for index, other in enumerate(cut) if other == title]
        if len(group) < 2:
            continue
        words = [names[index].split() for index in group]
        same = 0  # leading words they all share
        while all(len(w) > same + 1 for w in words) and len({w[same] for w in words}) == 1:
            same += 1
        for index, w in zip(group, words):
            head, tail = " ".join(w[:same]), " ".join(w[same:])
            room = limit - len(tail) - 1
            titles[index] = f"{_cut(head, room)} {tail}" if head and room >= 6 else (
                tail if len(tail) <= limit else _cut(tail, limit))
    for index, title in enumerate(titles):  # still the same: number them
        if titles.count(title) > 1:
            mark = f" ({titles[:index + 1].count(title)})"
            titles[index] = title[:limit - len(mark)] + mark
    return titles


def _readable(name: str) -> str:
    """"BANQUET" -> "Banquet": catalogue names in capitals read like the others."""
    return name.title() if name.isupper() else name


def cards_message(to: str, body: str, block: dict) -> dict | None:
    """The web chat's suggestion cards (menu groups or menus) as a list; None when there are none."""
    cards = [card for card in block.get("cards") or [] if card.get("value")][:MAX_CARD_ROWS]
    if not cards or not body.strip() or len(body) > MAX_INTERACTIVE_BODY:
        return None
    titles = short_titles([_readable(str(card.get("title") or card["value"])) for card in cards])
    rows = []
    for card, title in zip(cards, titles):
        details = [*(card.get("facts") or []), card.get("reason") or card.get("note") or "",
                   ", ".join(card.get("examples") or [])]
        line = " · ".join(part for part in details if part)
        rows.append({"id": str(card["value"])[:MAX_OPTION_ID], "title": title,
                     **({"description": line if len(line) <= MAX_ROW_DESCRIPTION
                         else line[:MAX_ROW_DESCRIPTION - 1].rstrip(" ·,") + "…"} if line else {})})
    section = CARD_SECTIONS.get(str(block.get("level")), "Options")
    return {"messaging_product": "whatsapp", "recipient_type": "individual", "to": to, "type": "interactive",
            "interactive": {"type": "list", "body": {"text": body},
                            "action": {"button": LIST_BUTTON, "sections": [{"title": section, "rows": rows}]}}}


def tapped_text(message: dict) -> str | None:
    """The option a customer tapped (a reply button or a list row), as the text it stands for; None otherwise."""
    interactive = message.get("interactive") or {}
    if message.get("type") == "interactive" and interactive.get("type") in {"button_reply", "list_reply"}:
        reply = interactive.get(interactive["type"]) or {}
        text = str(reply.get("id") or reply.get("title") or "").strip()
        return text or None
    if message.get("type") == "button":  # a quick-reply button on a template message
        text = str((message.get("button") or {}).get("text") or "").strip()
        return text or None
    return None


# a location the customer shares (where they are, a dropped pin or a place they searched
# for) is read as text the agent understands (domain.validation.billing_information.shared_location).
#: no "Send location" button; the address questions say how to share one.
def location_text(message: dict) -> str | None:
    """A shared location as "Shared location: <lat>,<lng> | <place name>, <place address>"; None otherwise."""
    if message.get("type") != "location":
        return None
    place = message.get("location") or {}
    try:
        latitude, longitude = float(place["latitude"]), float(place["longitude"])
    except (KeyError, TypeError, ValueError):
        return None
    words = ", ".join(" ".join(str(place.get(key) or "").split()) for key in ("name", "address") if place.get(key))
    return shared_location_text(latitude, longitude, words[:200])


# approved message templates, named in .env; unset = off (the free buttons are used)
TEMPLATE_CALL_OFFER = "WHATSAPP_TEMPLATE_CALL_OFFER"           # ai_call_offer_v2: {{1}} customer ID
TEMPLATE_ORDER_CONFIRMED = "WHATSAPP_TEMPLATE_ORDER_CONFIRMED"  # order_confirmed: {{1}} reference, {{2}} guests, {{3}} date


def template_name(setting: str) -> str | None:
    return os.getenv(setting, "").strip() or None


def template_message(to: str, name: str, params: list[str]) -> dict:
    """A template message with its body variables in order ({{1}}, {{2}} …). The buttons are the template's own:
    a quick reply comes back as a ``button`` message (``tapped_text``), a phone button dials and sends nothing."""
    template: dict = {"name": name, "language": {"code": os.getenv("WHATSAPP_TEMPLATE_LANGUAGE", "").strip() or "en"}}
    if params:
        template["components"] = [{"type": "body", "parameters": [{"type": "text", "text": str(p)} for p in params]}]
    return {"messaging_product": "whatsapp", "recipient_type": "individual", "to": to, "type": "template",
            "template": template}


def send_payload(payload: dict, config: WhatsAppConfig | None = None) -> None:
    """Send one message (text, or an interactive Flow message) through the Cloud API."""
    settings = config or whatsapp_config()
    settings.require_sending()
    headers = {"Authorization": f"Bearer {settings.access_token}"}
    try:
        response = httpx.post(settings.messages_url, json=payload, headers=headers, timeout=TIMEOUT_SECONDS)
    except httpx.HTTPError as error:
        raise WhatsAppSendError(f"WhatsApp send failed: {type(error).__name__}") from error
    if response.status_code >= 400:
        # Meta's error code only: the body can echo the message text.
        code = _error_code(response)
        logger.warning("whatsapp_send_failed status=%s code=%s type=%s reason=%s", response.status_code, code,
                       payload.get("type"), _error_reason(response))
        raise WhatsAppSendError(f"WhatsApp send failed: HTTP {response.status_code} (code {code})")


def _error_reason(response: httpx.Response) -> str:
    """Meta's explanation (to see why a Flow message is refused): its error title and details,
    which name the parameter at fault; cut short, never the message text we sent."""
    try:
        error = response.json().get("error", {})
    except ValueError:
        return "unknown"
    details = (error.get("error_data") or {}).get("details") or ""
    reason = " / ".join(part for part in (str(error.get("error_user_title") or error.get("message") or ""),
                                          str(details)) if part)
    return reason[:300] or "unknown"


def _error_code(response: httpx.Response) -> str:
    try:
        return str(response.json().get("error", {}).get("code", "unknown"))
    except ValueError:
        return "unknown"
