"""how long before eating an order should arrive or be collected, from the Booking
Order Agent's own rules (its ``DELIVERY_TIME`` default rules, by menu, menu group, delivery type and guests).

    POST {BOOKING_INTAKE_BASE_URL}/api/delivery-lead-time
    Content-Type: application/json, X-Menu-Status-Key: {BOOKING_STATUS_API_KEY}
    {"menu_group_id": "CORPORATE", "menu_id": "MORN_A", "delivery_type": "SELF_COLLECT", "pax": 30}

The same key and header as the order status: no new setting. 200 gives ``available`` and
``offset_minutes`` (0-720). ``available: false`` means no rule matched: there is no default, never 0. 429, 503 and
a timeout are retried once (the booking system once took over 4 s in testing); anything else (wrong key, network, a bad answer) means the booking system couldn't be asked, and it
is asked again on a later turn. Answers are kept for 10 minutes per (menu group, menu, delivery type, guests). The
key and the order's values are never logged.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable

import httpx

from .config import HandoffSettings
from .status_client import KEY_HEADER

logger = logging.getLogger(__name__)

PATH = "/api/delivery-lead-time"
TIMEOUT = 8.0            # was 4 s; the customer is waiting, but should hear the collection time
RETRY_AFTER = 0.5        # seconds before the one retry after 429 / 503
CACHE_SECONDS = 600
MAX_OFFSET = 720         # the booking system's own upper bound (12 hours)

Lookup = Callable[[str, str, str, int], "int | None"]


class LeadTimeUnavailable(RuntimeError):
    """The booking system couldn't be asked (not configured, refused or unreachable); the reason, never a secret."""


class LeadTimeClient:
    def __init__(self, settings: HandoffSettings, http: httpx.Client | None = None,
                 clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep) -> None:
        self.settings = settings
        self.http = http or httpx.Client(timeout=TIMEOUT)
        self.clock, self.sleep = clock, sleep
        self._lock = threading.Lock()
        self._cache: dict[tuple[str, str, str, int], tuple[float, int | None]] = {}

    @property
    def configured(self) -> bool:
        return bool(self.settings.intake_base_url and self.settings.status_api_key)

    @property
    def url(self) -> str:
        return self.settings.intake_base_url.rstrip("/") + PATH

    def __call__(self, menu_group_id: str, menu_id: str, delivery_type: str, pax: int) -> int | None:
        return self.offset(menu_group_id, menu_id, delivery_type, pax)

    def offset(self, menu_group_id: str, menu_id: str, delivery_type: str, pax: int) -> int | None:
        """Minutes before the eating time, or None when no rule matched. ``LeadTimeUnavailable`` when it couldn't
        be asked."""
        if not self.configured:
            raise LeadTimeUnavailable("not configured")
        key = (menu_group_id, menu_id, delivery_type, int(pax))
        with self._lock:
            cached = self._cache.get(key)
            if cached is not None and self.clock() - cached[0] < CACHE_SECONDS:
                return cached[1]
        minutes = self._ask(key)
        with self._lock:
            self._cache[key] = (self.clock(), minutes)
        return minutes

    def _ask(self, key: tuple[str, str, str, int]) -> int | None:
        body = {"menu_group_id": key[0], "menu_id": key[1], "delivery_type": key[2], "pax": key[3]}
        headers = {"Content-Type": "application/json", "Accept": "application/json",
                   KEY_HEADER: self.settings.status_api_key}
        response = None
        for attempt in range(2):
            try:
                response = self.http.post(self.url, json=body, headers=headers)
            except httpx.TimeoutException as error:
                if attempt == 0:  # a slow answer is asked for once more
                    logger.info("Lead time lookup timed out; asking once more")
                    continue
                logger.warning("Lead time lookup failed: %s", type(error).__name__)
                raise LeadTimeUnavailable(type(error).__name__) from error
            except httpx.HTTPError as error:
                logger.warning("Lead time lookup failed: %s", type(error).__name__)
                raise LeadTimeUnavailable(type(error).__name__) from error
            if response.status_code in (429, 503) and attempt == 0:
                self.sleep(RETRY_AFTER)
                continue
            break
        if response is None or response.status_code != 200:
            status = response.status_code if response is not None else "none"
            logger.warning("Lead time lookup failed: HTTP %s", status)
            raise LeadTimeUnavailable(f"HTTP {status}")
        try:
            answer = response.json()
        except ValueError as error:
            raise LeadTimeUnavailable("not JSON") from error
        if not isinstance(answer, dict):
            raise LeadTimeUnavailable("not an object")
        minutes = answer.get("offset_minutes")
        if answer.get("available") is not True or minutes is None:
            logger.info("Lead time lookup: no rule (correlation_id=%s)", str(answer.get("correlation_id") or "")[:40])
            return None
        if isinstance(minutes, bool) or not isinstance(minutes, int) or not 0 <= minutes <= MAX_OFFSET:
            raise LeadTimeUnavailable("offset out of range")
        return minutes


# The lookup the conversation uses: built from the environment on first use; tests switch it off (None).
_UNSET = object()
_lookup: object = _UNSET
_lookup_lock = threading.Lock()


def configure_lead_time(lookup: Lookup | None) -> None:
    """Use ``lookup`` for lead times (None: off). Tests and the app's wiring call this."""
    global _lookup
    with _lookup_lock:
        _lookup = lookup


def lead_time_lookup() -> Lookup | None:
    """The configured lookup, else one from ``BOOKING_INTAKE_BASE_URL`` and ``BOOKING_STATUS_API_KEY`` (None when
    either is empty)."""
    global _lookup
    with _lookup_lock:
        if _lookup is _UNSET:
            client = LeadTimeClient(HandoffSettings.from_env())
            _lookup = client if client.configured else None
        return _lookup  # type: ignore[return-value]
