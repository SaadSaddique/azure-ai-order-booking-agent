"""Schema-aware validation modules for booking and catalogue data."""

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ValidationResult:
    """A safe validation result that never exposes database internals to users."""

    valid: bool
    value: Any = None
    message: str = ""


def accepted(value: Any) -> ValidationResult:
    return ValidationResult(True, value=value)


def rejected(message: str) -> ValidationResult:
    return ValidationResult(False, message=message)
