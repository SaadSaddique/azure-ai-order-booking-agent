"""The hand-off email: a branded "the business Menu Agent" HTML email the booking system reads.

The booking system reads the body with Document Intelligence / an LLM, so the layout stays simple: one column,
plain tables, no buttons, no images, no scripts. Every value sits in a row as ``Label:`` + value, with the same
sections and labels in the same order for every order (``-`` for an empty value), between the START and END
lines. Prices come from the Menu Agent's own estimate (``domain.pricing``); nothing is calculated here.
Inline styles and tables only, so Outlook shows it the same everywhere.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, datetime
from decimal import Decimal
from html import escape
from html.parser import HTMLParser
from typing import Any
from zoneinfo import ZoneInfo

from menu_agent.domain import pricing
from menu_agent.domain.catalogue import label
from menu_agent.presentation.ui_blocks import display_name

SINGAPORE = ZoneInfo("Asia/Singapore")
BRAND = "SELECT Menu Agent"
START = "MENU AGENT ORDER DRAFT"
END = "END OF ORDER DRAFT"
EMPTY = "-"
HEADER_NAME, HEADER_VALUE = "X-Menu-Agent", "order-draft"   # custom email header: filter on this, not the subject
CATEGORY = "Menu Agent"                                       # Outlook category on the email

# colours (one accent; grey labels; badges)
INK, MUTED, LINE, PAPER, ACCENT, ACCENT_SOFT = "#1f2933", "#6b7280", "#e5e7eb", "#ffffff", "#0f5e4f", "#e7f3ef"
AMBER, AMBER_SOFT, BLUE, BLUE_SOFT = "#8a5a00", "#fff4dc", "#1d4f91", "#e6effa"
FONT = "Segoe UI, Arial, Helvetica, sans-serif"


# ------------------------------------------------------------------------------------------------- values
def _text(value: Any) -> str:
    if value is None or value == "" or value == []:
        return EMPTY
    if isinstance(value, bool):
        return "Yes" if value else "No"
    return " ".join(str(value).split())  # one line, no stray spaces or line breaks


def _words(value: Any) -> str:
    """"SELF_COLLECT" -> "Self collect" (codes stored by the agent, shown as words)."""
    text = _text(value)
    return text if text == EMPTY else text.replace("_", " ").capitalize()


def _money(amount: Any) -> str:
    return f"SGD {pricing.cents(amount):,.2f}"


def _day(value: Any, pattern: str = "%a %d %b %Y") -> str:
    """"2026-12-25" -> "Fri 25 Dec 2026"; anything else unchanged."""
    try:
        return date.fromisoformat(str(value)).strftime(pattern)
    except ValueError:
        return _text(value)


def _name(record: Any) -> str:
    return display_name(label(record)) if isinstance(record, Mapping) and record else EMPTY


def _record(record: Any) -> str:
    if not isinstance(record, Mapping) or not record:
        return EMPTY
    return f"{_name(record)} ({record.get('reference_code')})"


def _sales_manager(state: Mapping[str, Any]) -> bool:
    """the order was placed by a Sales Manager signed in on the order UI ."""
    return bool(state.get("sales_manager_id"))


def _ordered_by(state: Mapping[str, Any]) -> str:
    """The signed-in Sales Manager's name (name only, no email), or "Customer"."""
    if not _sales_manager(state):
        return "Customer"
    return str(state.get("sales_manager_name") or "").strip() or "Sales Manager"


def subject(reference: str, state: Mapping[str, Any] | None = None) -> str:
    """``[MENU-AGENT] New order · Buffet · 20 guests · 25 Dec 2026`` (the facts that are known)."""
    state = state or {}
    facts = [f"[MENU-AGENT] New order {reference}"]
    if isinstance(state.get("menu_group_record"), Mapping) and state["menu_group_record"]:
        facts.append(_name(state["menu_group_record"]))
    if state.get("packs_count"):
        facts.append(f"{state['packs_count']} guests")
    if state.get("event_date"):
        facts.append(_day(state["event_date"], "%d %b %Y"))
    return " · ".join(facts)


# ------------------------------------------------------------------------------------------------- HTML pieces
def _badge(text: str, colour: str, background: str) -> str:
    return (f'<span style="display:inline-block;padding:1px 8px;margin-left:6px;border-radius:10px;'
            f'font-size:11px;font-weight:600;color:{colour};background:{background};">{escape(text)}</span>')


def _row(name: str, value: Any, *, strong: bool = False, raw: bool = False) -> str:
    shown = value if raw else escape(_text(value))
    weight = "700" if strong else "400"
    return (f'<tr><td style="padding:6px 12px 6px 0;width:38%;color:{MUTED};font-size:13px;vertical-align:top;">'
            f'{escape(name)}:</td><td style="padding:6px 0;color:{INK};font-size:14px;font-weight:{weight};'
            f'vertical-align:top;">{shown}</td></tr>')


def _section(title: str, rows: list[str]) -> str:
    return (f'<tr><td style="padding:22px 28px 0;">'
            f'<div style="font-size:12px;font-weight:700;letter-spacing:1px;color:{ACCENT};'
            f'border-bottom:2px solid {ACCENT_SOFT};padding-bottom:6px;margin-bottom:4px;">{escape(title)}</div>'
            f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
            f'style="border-collapse:collapse;">{"".join(rows)}</table></td></tr>')


def _list(title: str, items: list[str]) -> str:
    rows = items or [f'<tr><td style="padding:6px 0;color:{INK};font-size:14px;">{EMPTY}</td></tr>']
    return _section(title, rows)


def _item(text: str, note: str = "") -> str:
    return (f'<tr><td style="padding:6px 0;border-bottom:1px solid {LINE};color:{INK};font-size:14px;">'
            f'- {text}{note}</td></tr>')


# ------------------------------------------------------------------------------------------------- sections
def _summary(state: Mapping[str, Any], total: str) -> str:
    """The card at the top: the facts a person checks first."""
    menu = state.get("menu_record")
    facts = [("Customer", _text(state.get("customer_name"))), ("Event date", _day(state.get("event_date"))),
             ("Guests", _text(state.get("packs_count"))), ("Menu", _name(menu)),
             ("Fulfilment", _words(state.get("delivery_type"))), ("Estimated total", total)]
    cells = "".join(
        f'<td style="padding:10px 12px;width:33%;vertical-align:top;">'
        f'<div style="font-size:11px;color:{MUTED};letter-spacing:.5px;">{escape(name)}:</div>'
        f'<div style="font-size:15px;font-weight:700;color:{INK};padding-top:2px;">{escape(value)}</div></td>'
        + ("</tr><tr>" if index == 2 else "")
        for index, (name, value) in enumerate(facts))
    return (f'<tr><td style="padding:22px 28px 0;"><div style="font-size:12px;font-weight:700;letter-spacing:1px;'
            f'color:{ACCENT};padding-bottom:6px;">AT A GLANCE</div>'
            f'<table role="presentation" width="100%" cellpadding="0" '
            f'cellspacing="0" style="border-collapse:collapse;background:{ACCENT_SOFT};border-radius:8px;">'
            f'<tr>{cells}</tr></table></td></tr>')


def _dishes(state: Mapping[str, Any]) -> str:
    items = []
    for dish in state.get("dishes") or []:
        if not isinstance(dish, Mapping):
            continue
        extra = pricing.premium_charge(dish)
        note = _badge(f"Premium +{_money(extra)}/guest", AMBER, AMBER_SOFT) if extra else ""
        items.append(_item(f"{escape(_text(label(dish)))} ({escape(str(dish.get('reference_code')))})", note))
    return _list(f"DISHES ({len(items)})", items)


def _addons(state: Mapping[str, Any]) -> str:
    items = []
    for addon in state.get("addons") or []:
        if not isinstance(addon, Mapping) or pricing.addon_quantity(addon) <= 0:
            continue
        price = pricing.addon_price(addon)
        each = f"@ {_money(price)}" if price else "@ price on request"
        note = "" if price else _badge("Price on request", AMBER, AMBER_SOFT)
        text = (f"{escape(_text(label(addon)))} ({escape(str(addon.get('reference_code')))}) "
                f"x {pricing.addon_quantity(addon)} {escape(each)} [{escape(str(addon.get('parent_code')))}]")
        items.append(_item(text, note))
    return _list("ADD-ONS", items)


def _prices(state: Mapping[str, Any]) -> tuple[str, str]:
    """The price section and the estimated total (for the summary card)."""
    estimate = pricing.estimate(state)
    if estimate is None:
        return _section("PRICE ESTIMATE", [_row("Estimated total", "price on request", strong=True)]), \
            "Price on request"
    menu = estimate.menu_line
    rows = [_row("Menu total", _money(menu.total) if menu else "price on request"),
            _row("Premium dishes", _money(estimate.premium_total)),
            _row("Add-ons", _money(sum((line.total for line in estimate.addon_lines), Decimal(0)))),
            _row("Subtotal", _money(estimate.subtotal)),
            _row("Delivery fee", EMPTY if estimate.delivery_fee is None else (
                _money(estimate.delivery_fee) if estimate.delivery_fee else "$0.00 (to be decided by the booking team)")),
            _row("No lift at the venue", _money(estimate.no_lift_surcharge) if estimate.no_lift_surcharge else EMPTY),
            _row(f"GST ({pricing.gst_percent()})", _money(estimate.gst)),
            _row("Estimated total", _money(estimate.total), strong=True),
            _row("Items on request (not in total)", ", ".join(estimate.unpriced_addons) or EMPTY)]
    return _section("PRICE ESTIMATE", rows), _money(estimate.total)


def body(reference: str, state: Mapping[str, Any], confirmed_at: datetime | None = None) -> str:
    """The order draft as an HTML email body."""
    when = (confirmed_at or datetime.now(SINGAPORE)).astimezone(SINGAPORE)
    code = str(state.get("customer_code") or "")
    menu = state.get("menu_record") if isinstance(state.get("menu_record"), Mapping) else {}
    price = pricing.per_guest_price(menu) if menu else None
    prices, total = _prices(state)
    who = _badge("Sales Manager order", BLUE, BLUE_SOFT) if _sales_manager(state) else ""
    marker = f'<tr><td style="padding:{{pad}};font-size:11px;color:{MUTED};letter-spacing:1px;">{{text}}</td></tr>'
    sections = [
        marker.format(pad="14px 28px 0", text=START),
        _section("ORDER", [_row("Reference", reference, strong=True),
                           _row("Confirmed at", f"{when:%Y-%m-%d %H:%M} SGT"),
                           _row("Ordered by", escape(_ordered_by(state)) + who, raw=True),
                           _row("Sales Manager user ID", state.get("sales_manager_id")) if _sales_manager(state)
                           and not code else _row("Customer ID", code),
                           # a CSO handled the WhatsApp chat (the booking system's Live Chat)
                           *([_row("CSO (Live Chat)", state.get("cso_actor_id")),
                              _row("Confirmed by", "CSO" if state.get("confirmed_by") == "cso" else "Customer")]
                             if state.get("cso_involved") else [])]),
        _summary(state, total),
        _section("CUSTOMER", [_row("Name", state.get("customer_name")),
                              _row("Contact type", _words(state.get("contact_type"))),
                              _row("Email", state.get("customer_email"))]),
        _section("EVENT", [_row("Occasion", state.get("occasion")), _row("Event date", state.get("event_date")),
                           _row("Eating time", state.get("eating_time")), _row("Guests", state.get("packs_count")),
                           _row("Budget per guest", state.get("budget_per_pax"))]),
        _section("BILLING", [_row("Billing attention", state.get("billing_attention")),
                             _row("Billing phone", state.get("billing_phone")),
                             _row("Billing address", state.get("billing_address")),
                             _row("Billing postal code", state.get("billing_postal_code"))]),
        _section("FULFILMENT", [_row("Type", _words(state.get("delivery_type"))),
                                _row("Date", state.get("delivery_date")),
                                _row("Time", state.get("delivery_time_from")),
                                _row("Address", state.get("delivery_address")),
                                _row("Postal code", state.get("delivery_postal_code")),
                                _row("Attention", state.get("delivery_attention")),
                                _row("Phone", state.get("delivery_phone")),
                                _row("Lift", state.get("lift_available")),
                                _row("Instructions", state.get("special_instruction"))]),
        _section("MENU", [_row("Menu group", _record(state.get("menu_group_record"))),
                          _row("Menu", _record(menu)),
                          _row("Price per guest", _money(price) if price else "price on request")]),
        _dishes(state),
        _addons(state),
        prices,
        marker.format(pad="22px 28px 0", text=END),
    ]
    return f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>{escape(subject(reference, state))}</title></head>
<body style="margin:0;padding:0;background:#f3f4f6;">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#f3f4f6;">
<tr><td align="center" style="padding:24px 12px;">
<table role="presentation" width="640" cellpadding="0" cellspacing="0"
 style="width:640px;max-width:100%;background:{PAPER};border:1px solid {LINE};border-radius:10px;font-family:{FONT};">
<tr><td style="background:{ACCENT};padding:20px 28px;border-radius:10px 10px 0 0;">
<div style="font-size:12px;letter-spacing:2px;color:#cfe8e1;font-weight:700;">{escape(BRAND.upper())}</div>
<div style="font-size:20px;color:#ffffff;font-weight:700;padding-top:4px;">New confirmed order {escape(reference)}</div>
<div style="font-size:13px;color:#cfe8e1;padding-top:4px;">Confirmed {when:%a %d %b %Y, %H:%M} SGT</div>
</td></tr>
{"".join(sections)}
<tr><td style="padding:24px 28px;border-top:1px solid {LINE};font-size:12px;color:{MUTED};">
Sent automatically by {escape(BRAND)} when the order was confirmed. Please do not reply to this email.
</td></tr>
</table>
</td></tr></table>
</body></html>
"""


class _Text(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.lines: list[str] = []
        self.line: list[str] = []
        self.skip = False

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        self.skip = tag in {"title", "style"}

    def handle_endtag(self, tag: str) -> None:
        self.skip = False
        if tag in {"tr", "div"}:
            text = " ".join(" ".join(self.line).split())
            if text:
                self.lines.append(text)
            self.line = []

    def handle_data(self, data: str) -> None:
        if not self.skip and data.strip():
            self.line.append(data.strip())


def text_view(body_html: str) -> str:
    """The email as readable lines (``Label: value``), for the command line and checks."""
    if not body_html.lstrip().startswith("<"):
        return body_html  # a plain-text record from before
    parser = _Text()
    parser.feed(body_html)
    parser.close()
    return "\n".join(parser.lines)
