"""Transactional writer for validated Menu Agent booking drafts."""

from __future__ import annotations

from typing import Any

from .booking_order_mapper import BookingOrderPayload, map_validated_state
from .connection import FabricRepository

ORDER_COLUMNS = tuple(
    column
    for column in (
        "correlation_id", "order_version", "source_order_no", "source_channel",
        "order_type", "status", "overall_confidence", "validation_status",
        "assigned_to", "last_validation_run_id", "last_validation_at",
        "erp_customer_id", "contact_type", "company_group", "company_group_type",
        "prefix_method", "customer_name", "billing_attention", "customer_email",
        "billing_phone", "billing_mobile", "billing_address", "billing_block_no",
        "billing_building_name", "billing_floor_no", "billing_unit_no",
        "billing_postal_code", "billing_country", "customer_source_code",
        "occasion_code", "event_date", "delivery_date", "delivery_time_from",
        "delivery_time_to", "eating_time", "delivery_type", "pax",
        "delivery_attention", "delivery_phone", "delivery_address",
        "delivery_block_no", "delivery_building_name", "delivery_floor_no",
        "delivery_unit_no", "delivery_postal_code", "delivery_country",
        "lift_available", "lift_landing", "parking_available", "setup_required",
        "special_instruction", "po_no", "reference_no", "promo_code", "pay_type",
        "pay_reference", "payment_transaction_ref", "subtotal", "delivery_charge",
        "extra_delivery_charge", "discount_amount", "gst_amount", "amount_paid",
        "grand_total", "currency_code", "row_version_no", "updated_by",
        "completed_at", "retention_expiry_date", "archive_status", "archived_at",
    )
)
LINE_COLUMNS = tuple(
    column
    for column in (
        "order_id", "line_no", "line_type", "menu_group_id", "menu_id", "item_id",
        "erp_item_id", "description", "quantity", "uom", "unit_price",
        "discount_amount", "gst_amount", "line_total", "confidence", "source_type",
        "system_generated", "rule_id", "active_flag", "retention_expiry_date",
        "menu_note",
    )
)


def _insert_sql(table: str, columns: tuple[str, ...], *, output: str | None = None) -> str:
    names = ", ".join(f"[{column}]" for column in columns)
    placeholders = ", ".join("?" for _ in columns)
    output_clause = f" OUTPUT INSERTED.[{output}]" if output else ""
    return f"INSERT INTO [dbo].[{table}] ({names}){output_clause} VALUES ({placeholders})"


ORDER_INSERT_SQL = _insert_sql("dev_booking_order", ORDER_COLUMNS, output="order_id")
LINE_INSERT_SQL = _insert_sql("dev_booking_order_line", LINE_COLUMNS)


def persist_confirmed_order(
    session_id: str,
    state: dict[str, Any],
    repository: FabricRepository | None = None,
) -> int:
    """Insert one explicitly confirmed order and its lines atomically.

    The caller must enforce customer confirmation before calling this function.
    It never writes ``dev_erp_reference``.
    """
    payload: BookingOrderPayload = map_validated_state(session_id, state)
    repo = repository or FabricRepository()
    with repo.transaction() as connection:
        cursor = connection.cursor()
        cursor.execute(ORDER_INSERT_SQL, tuple(payload.order[column] for column in ORDER_COLUMNS))
        row = cursor.fetchone()
        if row is None:
            raise RuntimeError("Fabric order insert did not return an order identifier.")
        order_id = int(row[0])
        for line in payload.lines:
            values = {**line, "order_id": order_id}
            cursor.execute(LINE_INSERT_SQL, tuple(values[column] for column in LINE_COLUMNS))
    return order_id
