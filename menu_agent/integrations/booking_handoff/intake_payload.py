"""the confirmed order as the booking system's intake JSON.

The JSON keeps the shape of the booking system's own example (``POST /api/intake/full``): an ``intake`` block and
``orders`` with one menu line. A value we don't have is ``null``.

What the intake API requires (its 422 answers): ``overall_confidence`` (100: typed by the customer,
not read from an email); a line ``source_type`` from its list (``SYSTEM``; ``EMAIL`` is the other one accepted);
an ``item_id`` or a ``description`` for each add-on (the catalogue code and name).

 (the booking system's ``docs/intake-for-menu-agent.md``):

* ``intake.message_id`` is ``<session id>-<order number>``: unique per order, and the same on a resend (the JSON
  is recorded once), so the booking system answers a resend with its first answer instead of a second order.
  ``correlation_id`` is the session id; ``subject`` is the order number; ``received_at`` is Singapore time.
* Items go by catalogue code: ``menu_id``, ``menu_group_id``, ``orderItems[].item_id`` (the dishes, in place of
  the ``details`` names) and ``addonItems[].item_id``, so the booking system uses them as they are and runs no name
  search. The names stay next to the codes for people reading the order, except the group's: without a group code
  the booking system takes the group from the menu, whereas a group name would start a name search. Quantities and
  ``pax`` are numbers.
* ``customer_source_code``: ``sm_agent`` (a Sales Manager signed in), ``ai_callctr`` (a phone call) or
  ``wa_agent`` (WhatsApp); none for the web chat. A Sales Manager's email is also ``sender_email`` and
  ``assigned_to``, so the order is theirs; other orders go to the booking system's CSO rotation.

The order fields come from the booking mapper (``map_validated_state``: the booking system's column names, the
addresses split into block, floor and unit) and the prices from the Menu Agent's estimate (``domain.pricing``);
nothing is worked out twice. Names are the catalogue's (label 2, else label), never reformatted.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from menu_agent.domain import lead_time, pricing, seminar
from menu_agent.domain.order_number import SINGAPORE
from menu_agent.integrations.fabric.booking_order_mapper import map_validated_state

SOURCE_CHANNEL = "MENU_AGENT"
SOURCE_TYPE = "SYSTEM"   # the intake API's list: EMAIL, SYSTEM (MENU_AGENT is refused)
CONFIDENCE = 100
CURRENCY = "SGD"
# (booking system guide): a seminar package is one order of type SEMINAR, one menu line per part
SEMINAR_ORDER = "SEMINAR"
# customer_source_code by where the order was placed (the booking system's list)
SOURCE_SALES_MANAGER, SOURCE_PHONE, SOURCE_WHATSAPP = "sm_agent", "ai_callctr", "wa_agent"
_SOURCE_BY_CHANNEL = {"PHONE": SOURCE_PHONE, "WHATSAPP": SOURCE_WHATSAPP}

# The order fields, in the example's order. ``pax`` and the quantities are numbers, as in the Menu Agent guide.
ORDER_FIELDS = (
    "source_order_no", "order_type", "overall_confidence", "contact_type", "company_group", "company_group_type", "prefix_method",
    "customer_name", "billing_attention", "customer_email", "billing_phone", "billing_mobile", "billing_address",
    "billing_block_no", "billing_building_name", "billing_floor_no", "billing_unit_no", "billing_postal_code",
    "billing_country", "customer_source_code", "occasion_code", "event_date", "delivery_date",
    "delivery_time_from", "delivery_time_to", "eating_time", "delivery_type", "pax", "delivery_attention",
    "delivery_phone", "delivery_address", "delivery_block_no", "delivery_building_name", "delivery_floor_no",
    "delivery_unit_no", "delivery_postal_code", "delivery_country", "lift_available", "lift_landing",
    "parking_available", "setup_required", "special_instruction", "po_no", "reference_no", "promo_code",
    "pay_type", "pay_reference", "payment_transaction_ref", "subtotal", "delivery_charge",
    "extra_delivery_charge", "discount_amount", "gst_amount", "amount_paid", "grand_total", "currency_code",
)
LINE_FIELDS = ("detail_type", "menu_group_id", "menu_id", "menu_name", "quantity", "uom", "unit_price", "discount_amount", "gst_amount",
               "line_total", "source_type", "additional_fields", "orderItems", "addonItems")


def name(record: Any) -> str | None:
    """the catalogue's label 2 as it is (Chinese included), else its label."""
    if not isinstance(record, Mapping) or not record:
        return None
    for key in ("reference_label_2", "reference_label", "reference_code"):
        text = str(record.get(key) or "").strip()  # only the spaces around it are dropped
        if text:
            return text
    return None


def _amount(value: Decimal | None) -> float | None:
    return None if value is None else float(pricing.cents(value))


def _text(value: Any) -> str | None:
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    return str(value)


def _count(value: Any) -> int | None:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _when(confirmed_at: datetime | None) -> str:
    return (confirmed_at or datetime.now(UTC)).astimezone(SINGAPORE).isoformat(timespec="seconds")


def _addons(state: Mapping[str, Any], priced: Mapping[str, pricing.Line]) -> list[dict[str, Any]]:
    items = []
    for addon in state.get("addons") or []:
        if not isinstance(addon, Mapping) or pricing.addon_quantity(addon) <= 0:
            continue
        line = priced.get(str(addon.get("reference_code")))
        items.append({"item_id": _text(addon.get("reference_code")), "description": name(addon),
                      "quantity": pricing.addon_quantity(addon), "uom": _text(addon.get("uom")),
                      "unit_price": _amount(line.unit_price) if line else None,
                      "line_total": _amount(line.total) if line else None,
                      "group_code": _text(addon.get("parent_code"))})
    return items


def _menu_line(state: Mapping[str, Any], estimate: pricing.Estimate | None) -> dict[str, Any]:
    menu = state.get("menu_record") if isinstance(state.get("menu_record"), Mapping) else {}
    group = state.get("menu_group_record") if isinstance(state.get("menu_group_record"), Mapping) else {}
    lines = estimate.lines if estimate else ()
    menu_priced = next((line for line in lines if line.kind == "MENU"), None)
    premium = {line.code: line for line in lines if line.kind == "DISH"}
    addons = {line.code: line for line in lines if line.kind == "ADDON"}
    dishes = [dish for dish in state.get("dishes") or [] if isinstance(dish, Mapping)]
    extra = {
        "menu_group_code": _text(state.get("menu_group")), "menu_group_name": name(group),
        "menu_code": _text(state.get("menu")),
        "dishes": [{"name": name(dish), "code": _text(dish.get("reference_code")),
                    "premium_per_guest": _amount(premium[code].unit_price) if (code := str(dish.get("reference_code")))
                    in premium else None,
                    "premium_total": _amount(premium[code].total) if code in premium else None} for dish in dishes],
        "addons_price_on_request": list(estimate.unpriced_addons) if estimate else [],
    }
    return {
        "detail_type": "menu",
        "menu_group_id": _text(state.get("menu_group")),
        "menu_id": _text(state.get("menu")),
        "menu_name": name(menu),
        "quantity": _count(state.get("packs_count")),
        "uom": _text(menu.get("uom")),
        "unit_price": _amount(menu_priced.unit_price) if menu_priced else None,
        "discount_amount": None,
        "gst_amount": None,
        "line_total": _amount(menu_priced.total) if menu_priced else None,
        "source_type": SOURCE_TYPE,
        "additional_fields": json.dumps(extra, ensure_ascii=False),  # a JSON string, as in the example
        "orderItems": [{"item_id": _text(dish.get("reference_code")), "description": name(dish)}
                       for dish in dishes],
        "addonItems": _addons(state, addons),
    }


def _seminar_lines(state: Mapping[str, Any], estimate: pricing.Estimate | None) -> list[dict[str, Any]]:
    """a seminar package goes as one line per part (Morning Break, Lunch, ...), each with
    the part's own menu code, price and dishes; the lines add up to the package price. Add-ons go on the first."""
    package = state.get("menu_record") if isinstance(state.get("menu_record"), Mapping) else {}
    whole = _menu_line(state, estimate)
    guests = _count(state.get("packs_count"))
    by_part = seminar.split_by_part(d for d in state.get("dishes") or [] if isinstance(d, Mapping))
    lines = []
    for number, part in enumerate(seminar.parts(package)):
        price = pricing.money(part.get("price"))
        dishes = by_part.get(str(part["menu_id"]), [])
        extra = {**json.loads(whole["additional_fields"]), "seminar_package_code": _text(state.get("menu")),
                 "seminar_package_name": name(package), "seminar_part": part.get("name"),
                 "dishes": [d for d in json.loads(whole["additional_fields"])["dishes"]
                            if d["code"] in {str(x.get("reference_code")) for x in dishes}]}
        lines.append({
            **whole,
            "menu_id": _text(part.get("menu_id")),
            "menu_name": f"{name(package)} – {part.get('name')}",
            "unit_price": _amount(price) if price is not None and whole["unit_price"] is not None else None,
            "line_total": _amount(pricing.cents(price * guests)) if price is not None and guests
            and whole["line_total"] is not None else None,
            "additional_fields": json.dumps(extra, ensure_ascii=False),
            "orderItems": [{"item_id": _text(d.get("reference_code")), "description": name(d)} for d in dishes],
            "addonItems": whole["addonItems"] if number == 0 else [],
        })
    totals = [line["line_total"] for line in lines]
    if lines and whole["line_total"] is not None and None not in totals:
        # the parts' prices should add up to the package's; if the catalogue's don't, the last part takes the rest,
        # so the lines still add up to the order's subtotal
        lines[-1]["line_total"] = round(whole["line_total"] - sum(totals[:-1]), 2)
    return lines


def _order_extra(state: Mapping[str, Any]) -> dict[str, Any]:
    extra: dict[str, Any] = {"budget_per_pax": _text(state.get("budget_per_pax"))}
    if state.get("sales_manager_id"):  # the Sales Manager signed in on the order UI
        extra.update(ordered_by="SALES_MANAGER", sales_manager_id=str(state["sales_manager_id"]),
                     sales_manager_name=_text(state.get("sales_manager_name")))
    else:
        extra["ordered_by"] = "CUSTOMER"
    # our customer's stable code (the WA- code of, never shown to the
    # customer), so the booking system links the order to stg_menu_agent_customer without going through the session.
    # Left out when the order has no customer yet.
    code = _text(state.get("customer_code"))
    if code:
        extra["menu_agent_customer_code"] = code
    # a CSO handled the WhatsApp chat (the booking system's Live Chat), and who confirmed the order
    if state.get("cso_involved"):
        extra.update(cso_involved=True, cso_actor_id=_text(state.get("cso_actor_id")),
                     confirmed_by=_text(state.get("confirmed_by")) or "customer")
    return extra


def _sales_manager_email(state: Mapping[str, Any]) -> str | None:
    """The Sales Manager's work email: the opening line's when the headers signed them in, else their ID when
    it is an email (the opening line's sign-in). The booking system assigns the order to it."""
    for value in (_text(state.get("sales_manager_email")), _text(state.get("sales_manager_id"))):
        if value and "@" in value:
            return value.strip()
    return None


def source_code(state: Mapping[str, Any], channel: str | None) -> str | None:
    """where the order was placed, as the booking system's ``customer_source_code``."""
    if state.get("sales_manager_id"):
        return SOURCE_SALES_MANAGER
    return _SOURCE_BY_CHANNEL.get(str(channel or "").upper())


def build(reference: str, session_id: str | None, state: Mapping[str, Any],
          confirmed_at: datetime | None = None, channel: str | None = None) -> dict[str, Any]:
    """The intake JSON for one confirmed order. Raises ``BookingMappingError`` when the order can't be mapped.
    ``channel``: the conversation's channel (WHATSAPP, PHONE, WEB)."""
    draft = dict(state)
    lead_time.fill_time(draft)  # the rule's time, when the order didn't keep one
    mapped = map_validated_state(str(session_id or reference), draft).order
    estimate = pricing.estimate(draft)
    values = {
        **mapped,
        "source_order_no": reference,
        "overall_confidence": CONFIDENCE,
        "pax": _count(draft.get("packs_count")),
        "subtotal": _amount(estimate.subtotal) if estimate else None,
        # the menu's delivery fee for a delivery (0: the booking team decides it)
        "delivery_charge": _amount(estimate.delivery_fee or Decimal(0)) if estimate else 0.0,
        # the no-lift surcharge; the booking system charges GST on it and adds it to the total
        "extra_delivery_charge": _amount(estimate.no_lift_surcharge) if estimate else 0.0,
        "discount_amount": 0.0,
        "gst_amount": _amount(estimate.gst) if estimate else None,
        "amount_paid": 0.0,
        "grand_total": _amount(estimate.total) if estimate else None,
        "currency_code": CURRENCY,
        "customer_source_code": source_code(draft, channel),
    }
    # (was null): a collection time is the menu's rule or the customer's;
    # without either it is null and the booking system's team sets it
    order = {key: _text(values.get(key)) if isinstance(values.get(key), str) else values.get(key)
             for key in ORDER_FIELDS}
    sales_manager = _sales_manager_email(draft)
    order["assigned_to"] = sales_manager
    if seminar.is_package(draft.get("menu_record")):
        order["order_type"] = SEMINAR_ORDER  # the booking system holds it; ERP gets it from the team
    order["lines"] = (_seminar_lines(draft, estimate) if seminar.is_package(draft.get("menu_record"))
                      else [_menu_line(draft, estimate)])
    order["additional_fields"] = _order_extra(draft)
    conversation = str(session_id or reference)
    intake = {"source_channel": SOURCE_CHANNEL, "message_id": f"{conversation}-{reference}",
              "correlation_id": conversation, "sender_email": sales_manager, "subject": reference,
              "received_at": _when(confirmed_at), "attachments": [],
              "additional_fields": {"session_id": session_id}}
    return {"intake": intake, "orders": [order]}


def dumps(payload: Mapping[str, Any]) -> str:
    """The JSON text that is recorded and sent (UTF-8, Chinese kept as it is)."""
    return json.dumps(payload, ensure_ascii=False, indent=2, default=str)
