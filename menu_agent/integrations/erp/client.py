"""search existing ERP customers by name and/or email.

    POST {ERP_API_URI}/api/CustomerLookup
    Content-Type: application/json, apikey: {ERP_API_KEY}
    {"CustName": "<name>", "CustEmail": "<email>"}

ERP answers HTTP 200 even on failure, with ``{"Success": false, "Message": ...}``; ``Success`` (not
the HTTP status) decides the outcome. 200 + ``Success: true`` gives ``Data[]`` (customer rows).
``CustID`` is the key field — the id an order is attached to on a ERP ``TransactionEdit``. ERP
searches name and email only (phone is ignored), and a blank name AND blank email returns the whole
table, so a caller must always supply at least one term. The ``apikey`` and customer details are
never logged.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

import httpx

from .config import ErpSettings

logger = logging.getLogger(__name__)

PATH = "/api/CustomerLookup"
TIMEOUT = 10.0           # a CSO is waiting; the caller's hard cap. The email search is
                         # sub-second; the name search is slow on the ERP demo, so it is off by default.
KEY_HEADER = "apikey"
# The ERP row fields kept for the response's customer{} block (contact + address, minus the
# id/name/email/type surfaced at the top level). Order mirrors the ERP API documentation.
RECORD_FIELDS = (
    "CustAttention", "CustAddNos", "CustAddBlock", "CustAddFloor", "CustAddUnit", "CustAddBuilding",
    "CustAddStreet", "CustAddPostal", "CustAddCountry", "CustMobile", "CustTelephone", "CustFax",
)


class ErpUnavailable(RuntimeError):
    """ERP couldn't be asked (not configured, refused, unreachable, or a bad answer); the reason, never a secret."""


@dataclass(frozen=True)
class ErpCustomer:
    """One row from ``CustomerLookup``: the key fields, plus the contact/address block for the response."""

    cust_id: str
    cust_name: str
    cust_email: str
    contact_type: str          # the raw ERP value; mapped to PERSON/COMPANY in domain.customer_matching
    record: dict[str, str]     # the customer{} block (RECORD_FIELDS), strings only

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> ErpCustomer:
        def text(key: str) -> str:
            value = row.get(key)
            return "" if value is None else str(value)

        return cls(
            cust_id=text("CustID"),
            cust_name=text("CustName"),
            cust_email=text("CustEmail"),
            contact_type=text("ContactType"),
            record={name: text(name) for name in RECORD_FIELDS},
        )


class ErpCustomerLookupClient:
    def __init__(self, settings: ErpSettings, http: httpx.Client | None = None) -> None:
        self.settings = settings
        self.http = http or httpx.Client(timeout=TIMEOUT)

    @classmethod
    def from_env(cls, http: httpx.Client | None = None) -> ErpCustomerLookupClient | None:
        """The client when ``ERP_API_URI`` and ``ERP_API_KEY`` are both set; None otherwise."""
        settings = ErpSettings.from_env()
        return cls(settings, http) if settings.configured else None

    @property
    def url(self) -> str:
        return self.settings.base_url.rstrip("/") + PATH

    def lookup(self, name: str = "", email: str = "") -> list[ErpCustomer]:
        """Customers matching ``name`` and/or ``email``. ``ErpUnavailable`` when ERP couldn't be asked.

        At least one term must be non-empty (both blank returns the whole ERP table); callers guard this.
        """
        name, email = (name or "").strip(), (email or "").strip()
        if not name and not email:
            raise ErpUnavailable("no search term")  # defence: never fetch the whole table
        if not self.settings.configured:
            raise ErpUnavailable("not configured")
        body = {"CustName": name, "CustEmail": email}
        headers = {"Content-Type": "application/json", "Accept": "application/json",
                   KEY_HEADER: self.settings.api_key}
        try:
            response = self.http.post(self.url, json=body, headers=headers)
        except httpx.HTTPError as error:
            logger.warning("customer_lookup_failed category=%s", type(error).__name__)
            raise ErpUnavailable(type(error).__name__) from error
        if response.status_code != 200:
            logger.warning("customer_lookup_failed status=%s", response.status_code)
            raise ErpUnavailable(f"HTTP {response.status_code}")
        try:
            answer = response.json()
        except ValueError as error:
            raise ErpUnavailable("not JSON") from error
        # ERP returns 200 even on failure: Success decides, not the HTTP status.
        if not isinstance(answer, dict) or answer.get("Success") is not True:
            logger.warning("customer_lookup_rejected")  # Message may name the customer: never logged
            raise ErpUnavailable("ERP reported failure")
        data = answer.get("Data")
        return _rows(data)


def _rows(data: Any) -> list[ErpCustomer]:
    if data is None:
        return []
    if not isinstance(data, Iterable) or isinstance(data, (str, bytes, dict)):
        raise ErpUnavailable("Data is not a list")
    rows: list[ErpCustomer] = []
    for row in data:
        if isinstance(row, dict):
            rows.append(ErpCustomer.from_row(row))
    return rows
