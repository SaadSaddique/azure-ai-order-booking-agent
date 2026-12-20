"""Request and response contracts for the address parsing API.

The shapes the booking system sees: one address string in, its parts out. A
part that is not in the text is null.
"""

from __future__ import annotations

from pydantic import BaseModel, Field

#: The longest address accepted, the same limit as ``validate_street_address``.
MAX_ADDRESS_LENGTH = 300


class ParseAddressRequest(BaseModel):
    """One address to split into its parts."""

    address: str = Field(
        ...,
        min_length=1,
        max_length=MAX_ADDRESS_LENGTH,
        description="The address as received, e.g. '12 Marina View, #08-33 Singapore 018960'.",
    )


class ParseAddressResponse(BaseModel):
    """The parts found in the address."""

    block_no: str | None = Field(default=None, description="Block or house number, e.g. '12' or '123A'.")
    street: str | None = None
    building: str | None = None
    floor: str | None = Field(default=None, description="At least two digits, e.g. '08'.")
    unit: str | None = None
    postal_code: str | None = Field(default=None, description="The 6-digit postal code, when the text has one.")
    line: str | None = Field(
        default=None,
        description="Block, street, building and unit as one line, without the postal code; "
                    "null when none of them was found.",
    )
