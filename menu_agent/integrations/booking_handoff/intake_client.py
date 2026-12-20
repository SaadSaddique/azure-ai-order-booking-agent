"""sends one confirmed order to the booking system's intake API.

    POST {BOOKING_INTAKE_BASE_URL}/api/intake/full
    Content-Type: application/json, Accept: application/json, X-Intake-Api-Key: {BOOKING_INTAKE_API_KEY}

Any 2xx is accepted. 429, 5xx and network errors are worth another try; other answers are not. The key is never
logged or put in an error, and an error carries only the status code and the API's own error code (no order data).

the answer's first order gives the number the booking system stored (``source_order_no``:
normally ours, with a ``-N`` suffix if ours was already taken there) and its first ``outcome``; both are kept
with the hand-off, and the status lookup uses that number.
"""

from __future__ import annotations

from dataclasses import dataclass

import httpx

from .config import HandoffSettings

PATH = "/api/intake/full"
KEY_HEADER = "X-Intake-Api-Key"
TIMEOUT = 15.0
_ID_KEYS = ("intake_id", "intakeId", "id", "order_id", "orderId", "reference")


@dataclass(frozen=True)
class IntakeReceipt:
    """What the intake API answered for our order (each value None when the answer doesn't have it)."""

    intake_id: str | None = None
    order_no: str | None = None   # the order's ``source_order_no`` as the booking system stored it
    outcome: str | None = None    # e.g. CONFIRMED, needs_review, item_matching


class IntakeSendError(RuntimeError):
    """Sending failed. ``transient``: worth another try (throttling, server or network error)."""

    def __init__(self, message: str, *, transient: bool) -> None:
        super().__init__(message)
        self.transient = transient


def _code(response: httpx.Response) -> str | None:
    try:
        detail = response.json()
    except ValueError:
        return None
    if not isinstance(detail, dict):
        return None
    for key in ("code", "error_code", "error"):
        value = detail.get(key)
        if isinstance(value, str) and value and len(value) <= 60:
            return value
    return None


def _reference(response: httpx.Response) -> str | None:
    """The ID the API gives the intake, when its answer has one (the answer's shape is not agreed yet)."""
    try:
        detail = response.json()
    except ValueError:
        return None
    for place in (detail, detail.get("data") if isinstance(detail, dict) else None):
        if isinstance(place, dict):
            for key in _ID_KEYS:
                if place.get(key) not in (None, ""):
                    return str(place[key])[:120]
    return None


def _text(value: object, limit: int = 120) -> str | None:
    return str(value)[:limit] if value not in (None, "") else None


def _receipt(response: httpx.Response) -> IntakeReceipt:
    """The intake ID, and the first order's stored number and outcome (``orders[0]``)."""
    try:
        detail = response.json()
    except ValueError:
        return IntakeReceipt()
    orders = detail.get("orders") if isinstance(detail, dict) else None
    first = orders[0] if isinstance(orders, list) and orders and isinstance(orders[0], dict) else {}
    return IntakeReceipt(intake_id=_reference(response), order_no=_text(first.get("source_order_no")),
                         outcome=_text(first.get("outcome") or first.get("status"), 60))


class IntakeClient:
    def __init__(self, settings: HandoffSettings, http: httpx.Client | None = None) -> None:
        self.settings = settings
        self.http = http or httpx.Client(timeout=TIMEOUT)

    @property
    def url(self) -> str:
        return self.settings.intake_base_url.rstrip("/") + PATH

    def send_order(self, payload: str) -> IntakeReceipt:
        """POST the recorded JSON text. Returns what the API answered (intake ID, stored number, outcome)."""
        headers = {"Content-Type": "application/json", "Accept": "application/json",
                   KEY_HEADER: self.settings.intake_api_key}
        try:
            response = self.http.post(self.url, content=payload.encode("utf-8"), headers=headers)
        except httpx.HTTPError as error:
            raise IntakeSendError(f"intake request failed: {type(error).__name__}", transient=True) from None
        if 200 <= response.status_code < 300:
            return _receipt(response)
        code = _code(response)
        raise IntakeSendError(f"intake failed: HTTP {response.status_code}" + (f" ({code})" if code else ""),
                              transient=response.status_code == 429 or response.status_code >= 500)

    def __repr__(self) -> str:  # never shows the key
        return f"IntakeClient(url={self.url!r})"
