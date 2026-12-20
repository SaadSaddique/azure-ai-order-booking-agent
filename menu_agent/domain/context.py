"""Minimal context the understanding model may see (data minimization).

* Validated values are included, except personal contact fields, which are
  reduced to ``"[provided]"``.
* History: at most ``MAX_HISTORY_TURNS`` customer/assistant pairs, PII-redacted,
  each text truncated.
* The current date and timezone are explicit, so relative dates can be
  *proposed*; Python decides whether to apply them (see understanding.py).
* Catalogue context is the list of approved labels for the current stage only.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field

from .field_specs import FIELD_BY_NAME, INTAKE_STAGES, question_for
from .policies import next_missing_field
from .understanding import BOOLEAN_FIELDS, ENUM_VALUES

MAX_HISTORY_TURNS = 4
MAX_HISTORY_TEXT = 300
DEFAULT_TIMEZONE = "Asia/Singapore"  # provisional
PERSONAL_FIELDS = frozenset(
    {"customer_name", "customer_email", "billing_attention", "billing_phone", "billing_address",
     "billing_postal_code", "delivery_address",
     "delivery_attention", "delivery_phone", "delivery_postal_code"}
)
ALLOWED_INTENTS = (
    "provide_information", "ask_question", "select_catalogue", "correct_order",
    "confirm_order", "smalltalk", "out_of_scope", "unclear",
)

_EMAIL = re.compile(r"[^\s@]+@[^\s@]+\.[^\s@]+")
# 8+ digits with optional separators; ISO/dd-mm-yyyy dates and times are not phone numbers.
_PHONE = re.compile(r"(?<![\d-])(?!\d{4}-\d{2}-\d{2})(?!\d{1,2}[/-]\d{1,2}[/-]\d{2,4})\+?\d(?:[ ()-]?\d){7,}(?![\d-])")
# A standalone 6-digit number; digits inside a code such as order number "MA-261208-7KQ4" are kept (#34).
_POSTAL = re.compile(r"(?<![\w-])\d{6}(?![\w-])")


# numbers we never need for a catering order. NRIC/FIN by its form (a customer ID is
# "SC…", so it never matches); a card number is 13-19 digits that pass the Luhn check; passport and bank or card
# account numbers only when the message names them (a bare 9-12 digit number may be a phone).
_NRIC = re.compile(r"\b[STFGM]\d{7}[A-Z]\b", re.IGNORECASE)
_CARD = re.compile(r"(?<![\d-])\d(?:[ -]?\d){12,18}(?![\d-])")
_NAMED_NUMBER = re.compile(
    r"\b(?:passport|bank\s*(?:account|acc|a/c)|account\s*(?:no|number|#)|a/c|iban|cvv|cvc|security\s+code)\b"
    r"[^A-Za-z0-9]{0,12}(?:(?:no|number|is|:)\W{0,3})*([A-Z]{0,2}\d[\d -]{4,}\d)", re.IGNORECASE)
MAX_MESSAGE_CHARS = 2000  # a longer message is not read (pasted documents, abuse)
_DATA_REQUEST = re.compile(
    r"\b(?:delete|remove|erase|access|see|view|download|export)\b[\w\s,']{0,25}?\b(?:my\s+(?:personal\s+)?"
    r"(?:data|information|info)|personal\s+(?:data|information))\b|\bpdpa\b|\bwithdraw\s+(?:my\s+)?consent\b",
    re.IGNORECASE)


def _luhn(digits: str) -> bool:
    total = 0
    for index, char in enumerate(reversed(digits)):
        value = int(char) * (2 if index % 2 else 1)
        total += value - 9 if value > 9 else value
    return total % 10 == 0


def _cards(text: str) -> list[str]:
    return [m.group(0) for m in _CARD.finditer(text) if _luhn(re.sub(r"\D", "", m.group(0)))]


def sensitive_numbers(text: str) -> bool:
    """NRIC/FIN, card, passport or bank account numbers in a customer message."""
    return bool(_NRIC.search(text) or _cards(text) or _NAMED_NUMBER.search(text))


def mask_sensitive(text: str) -> str:
    text = _NRIC.sub("[id number]", text)
    for card in _cards(text):
        text = text.replace(card, "[card number]")
    return _NAMED_NUMBER.sub(lambda m: m.group(0).replace(m.group(1), "[number]"), text)


def is_data_request(text: str) -> bool:
    """the customer asks to see, delete or stop the use of their personal data."""
    return bool(_DATA_REQUEST.search(text))


def redact(text: str) -> str:
    text = mask_sensitive(text)  # before the phone rule, so a card number is not kept as "[phone]"
    text = _EMAIL.sub("[email]", text)
    text = _PHONE.sub("[phone]", text)
    return _POSTAL.sub("[postal]", text)


class HistoryTurn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: str
    text: str


class ContextProjection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    today: str
    timezone: str
    stage: str
    pending_field: str | None
    pending_question: str | None
    validated_fields: dict[str, Any]
    missing_fields: list[str]
    skipped_fields: list[str]
    allowed_fields: list[str]
    allowed_intents: list[str]
    field_options: dict[str, list[str]] = Field(default_factory=dict)
    catalogue_options: list[str] = Field(default_factory=list)
    selected_dishes: list[str] = Field(default_factory=list)
    suggested_dishes: list[str] = Field(default_factory=list)  # shown as suggestions, not selected
    # the add-ons that can be chosen (at the add-on step and the review), and those chosen
    addon_options: list[str] = Field(default_factory=list)
    selected_addons: list[dict[str, Any]] = Field(default_factory=list)  # {"label": …, "quantity": …}
    pending_confirmation: dict[str, Any] | None = None  # e.g. {"field": "event_date", "value": ""}
    history: list[HistoryTurn] = Field(default_factory=list)
    # facts for customer_request (never the ID itself)
    customer: dict[str, Any] = Field(default_factory=dict)

    def to_prompt_json(self) -> str:
        return (
            json.dumps(self.model_dump(), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            .replace("<", "\\u003c")
            .replace(">", "\\u003e")
        )


def current_timezone() -> str:
    return os.getenv("MENU_AGENT_TIMEZONE", DEFAULT_TIMEZONE)


def build_context_projection(
    order: dict[str, Any],
    *,
    now: datetime | None = None,
    catalogue_options: list[str] | None = None,
    suggested: list[str] | None = None,
    addon_options: list[str] | None = None,
) -> ContextProjection:
    timezone = current_timezone()
    today = (now or datetime.now(ZoneInfo(timezone))).date().isoformat()
    stage = order.get("stage") or "order_type"
    validated = {}
    for name in INTAKE_STAGES:
        value = order.get(name)
        if value in (None, ""):
            continue
        validated[name] = "[provided]" if name in PERSONAL_FIELDS else value
    missing: list[str] = []
    probe = dict(order)
    while (name := next_missing_field(probe)) is not None and len(missing) < len(INTAKE_STAGES):
        missing.append(name)
        probe[name] = "x"
    pending = stage if stage in FIELD_BY_NAME else None
    history = [
        HistoryTurn(role=str(turn.get("role")), text=redact(str(turn.get("text", "")))[:MAX_HISTORY_TEXT])
        for turn in (order.get("recent_turns") or [])[-2 * MAX_HISTORY_TURNS:]
    ]
    return ContextProjection(
        today=today,
        timezone=timezone,
        stage=stage,
        pending_field=pending,
        pending_question=question_for(pending, order) if pending else None,
        validated_fields=validated,
        missing_fields=missing,
        skipped_fields=list(order.get("skipped_fields") or []),
        allowed_fields=list(INTAKE_STAGES),
        allowed_intents=list(ALLOWED_INTENTS),
        field_options={**ENUM_VALUES, **{name: ["yes", "no"] for name in BOOLEAN_FIELDS}},
        catalogue_options=list(catalogue_options or []),
        selected_dishes=[str(d.get("reference_label")) for d in order.get("dishes") or [] if isinstance(d, dict)],
        suggested_dishes=list(suggested or []),
        addon_options=list(addon_options or []),
        selected_addons=[{"label": str(a.get("reference_label")), "quantity": a.get("quantity")}
                         for a in order.get("addons") or [] if isinstance(a, dict)],
        pending_confirmation=_pending_for_model(order.get("pending_confirmation")),
        history=history,
        customer={"resume_offered": bool(order.get("customer_resume_pending")),
                  "order_confirmed": order.get("order_status") == "CONFIRMED",
                  # the numbered order titles last shown (never session IDs or contact details)
                  "orders_shown": [f"{n}. {o.get('title')}" for n, o in
                                   enumerate(order.get("customer_orders_shown") or [], 1) if isinstance(o, dict)]},
    )


def _pending_for_model(pending: Any) -> dict[str, Any] | None:
    """Only the field and the proposed value (never personal fields)."""
    if not isinstance(pending, dict) or pending.get("field") in PERSONAL_FIELDS:
        return None
    return {"field": pending.get("field"), "value": pending.get("value")}


def append_history(order: dict[str, Any], customer: str, assistant: str) -> None:
    turns = list(order.get("recent_turns") or [])
    turns.append({"role": "customer", "text": redact(customer)[:MAX_HISTORY_TEXT]})
    turns.append({"role": "assistant", "text": redact(assistant)[:MAX_HISTORY_TEXT]})
    order["recent_turns"] = turns[-2 * MAX_HISTORY_TURNS:]
