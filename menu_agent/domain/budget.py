"""Budget per guest (recommendation).

The understanding model reads the customer's words ("around $20", "20 to 25 per head",
"not more than 15") and proposes the amount as digits: one amount ``"20"`` or a range
``"20-25"`` (SGD per guest). This Pydantic model only validates that value; it does not
interpret customer text.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

MAX_PER_GUEST = 1000.0  # SGD; anything above is a typo or a total, so the customer is asked again


class Budget(BaseModel):
    """SGD per guest: ``low == high`` for one amount, ``low < high`` for a range."""

    model_config = ConfigDict(frozen=True)

    low: float = Field(ge=0, le=MAX_PER_GUEST)
    high: float = Field(gt=0, le=MAX_PER_GUEST)

    @model_validator(mode="after")
    def _ordered(self) -> Budget:
        if self.low > self.high:
            raise ValueError("the lower amount is above the higher one")
        return self

    @classmethod
    def from_value(cls, value: str) -> Budget:
        """``"20"``, ``"$20"``, ``"20.50"`` or ``"20-25"`` (the model's value or a form entry)."""
        parts = [part.strip().lstrip("$").strip() for part in str(value).split("-")]
        if len(parts) == 1:
            parts *= 2
        if len(parts) != 2:
            raise ValueError("one amount or one range")
        return cls(low=parts[0], high=parts[1])

    @property
    def value(self) -> str:
        """Canonical stored value: ``"20"`` or ``"20-25"``."""
        low, high = _amount(self.low), _amount(self.high)
        return low if low == high else f"{low}-{high}"

    def __str__(self) -> str:
        low, high = _amount(self.low), _amount(self.high)
        if low == high:
            return f"${low} per guest"
        return f"up to ${high} per guest" if self.low == 0 else f"${low} to ${high} per guest"


def _amount(number: float) -> str:
    return f"{number:g}" if number == int(number) else f"{number:.2f}"


def dollars(number: float) -> str:
    """A price as shown: "$16" for a whole amount, "$4.50" otherwise ("$4.5" was shown)."""
    return f"${_amount(float(number))}"


def parse_budget(value: str) -> Budget | None:
    try:
        return Budget.from_value(value)
    except (ValidationError, ValueError):
        return None


def show_budget(value: object) -> str:
    budget = parse_budget(str(value))
    return str(budget) if budget else str(value)
