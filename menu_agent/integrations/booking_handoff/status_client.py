"""asks the booking system where an order stands, by its order number.

    POST {BOOKING_INTAKE_BASE_URL}/api/order-status
    Content-Type: application/json, X-Menu-Status-Key: {BOOKING_STATUS_API_KEY}
    {"source_order_no": "MA-261208-7KQ4"}

The key is the same secret as the booking system's ``MENU_AGENT_STATUS_KEY``, sent as a plain header value; it is
never logged. The answer has no customer data, only the workflow status. 404 (no such order there) is a normal
answer: ``NOT_FOUND``. Anything else that isn't a status (wrong key, rate limit, network) is ``None``: unknown,
and the order is shown without a status. A lookup happens only when a customer asks for their orders, so the
booking system's limit of 120 a minute is never near.
"""

from __future__ import annotations

import logging

import httpx

from .config import HandoffSettings

logger = logging.getLogger(__name__)

PATH = "/api/order-status"
KEY_HEADER = "X-Menu-Status-Key"
TIMEOUT = 4.0           # the customer is waiting for the list of their orders
NOT_FOUND = "NOT_FOUND"


class StatusClient:
    def __init__(self, settings: HandoffSettings, http: httpx.Client | None = None) -> None:
        self.settings = settings
        self.http = http or httpx.Client(timeout=TIMEOUT)

    @property
    def configured(self) -> bool:
        return bool(self.settings.intake_base_url and self.settings.status_api_key)

    @property
    def url(self) -> str:
        return self.settings.intake_base_url.rstrip("/") + PATH

    def status(self, order_no: str) -> str | None:
        """The order's workflow status (e.g. SUBMITTED), ``NOT_FOUND``, or None when it couldn't be read."""
        if not self.configured or not order_no:
            return None
        headers = {"Content-Type": "application/json", "Accept": "application/json",
                   KEY_HEADER: self.settings.status_api_key}
        try:
            response = self.http.post(self.url, json={"source_order_no": order_no}, headers=headers)
        except httpx.HTTPError as error:
            logger.warning("Order status lookup failed: %s", type(error).__name__)
            return None
        if response.status_code == 404:
            return NOT_FOUND
        if response.status_code != 200:
            logger.warning("Order status lookup failed: HTTP %s", response.status_code)
            return None
        try:
            status = response.json().get("status")
        except (ValueError, AttributeError):
            return None
        return str(status).strip().upper()[:40] if isinstance(status, str) and status.strip() else None
