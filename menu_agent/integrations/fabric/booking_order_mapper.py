"""Map validated chatbot state to the Fabric development-table shapes."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from ...domain.validation.billing_information import is_mobile, split_address
from ...domain.validation.customer_information import (
    validate_customer_email,
    validate_customer_name,
    validate_order_type,
)
from ...domain.validation.menu_order_items import validate_catalogue_record


class BookingMappingError(ValueError):
    """Validated chatbot state cannot be mapped safely."""


@dataclass(frozen=True)
class BookingOrderPayload:
    order: dict[str, Any]
    lines: list[dict[str, Any]]


def _address(state: Mapping[str, Any], kind: str) -> dict[str, Any]:
    """The billing or delivery address in the booking's parts, the full line with the
    postal code, and Singapore as the country (addresses are Singapore only)."""
    address, postal = state.get(f"{kind}_address"), state.get(f"{kind}_postal_code")
    parts = split_address(address) if address else None
    return {
        f"{kind}_address": ", ".join(p for p in (address, f"Singapore {postal}" if postal else "") if p) or None,
        f"{kind}_block_no": parts.block_no if parts else None,
        f"{kind}_building_name": parts.building if parts else None,
        f"{kind}_floor_no": parts.floor if parts else None,
        f"{kind}_unit_no": parts.unit if parts else None,
        f"{kind}_postal_code": postal,
        f"{kind}_country": "Singapore" if address else None,
    }


def _billing(state: Mapping[str, Any]) -> dict[str, Any]:
    """the billing address, and the phone in the mobile or the phone column."""
    phone = state.get("billing_phone")
    return {"billing_phone": None if is_mobile(phone) else phone, "billing_mobile": phone if is_mobile(phone) else None,
            **_address(state, "billing")}


def _required(state: dict[str, Any], key: str) -> Any:
    value = state.get(key)
    if value is None or (isinstance(value, str) and not value.strip()):
        raise BookingMappingError(f"Required validated field is missing: {key}")
    return value


def _catalogue_line(
    state: dict[str, Any], record: dict[str, Any], line_no: int, line_type: str
) -> dict[str, Any]:
    expected_domain = "PACKAGE_DISH" if line_type == "DISH" else "PACKAGE_ADDON"
    validation = validate_catalogue_record(record, expected_domain)
    if not validation.valid:
        raise BookingMappingError(validation.message)
    return {
        "line_no": line_no,
        "line_type": line_type,
        "menu_group_id": state.get("menu_group"),
        "menu_id": state.get("menu"),
        "item_id": record.get("reference_code"),
        "erp_item_id": record.get("external_id"),
        "description": record.get("source_label") or record.get("reference_label"),  # the original name
        # Dishes: no quantity of their own (zero; the local writer uses the guests). Add-ons: the number of
        # items the customer chose.
        "quantity": Decimal(str(record.get("quantity") or 0)) if line_type == "ADDON" else Decimal("0.00"),
        "uom": record.get("uom"),
        "unit_price": None,
        "discount_amount": None,
        "gst_amount": None,
        "line_total": None,
        "confidence": None,
        "source_type": "",
        "system_generated": None,
        "rule_id": None,
        "active_flag": True,
        "retention_expiry_date": None,
        "menu_note": None,
    }


def map_validated_state(session_id: str, state: dict[str, Any]) -> BookingOrderPayload:
    """Build order and line payloads without performing database I/O."""
    order_type = validate_order_type(str(_required(state, "order_type")))
    customer_name = validate_customer_name(str(_required(state, "customer_name")))
    customer_email = validate_customer_email(str(_required(state, "customer_email")))
    if not order_type.valid:
        raise BookingMappingError(order_type.message)
    if not customer_name.valid:
        raise BookingMappingError(customer_name.message)
    if not customer_email.valid:
        raise BookingMappingError(customer_email.message)

    order = {
        "correlation_id": session_id[:500],
        "order_version": 0,
        "source_order_no": None,
        "source_channel": "",
        "order_type": order_type.value,
        "status": "",
        "overall_confidence": Decimal("0.00"),
        "validation_status": "",
        "assigned_to": None,
        "last_validation_run_id": None,
        "last_validation_at": None,
        "erp_customer_id": None,
        "contact_type": state.get("contact_type"),
        "company_group": None,
        "company_group_type": None,
        "prefix_method": None,
        "customer_name": customer_name.value,
        "billing_attention": state.get("billing_attention"),
        "customer_email": customer_email.value,
        **_billing(state),
        "customer_source_code": None,
        "occasion_code": state.get("occasion"),
        "event_date": state.get("event_date"),
        "delivery_date": state.get("delivery_date"),
        "delivery_time_from": state.get("delivery_time_from"),
        "delivery_time_to": None,
        "eating_time": state.get("eating_time"),
        "delivery_type": state.get("delivery_type"),
        "pax": state.get("packs_count"),
        "delivery_attention": state.get("delivery_attention"),
        "delivery_phone": state.get("delivery_phone"),
        **_address(state, "delivery"),
        "lift_available": state.get("lift_available"),
        "lift_landing": None,
        "parking_available": state.get("parking_available"),
        "setup_required": state.get("setup_required"),
        "special_instruction": state.get("special_instruction"),
        "po_no": None,
        "reference_no": None,
        "promo_code": None,
        "pay_type": None,
        "pay_reference": None,
        "payment_transaction_ref": None,
        "subtotal": Decimal("0.00"),
        "delivery_charge": Decimal("0.00"),
        "extra_delivery_charge": Decimal("0.00"),
        "discount_amount": None,
        "gst_amount": None,
        "amount_paid": Decimal("0.00"),
        "grand_total": Decimal("0.00"),
        "currency_code": "",
        "row_version_no": 0,
        "updated_by": "",
        "completed_at": None,
        "retention_expiry_date": None,
        "archive_status": "",
        "archived_at": None,
    }

    lines: list[dict[str, Any]] = []
    line_no = 1
    for record in state.get("dishes", []):
        lines.append(_catalogue_line(state, record, line_no, "DISH"))
        line_no += 1
    for record in state.get("addons", []):
        lines.append(_catalogue_line(state, record, line_no, "ADDON"))
        line_no += 1
    return BookingOrderPayload(order=order, lines=lines)
