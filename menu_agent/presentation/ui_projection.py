"""Browser projection of the order state (graph path).

Only the keys the order screens read are returned, with catalogue records reduced to code and label (no raw
prices, external ids, recommendation internals or draft ids).

for the web order UI's draft panel, finished display values are added: the billing
and delivery address in parts, whether each phone is a mobile, the menu's facts, and the price estimate (the
lines, subtotal, GST and total the review already shows). Derived values only: never raw catalogue records.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ..domain import pricing
from ..domain import recommendation as recs
from ..domain.validation.billing_information import is_mobile, split_address
from .ui_blocks import display_name

UI_SCALAR_FIELDS: tuple[str, ...] = (
    "stage",
    "order_type", "contact_type", "customer_name", "customer_email",
    "occasion", "event_date", "packs_count", "eating_time", "budget_per_pax",
    "billing_attention", "billing_phone", "billing_address", "billing_postal_code",
    "delivery_date", "delivery_time_from", "delivery_type", "delivery_address",
    "delivery_postal_code", "delivery_attention", "delivery_phone",
    "lift_available", "parking_available", "setup_required", "special_instruction",
    "menu_group", "menu", "order_status", "fabric_order_id",
    "catalogue_reconfirmation_required",
)
UI_LIST_FIELDS: tuple[str, ...] = ("skipped_fields", "missing_fields", "addon_review_requests")


def _record(record: Any) -> dict[str, Any] | None:
    if not isinstance(record, dict):
        return None
    return {
        "reference_code": record.get("reference_code"),
        "reference_label": record.get("reference_label"),
    }


def ui_projection(state: dict[str, Any]) -> dict[str, Any]:
    projected: dict[str, Any] = {field: state.get(field) for field in UI_SCALAR_FIELDS}
    for field in UI_LIST_FIELDS:
        projected[field] = list(state.get(field) or [])
    projected["menu_group_record"] = _record(state.get("menu_group_record"))
    projected["menu_record"] = _record(state.get("menu_record"))
    projected["dishes"] = [r for r in (_record(d) for d in state.get("dishes") or []) if r]
    projected["catalogue_stage"] = state.get("stage")
    for kind in ("billing", "delivery"):
        projected[f"{kind}_address_parts"] = _address_parts(state.get(f"{kind}_address"))
        projected[f"{kind}_phone_is_mobile"] = is_mobile(state.get(f"{kind}_phone")) if state.get(f"{kind}_phone") \
            else None
    projected["menu_facts"] = _menu_facts(state.get("menu_record"))
    projected["estimate"] = _estimate(state)
    return projected


def _address_parts(line: Any) -> dict[str, str] | None:
    """a saved address ("24A Senoko South Road, Asia Square Tower 1, #08-33") in the booking's parts."""
    if not line:
        return None
    parts = split_address(str(line))
    return {"block": parts.block_no or "", "street": parts.street or "", "building": parts.building or "",
            "floor": parts.floor or "", "unit": parts.unit or "", "country": "Singapore"}


def _menu_facts(menu: Any) -> dict[str, Any] | None:
    """the chosen menu as shown: name, number of dishes it takes, price per guest, minimum guests."""
    if not isinstance(menu, Mapping) or not menu:
        return None
    return {"name": display_name(str(menu.get("reference_label") or "")), "items": recs.item_count(menu),
            "per_guest_price": recs.price(menu), "min_guests": recs.min_pax(menu)}


def _estimate(state: Mapping[str, Any]) -> dict[str, Any] | None:
    """the review's price estimate as numbers (``domain/pricing.py``); None until a menu and the guest
    count are known. The delivery fee is set by the booking team, so it is not known here (None, not 0)."""
    found = pricing.estimate(state)
    if found is None:
        return None
    priced = {(line.kind, line.code): line for line in found.lines}
    menu = state.get("menu_record") or {}
    # every line the panel lists: the menu (priced or "on request"), each chosen dish under it (an amount only for
    # a premium dish), then the add-ons; amounts and totals are the estimate's own
    lines = [_line("MENU", str(menu.get("reference_code") or ""), display_name(str(menu.get("reference_label") or "")),
                   found.guests, priced.get(("MENU", str(menu.get("reference_code") or ""))))]
    for dish in state.get("dishes") or []:
        if isinstance(dish, Mapping):
            code = str(dish.get("reference_code") or "")
            lines.append(_line("DISH", code, str(dish.get("reference_label") or ""), found.guests,
                               priced.get(("DISH", code)), on_request=False))
    lines += [_line("ADDON", line.code, line.label, line.quantity, line) for line in found.addon_lines]
    lines += [{"type": "ADDON", "code": "", "name": name, "qty": None, "unit": None, "total": None, "detail": "",
               "on_request": True} for name in found.unpriced_addons]
    return {"guests": found.guests, "lines": lines,
            "menu_priced": found.menu_priced, "on_request": list(found.unpriced_addons),
            "subtotal": float(found.subtotal), "gst_percent": pricing.gst_percent(), "gst_amount": float(found.gst),
            # the menu's delivery fee for a delivery (0: the team decides); None for self-collection
            "delivery_charge": None if found.delivery_fee is None else float(found.delivery_fee),
            "no_lift_surcharge": float(found.no_lift_surcharge),
            "total": float(found.total)}


def _line(kind: str, code: str, name: str, qty: int | None, priced: pricing.Line | None, *,
          on_request: bool = True) -> dict[str, Any]:
    """One panel line; without a price it is "price on request" (a dish included in the menu is not)."""
    return {"type": kind, "code": code, "name": name, "qty": qty,
            "unit": float(priced.unit_price) if priced else None, "total": float(priced.total) if priced else None,
            "detail": priced.detail if priced else "", "on_request": priced is None and on_request}
