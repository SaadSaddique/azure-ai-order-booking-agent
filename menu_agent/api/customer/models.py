"""Request and response contracts for the customer-lookup API.

The shapes the booking system sees: a name/email + contact type in, ranked existing ERP
customers out. Modelled on the menu-match callback envelope (``status`` / ``results`` / ``error``),
but synchronous — the caller waits on the response, there is no callback.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

#: Who the order is for; one of these two (ERP's raw ContactType is mapped to this in the service).
ContactType = Literal["PERSON", "COMPANY"]


class CustomerLookupRequest(BaseModel):
    """One lookup. At least one of ``name`` / ``email`` is required (enforced by the router → 422)."""

    name: str | None = Field(default=None, description="Customer name to search by; optional.")
    email: str | None = Field(default=None, description="Customer email to search by; optional.")
    contact_type: ContactType = Field(..., description="PERSON or COMPANY; non-matching rows are filtered out.")
    request_id: str | None = Field(default=None, description="Echoed back for log correlation only.")


class CustomerRecord(BaseModel):
    """The ERP contact + address block, so the caller can prefill the order without a second call."""

    CustAttention: str | None = None
    CustAddNos: str | None = None
    CustAddBlock: str | None = None
    CustAddFloor: str | None = None
    CustAddUnit: str | None = None
    CustAddBuilding: str | None = None
    CustAddStreet: str | None = None
    CustAddPostal: str | None = None
    CustAddCountry: str | None = None
    CustMobile: str | None = None
    CustTelephone: str | None = None
    CustFax: str | None = None


class CustomerMatchModel(BaseModel):
    """One ranked candidate. ``cust_id`` is the critical field (feeds ``billing.CustID`` on a ERP order)."""

    cust_id: str
    cust_name: str
    cust_email: str
    contact_type: str = Field(description="PERSON/COMPANY when mapped, else the raw ERP value.")
    confidence: int = Field(description="0-100; higher is a closer match.")
    matched_on: Literal["email", "name", "both"]
    customer: CustomerRecord


class CustomerLookupResponse(BaseModel):
    """The synchronous result: ranked matches, or an empty list with ``status`` no_match / error."""

    request_id: str | None = Field(default=None, description="Echoed if sent, else null.")
    status: Literal["matched", "no_match", "error"]
    message: str = Field(description="Short, non-sensitive.")
    results: list[CustomerMatchModel] = Field(default_factory=list)
    error: str | None = Field(default=None, description="A failure category when status is error.")
