"""Returning customers and resuming an unfinished order (deterministic, no model).

on WhatsApp the customer is found by their number (``by_number``): their orders,
"My orders" and continuing an unfinished order work from the number. No customer ID is issued, shown or asked for.
The tables are ``stg_menu_agent_customer`` and ``stg_menu_agent_session``
(``integrations.storage.sqlite_backend.SqliteCustomerSessionStore``); the feature is on only where that store is
wired (local SQLite mode).

the web is for Sales Managers, signed in on the order UI , and phone-only
calls are guests. Neither types a customer ID, and nobody signs in inside the chat.

``MENU_AGENT_IDENTITY_KEY`` is the secret used to hash WhatsApp numbers before they are stored. Keep
the same key when the data moves to Fabric, or stored hashes stop matching.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
from collections.abc import Mapping
from datetime import date
from typing import Any

from ..domain import validators
from ..domain.dependencies import unskip
from ..domain.field_specs import INTAKE_STAGES
from ..integrations.storage.sqlite_backend import session_summary

IDENTITY_KEY_SETTING = "MENU_AGENT_IDENTITY_KEY"

# Keys in the order state (kept in ``OrderDraft.extra``).
CUSTOMER_ID = "customer_id"
CUSTOMER_CODE = "customer_code"
# the Sales Manager signed in on the order UI , kept on the order for the
# hand-off email ("Ordered by") and the saved session. Set by the API facade from the trusted actor only.
SALES_MANAGER_ID, SALES_MANAGER_NAME = "sales_manager_id", "sales_manager_name"
# the work email of a Sales Manager signed in by the headers (their ID is the order UI's
# own user number), taken from the opening line; the booking system assigns the order by email
SALES_MANAGER_EMAIL = "sales_manager_email"
PENDING_RESUME = "customer_resume_pending"  # {"unfinished": [session IDs]} while "continue or new?" is asked
ORDERS_SHOWN = "customer_orders_shown"  # [{"session_id", "title", "confirmed", "reference"}], as numbered
START_ASKED = "start_asked"  # the WhatsApp welcome was shown (first message only)
# on WhatsApp "My orders" is a list of 8 orders (newest first), a "More orders" row for
# the next 8 and a "Start a new order" row. ORDERS_PAGE: how many newer orders come before the list shown (0, 8,
# 16 …). An order's row sends "Open order <n>" (its number in that list, never an ID).
ORDERS_PAGE = "customer_orders_page"
OPEN_ORDER = "Open order "
MORE_ORDERS = "More orders"
# a row sends "Open order <code>": 8 hex characters keyed from the order's session (never
# the ID itself), so a tap on an older list still opens that order. "Open order <n>" from lists sent before still
# works (its number in the last list shown).
_OPEN_ORDER = re.compile(rf"^{OPEN_ORDER.strip()} ([1-9]|[0-9a-f]{{8}})$", re.IGNORECASE)
_ROW_KEY = "menu-agent-order-row"  # used when MENU_AGENT_IDENTITY_KEY isn't set (local tests)
# the order's own key: the session it started in. It goes with the order when it is continued in another
# conversation or set aside by a switch, so its row's code always opens it (``order_key``).
ORDER_KEY = "order_key"
# tapping another unfinished order while one is in progress asks first; the order in progress stays saved
SWITCH_PENDING = "order_switch_pending"  # {"session_id", "title"}: the order to switch to
SWITCH_ORDER, STAY_ORDER = "Switch to that order", "Stay on this one"
_SWITCH = re.compile(r"^\s*(?:switch(?: to that(?: order)?| orders?)?|yes(?:,? switch)?|that one)\s*[.!]?\s*$",
                     re.IGNORECASE)
_STAY = re.compile(r"^\s*(?:stay(?: on this(?: one| order)?)?|no(?:,? stay)?|this one|keep (?:this|going))\s*[.!]?\s*$",
                   re.IGNORECASE)

_CONTINUE = re.compile(r"\b(?:continue|carry on|resume|go on|keep going|that one|the same|old one|"
                       r"previous|existing|unfinished)\b", re.IGNORECASE)
_NEW = re.compile(r"\b(?:new|fresh|another|start over|from scratch|scratch|restart|different)\b", re.IGNORECASE)
_YES = re.compile(r"^\s*(?:yes|yeah|yep|sure|ok|okay|please do)\b", re.IGNORECASE)
_NO = re.compile(r"^\s*(?:no|nope|nah)\b", re.IGNORECASE)
_NUMBER = re.compile(r"\b([1-9])\b")
DATE_FIELDS = ("event_date", "delivery_date")


def resume_choice(message: str) -> str | None:
    """"continue", "new", or None when the answer is unclear (both or neither)."""
    text = message or ""
    wants_new, wants_old = bool(_NEW.search(text)), bool(_CONTINUE.search(text))
    if wants_new != wants_old:  # a specific word decides: "yes, a new one" is new, "no, continue" continues
        return "new" if wants_new else "continue"
    if wants_new and wants_old:
        return None
    if _YES.search(text):  # the question is "shall we continue?"
        return "continue"
    if _NO.search(text):
        return "new"
    return None


def picked_number(message: str) -> int | None:
    """Model off only: the one order number in a short answer ("2", "number 3"), or None."""
    numbers = _NUMBER.findall(message or "")
    return int(numbers[0]) if len(numbers) == 1 else None


def clear_past_dates(draft: dict[str, Any], today: date | None = None) -> str | None:
    """A continued order whose event (or delivery) date has passed: clear those dates so they are asked
    again, and return the old event date (or the delivery date) for the reply; None when nothing passed."""
    today = today or validators.today()  # read at call time (the business date; tests fix it)
    passed = None
    for name in DATE_FIELDS:
        try:
            day = date.fromisoformat(str(draft.get(name)))
        except ValueError:
            continue
        if day < today:
            passed = passed or draft[name]
            draft[name] = None
    return passed


NEW_ORDER_BUTTON = "Start a new order"
MY_ORDERS_BUTTON = "My orders"
_BUTTON_REQUESTS = {NEW_ORDER_BUTTON.lower(): "start_new_order", MY_ORDERS_BUTTON.lower(): "list_my_orders"}


def button_request(message: str) -> str | None:
    """the "Start a new order" button means a new order, also when the model is off.
    "My orders" (a WhatsApp opening button) lists the orders the same way."""
    return _BUTTON_REQUESTS.get(" ".join(str(message).lower().split()))


def order_tap(message: str) -> tuple[str, int | str | None] | None:
    """a tapped row of the orders list: ("open", its code) or ("open", its number, from a list sent
    before), or ("more", None); None for anything else."""
    text = " ".join(str(message or "").split())
    if text.lower() == MORE_ORDERS.lower():
        return "more", None
    found = _OPEN_ORDER.match(text)
    if not found:
        return None
    key = found.group(1)
    return ("open", int(key)) if key.isdigit() and len(key) == 1 else ("open", key.lower())


def order_row_code(session_id: str, key: str | None = None) -> str:
    """the code an order's row sends (keyed hash of its session; the same after a restart)."""
    secret = key or identity_key() or _ROW_KEY
    return hmac.new(secret.encode("utf-8"), f"order-row:{session_id}".encode(), hashlib.sha256).hexdigest()[:8]


def order_key(session_id: str, state: Mapping[str, Any]) -> str:
    """the order's key (the session it started in), as its row's code is made from it."""
    return str(state.get(ORDER_KEY) or session_id)


def switch_answer(message: str) -> str | None:
    """"switch" or "stay" for "Switch to that order?", or None for anything else."""
    text = " ".join(str(message or "").split())
    if text.lower() == SWITCH_ORDER.lower() or _SWITCH.match(text):
        return "switch"
    if text.lower() == STAY_ORDER.lower() or _STAY.match(text):
        return "stay"
    return None


def on_whatsapp(channel: Mapping[str, Any] | None) -> bool:
    """WhatsApp is for customers only, so its opening asks new or existing at once."""
    return (channel or {}).get("channel") == "WHATSAPP"


def by_number(channel: Mapping[str, Any] | None) -> bool:
    """a WhatsApp turn whose number (hashed) identifies the customer. Meta signs the
    webhook, so the number is the customer's. Phone-only calls are not: caller ID can be faked, so a call is linked
    to the chat only with the "Yes, it's me" tap on WhatsApp."""
    channel = channel or {}
    return channel.get("channel") == "WHATSAPP" and bool(channel.get("channel_user_hash"))


def identity_key() -> str | None:
    key = os.getenv(IDENTITY_KEY_SETTING, "").strip()
    return key or None


def channel_user_hash(value: str, key: str | None = None) -> str | None:
    """Keyed hash of a WhatsApp number (digits only), or None when no key is set."""
    secret = key or identity_key()
    if not secret:
        return None
    digits = "".join(ch for ch in str(value) if ch.isdigit())
    return hmac.new(secret.encode("utf-8"), digits.encode("utf-8"), hashlib.sha256).hexdigest()


def whatsapp_capability(session_id: str, key: str | None = None) -> str | None:
    """The session key for a WhatsApp conversation, derived from the secret (so it is never stored and
    is the same after a restart), or None when no key is set."""
    secret = key or identity_key()
    if not secret:
        return None
    return hmac.new(secret.encode("utf-8"), f"whatsapp-capability:{session_id}".encode(), hashlib.sha256).hexdigest()


def session_context(state: Mapping[str, Any], draft: Mapping[str, Any]) -> dict[str, Any]:
    """Who and where, for ``save_checkpoint``: channel, WhatsApp number hash, actor and customer."""
    channel = dict(state.get("channel") or {})
    actor = state.get("actor") or {}  # a Sales Manager is the verified actor from the order UI
    return {
        "channel": channel.get("channel") or "WEB",
        "channel_user_hash": channel.get("channel_user_hash"),
        "actor_role": str(actor.get("role") or "customer").upper(),
        "actor_id": actor.get("actor_id"),
        "customer_id": draft.get(CUSTOMER_ID),
    }


def resume_summary(saved_state: Mapping[str, Any]) -> str:
    return session_summary(dict(saved_state)) or "your order"


def carried_over(saved_state: Mapping[str, Any], current: Mapping[str, Any],
                 changes: list[tuple[str, Any, Any]] | None = None) -> dict[str, Any]:
    """The unfinished order, continued in this conversation: its details, with this conversation's
    customer link and history kept. details given here before the order was picked are added
    to it; a value that differs replaces the saved one and is listed in ``changes`` as (field, old, new)."""
    draft = dict(saved_state)
    for field in INTAKE_STAGES[1:]:  # not the order type: menu catering in both
        new = current.get(field)
        if new in (None, "", [], {}) or new == draft.get(field):
            continue
        if changes is not None and draft.get(field) not in (None, "", [], {}):
            changes.append((field, draft.get(field), new))
        draft[field] = new
        unskip(draft, field)
    if draft.get("occasion") != saved_state.get("occasion"):  # the new occasion's main kind goes with it
        if current.get("occasion_kind"):
            draft["occasion_kind"] = current["occasion_kind"]
        else:
            draft.pop("occasion_kind", None)
    if current.get("meal"):
        draft["meal"] = current["meal"]
    for key in (CUSTOMER_ID, CUSTOMER_CODE, "recent_turns"):
        if key in current:
            draft[key] = current[key]
    draft.pop(PENDING_RESUME, None)
    draft.pop(ORDERS_SHOWN, None)
    draft.pop(ORDERS_PAGE, None)
    draft.pop(SWITCH_PENDING, None)
    return draft
