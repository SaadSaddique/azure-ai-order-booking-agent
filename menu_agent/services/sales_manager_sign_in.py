"""the order UI's opening line signs a Sales Manager in again.

The booking system's Order Assistant  opens every conversation with one line for the signed-in
user, which the user does not see::

    I'm Jane Doe, a Sales Manager, and my work email is jane.doe@example.com.

 removed the chat sign-in, so this line was read as a customer message: its email filled the
customer's email (shown as answered, not editable) and nobody was a Sales Manager. Now, on the web only and only
before the order has started:

* a name and email on the approved list (``SALES_MANAGERS`` in ``.env``) sign the conversation in as that
  Sales Manager (private menus; name and email kept on the order as ``sales_manager_name`` / ``sales_manager_id``);
* any other name or email starts the order as a customer;
* either way, the line itself never fills the order.

The headers of (``X-Menu-Agent-Key``, ``X-User-Id``, ...) still come first: a request they verify is that
Sales Manager whatever the line says. No IDs are issued.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from typing import Any

SETTING = "SALES_MANAGERS"  # .env: "Name <email>; Name <email>"
OPENING_LINE = "opening_line"  # in the order state for one turn: "signed_in" or "customer"
SIGNED_IN_BY_LINE = "sales_manager_by_line"  # the conversation was signed in by the opening line

_OPENING = re.compile(
    r"^\s*I'?m\s+(?P<name>[^,]{1,120}),\s*a\s+(?:\S+\s+)?Sales\s+Manager,?\s+and\s+my\s+work\s+email\s+is\s+"
    r"(?P<email>[^\s@]+@[^\s@]+?)\.?\s*$",
    re.IGNORECASE,
)
_LISTED = re.compile(r"^\s*(.+?)\s*<\s*([^<>\s]+@[^<>\s]+)\s*>\s*$")


def _same(text: str) -> str:
    return " ".join(text.split()).casefold()


def approved(value: str | None = None) -> list[tuple[str, str]]:
    """The approved Sales Managers as (name, email); a malformed entry is left out."""
    raw = os.getenv(SETTING, "") if value is None else value
    found = (_LISTED.match(entry) for entry in raw.split(";"))
    return [(m.group(1).strip(), m.group(2).strip()) for m in found if m]


def opening_line(message: str) -> tuple[str, str] | None:
    """(name, email) when the message is the order UI's opening line, else None."""
    match = _OPENING.match(message or "")
    return (" ".join(match.group("name").split()), match.group("email")) if match else None


def listed(name: str, email: str, value: str | None = None) -> tuple[str, str] | None:
    """The approved entry with this name and email (any case), else None."""
    for listed_name, listed_email in approved(value):
        if _same(listed_name) == _same(name) and listed_email.casefold() == email.casefold():
            return listed_name, listed_email
    return None


def not_started(state: Mapping[str, Any]) -> bool:
    """Only the first turn of an order can carry the opening line."""
    return not state.get("order_type") and state.get("stage") in (None, "", "order_type")
