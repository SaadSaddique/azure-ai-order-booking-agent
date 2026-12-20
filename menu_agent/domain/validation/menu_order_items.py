"""Validation for menu and order-line values mapped to the dev tables."""

from typing import Any

from . import ValidationResult, accepted, rejected


def validate_catalogue_record(record: dict[str, Any], expected_domain: str) -> ValidationResult:
    if str(record.get("reference_domain", "")).strip().upper() != expected_domain.upper():
        return rejected("That catalogue item is not valid for this selection.")
    if not record.get("reference_code") or len(str(record["reference_code"])) > 100:
        return rejected("The selected catalogue item has an invalid code.")
    if len(str(record.get("reference_label", ""))) > 500:
        return rejected("The selected catalogue item has an invalid label.")
    if str(record.get("active_flag", "")).strip().lower() not in {"true", "1", "yes", "active"}:
        return rejected("That catalogue item is not currently available.")
    return accepted(record)


