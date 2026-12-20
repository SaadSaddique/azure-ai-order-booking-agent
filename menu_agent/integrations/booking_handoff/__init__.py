"""Booking hand-off: every confirmed order is sent to the booking system.

the order goes as JSON (``intake_payload``) to the booking system's intake API
(``intake_client``), straight to its dashboard. The older way, an HTML email (``email_body``) through
Microsoft Graph (``graph_client``), stays behind ``HANDOFF_METHOD=email`` until the API is in use. The chatbot
still only calls ``BookingHandoff.send`` once the order is saved.

* ``HANDOFF_ENABLED`` not "true" (default): nothing is sent; the order is recorded as SKIPPED.
* Sending runs in the background, so the customer's confirmation never waits for, or fails because of, email.
* Each order has one record (``outbox``), so it is never sent twice; failures are retried, then FAILED.
* an order that failed for a reason worth another try (throttling, server or network
  error, timeout), or was left half-sent by a restart, is sent again every ``RETRY_EVERY`` seconds (5 minutes) until
  ``RETRY_FOR`` (an hour) after it was confirmed (``HandoffRetrier``, started by the app). A wrong key, address or
  data (401/403/404/422) is not retried: another try wouldn't help.
* an order that still isn't sent gets one email to ``HANDOFF_ALERT_TO`` (else
  ``HANDOFF_EMAIL_TO``, the booking system's mailbox, which ignores emails that aren't orders) through Microsoft
  Graph: at once when it won't be retried, else when the hour of retries is over. It says only the order number,
  when it was confirmed and the error; no customer or order details.
* ``booking_status`` asks the booking system where a sent order stands (``status_client``),
  by the number it stored (``booking_order_no``, else ours).
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from . import email_body, intake_payload
from .config import API, EMAIL, HandoffSettings, database_path
from .graph_client import GraphMailClient, GraphSendError
from .intake_client import IntakeClient, IntakeSendError
from .outbox import FAILED, PENDING, SENT, SKIPPED, HandoffOutbox, HandoffRecord
from .status_client import NOT_FOUND, StatusClient

__all__ = ["FAILED", "NOT_FOUND", "PENDING", "SENT", "SKIPPED", "BookingHandoff", "HandoffRecord", "HandoffRetrier",
           "HandoffSettings"]

logger = logging.getLogger(__name__)
RETRY_WAITS = (0, 10, 60)  # seconds before each try: now, then after 10 s and 60 s
RETRY_EVERY = 300          # the retry job's round, in seconds
RETRY_FOR = 3600           # how long after the order was confirmed it is still retried
IDLE_PENDING = 300         # a PENDING order untouched this long was cut off by a restart
ALERT_WINDOW = 86400       # only orders confirmed in the last day are alerted (not old records at deploy)
ALERT_TO = "HANDOFF_ALERT_TO"
SEND_ERRORS = (GraphSendError, IntakeSendError)


def default_client(settings: HandoffSettings) -> Any:
    """The intake API client, or the Graph mail client for ``HANDOFF_METHOD=email``."""
    return IntakeClient(settings) if settings.method == API else GraphMailClient(settings)


class BookingHandoff:
    def __init__(self, outbox: HandoffOutbox, settings: HandoffSettings | None = None, *,
                 client_factory: Callable[[HandoffSettings], Any] = default_client,
                 sleep: Callable[[float], None] = time.sleep, background: bool = True,
                 status_factory: Callable[[HandoffSettings], Any] = StatusClient,
                 alert_factory: Callable[[HandoffSettings], Any] = GraphMailClient) -> None:
        self.outbox = outbox
        self._settings = settings
        self._client_factory = client_factory
        self._sleep = sleep
        self._background = background
        self._client: Any = None
        self._status_factory = status_factory
        self._status_client: Any = None
        self._alert_factory = alert_factory

    @classmethod
    def from_env(cls, folder: Path | None = None) -> BookingHandoff:
        return cls(HandoffOutbox(database_path(folder)))

    @property
    def settings(self) -> HandoffSettings:
        """Read on each use (``.env`` changes apply after a restart; tests pass fixed settings)."""
        return self._settings or HandoffSettings.from_env()

    # ---------------------------------------------------------------------------------------------- sending
    def send(self, reference: str, session_id: str | None, state: Mapping[str, Any],
             channel: str | None = None) -> str:
        """Record the confirmed order and send it (in the background). Returns the status at this moment.
        ``channel``: the conversation's channel (the order's source code). Never raises: a hand-off
        problem must not affect the confirmed order."""
        try:
            payload, problem = None, None
            try:
                payload = intake_payload.dumps(intake_payload.build(reference, session_id, state,
                                                                          channel=channel))
            except Exception as error:  # noqa: BLE001 - recorded on the order's hand-off below
                problem = f"intake JSON could not be built: {type(error).__name__}"
            record, created = self.outbox.add(reference, session_id, email_body.subject(reference, state),
                                              email_body.body(reference, state), payload)
            if not created:
                return record.status  # already recorded (a repeated confirmation): never sent twice
            if not self.settings.enabled:
                self.outbox.mark(reference, SKIPPED, error=problem)
                logger.info("Booking hand-off skipped (HANDOFF_ENABLED is off): %s", reference)
                return SKIPPED
            if problem:
                self.outbox.mark(reference, PENDING, error=problem)
            self._start(reference)
            return PENDING
        except Exception as error:  # noqa: BLE001 - logged; the order itself is already saved
            logger.error("Booking hand-off could not be recorded for %s: %s", reference, type(error).__name__)
            return FAILED

    def resend(self, reference: str) -> str:
        """Send a SKIPPED or FAILED order again (e.g. after the switch is turned on). Waits for the result."""
        if self.outbox.get(reference) is None:
            raise KeyError(reference)
        if not self.settings.enabled:
            return SKIPPED
        if not self.outbox.claim(reference):
            return SENT
        self._deliver(reference)
        record = self.outbox.get(reference)
        return record.status if record else FAILED

    def _start(self, reference: str) -> None:
        if self._background:
            threading.Thread(target=self._deliver, args=(reference,), name=f"handoff-{reference}",
                             daemon=True).start()
        else:
            self._deliver(reference)

    def retry_due(self, now: datetime | None = None) -> list[str]:
        """send again, once each, the orders the retry job is for; returns their references. Never raises."""
        if not self.settings.enabled:
            return []
        moment = now or datetime.now(UTC)
        try:
            due = self.outbox.due_for_retry(_iso(moment - timedelta(seconds=RETRY_FOR)),
                                            _iso(moment - timedelta(seconds=IDLE_PENDING)))
        except Exception as error:  # noqa: BLE001 - tried again next round
            logger.warning("Booking hand-off retry could not read the records: %s", type(error).__name__)
            return []
        for reference in due:
            if self.outbox.claim(reference):
                logger.info("Booking hand-off retry: %s", reference)
                self._deliver(reference, waits=(0,))
        self.alert_due(moment)
        return due

    # ---------------------------------------------------------------------------------------------- alerts
    def alert_due(self, now: datetime | None = None) -> list[str]:
        """email the orders that are FAILED for good and not alerted yet; returns those emailed."""
        moment = now or datetime.now(UTC)
        try:
            due = self.outbox.due_for_alert(_iso(moment - timedelta(seconds=ALERT_WINDOW)),
                                            _iso(moment - timedelta(seconds=RETRY_FOR)))
        except Exception as error:  # noqa: BLE001 - tried again next round
            logger.warning("Booking hand-off alerts could not read the records: %s", type(error).__name__)
            return []
        return [reference for reference in due if self._alert(reference)]

    def alert_settings(self) -> HandoffSettings | None:
        """The Graph settings for the alert (``HANDOFF_ALERT_TO`` else ``HANDOFF_EMAIL_TO``), or None when any is
        missing."""
        settings = self.settings
        recipient = os.getenv(ALERT_TO, "").strip() or settings.recipient
        alert = replace(settings, method=EMAIL, recipient=recipient)
        return None if alert.missing() else alert

    def _alert(self, reference: str) -> bool:
        record = self.outbox.get(reference)
        if record is None or record.status != FAILED or record.alerted_at:
            return False
        settings = self.alert_settings()
        if settings is None:
            logger.warning("Booking hand-off %s: no alert email (Graph or recipient settings missing)", reference)
            return False
        try:
            self._alert_factory(settings).send(*alert_email(record))
        except Exception as error:  # noqa: BLE001 - tried again next round
            logger.warning("Booking hand-off %s: alert email not sent: %s", reference, type(error).__name__)
            return False
        self.outbox.mark_alerted(reference)
        logger.info("Booking hand-off %s: alert email sent", reference)
        return True

    def _deliver(self, reference: str, waits: tuple[int, ...] = RETRY_WAITS) -> None:
        record = self.outbox.get(reference)
        if record is None:
            return
        settings = self.settings
        missing = settings.missing()
        if missing:
            self.outbox.mark(reference, FAILED, error="missing settings: " + ", ".join(missing), retryable=False)
            logger.error("Booking hand-off %s not sent: missing settings %s", reference, ", ".join(missing))
            self._alert(reference)
            return
        if settings.method == API and not record.payload:
            self.outbox.mark(reference, FAILED, error=record.last_error or "no intake JSON recorded for this order",
                             retryable=False)
            logger.error("Booking hand-off %s not sent: no intake JSON", reference)
            self._alert(reference)
            return
        error, receipt, transient = "not sent", None, False
        for wait in waits:
            if wait:
                self._sleep(wait)
            try:
                client = self._mail_client(settings)
                if settings.method == API:
                    receipt = client.send_order(record.payload)
                else:
                    client.send(record.subject, record.body)
            except SEND_ERRORS as failure:
                error, transient = str(failure), bool(failure.transient)
                self.outbox.mark(reference, PENDING, error=error, attempted=True)
                logger.warning("Booking hand-off %s: %s", reference, error)
                if not failure.transient:
                    break
                continue
            except Exception as failure:  # noqa: BLE001 - unexpected; recorded, no retry
                error, transient = f"unexpected error: {type(failure).__name__}", False
                self.outbox.mark(reference, PENDING, error=error, attempted=True)
                break
            stored = getattr(receipt, "order_no", None)
            self.outbox.mark(reference, SENT, attempted=True, method=settings.method,
                             response_ref=getattr(receipt, "intake_id", receipt), booking_order_no=stored,
                             booking_outcome=getattr(receipt, "outcome", None))
            if stored and stored != reference:  # the booking system changed our number (it was taken there)
                logger.warning("Booking hand-off %s: stored by the Booking Agent as %s", reference, stored)
            logger.info("Booking hand-off sent: %s", reference)
            return
        self.outbox.mark(reference, FAILED, error=error, retryable=transient)
        logger.error("Booking hand-off %s failed: %s%s", reference, error,
                     " (retried for an hour)" if transient else "")
        if not transient:
            self._alert(reference)  # won't be retried: tell the team now

    def _mail_client(self, settings: HandoffSettings) -> Any:
        if self._client is None or getattr(self._client, "settings", None) != settings:
            self._client = self._client_factory(settings)
        return self._client

    # ---------------------------------------------------------------------------------------------- status
    def status(self, reference: str | None) -> str | None:
        """SENT, PENDING, SKIPPED, FAILED, or None when the order has no hand-off record."""
        if not reference:
            return None
        try:
            record = self.outbox.get(str(reference))
        except Exception:  # noqa: BLE001 - a status is informative only
            return None
        return record.status if record else None

    def booking_status(self, reference: str | None) -> str | None:
        """the booking system's workflow status for a sent order (e.g. SUBMITTED), ``NOT_FOUND``, or None
        when it isn't sent, the status key isn't set, or the lookup failed. Never raises."""
        if not reference:
            return None
        try:
            record = self.outbox.get(str(reference))
            if record is None or record.status != SENT:
                return None
            settings = self.settings
            if self._status_client is None or getattr(self._status_client, "settings", None) != settings:
                self._status_client = self._status_factory(settings)
            return self._status_client.status(record.booking_order_no or record.booking_reference)
        except Exception as error:  # noqa: BLE001 - a status is informative only
            logger.warning("Order status for %s not read: %s", reference, type(error).__name__)
            return None


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="seconds")  # as the outbox writes its times


class HandoffRetrier:
    """a background thread that runs ``BookingHandoff.retry_due`` every ``RETRY_EVERY`` seconds; ``status``
    is shown by /health."""

    def __init__(self, handoff: BookingHandoff, every: float = RETRY_EVERY) -> None:
        self.handoff, self.every = handoff, every
        self._stop = threading.Event()
        self.status: dict[str, Any] = {"every_minutes": round(every / 60), "last_run": None, "last_retried": []}

    def run_once(self) -> list[str]:
        retried = self.handoff.retry_due()
        self.status.update(last_run=_iso(datetime.now(UTC)), last_retried=retried)
        return retried

    def _loop(self) -> None:
        while not self._stop.wait(self.every):
            try:
                self.run_once()
            except Exception as error:  # noqa: BLE001 - never stops the agent
                logger.warning("Booking hand-off retry round failed: %s", type(error).__name__)

    def start(self) -> threading.Thread:
        thread = threading.Thread(target=self._loop, name="handoff-retry", daemon=True)
        thread.start()
        return thread

    def stop(self) -> None:
        self._stop.set()


def alert_email(record: HandoffRecord) -> tuple[str, str]:
    """(subject, plain-text body): the order number, when it was confirmed (Singapore) and the error only."""
    from menu_agent.domain.order_number import SINGAPORE
    try:
        confirmed = datetime.fromisoformat(record.created_at).astimezone(SINGAPORE).strftime("%d %b %Y %H:%M SGT")
    except (TypeError, ValueError):
        confirmed = str(record.created_at)
    reference = record.booking_reference
    next_step = ("The Menu Agent retried it for an hour and has stopped." if record.retryable
                 else "It was not retried: the error needs a fix first (key, address or order data).")
    body = (f"Order {reference} (confirmed {confirmed}) could not be sent to the Booking Agent's intake API.\n\n"
            f"Reason: {record.last_error or 'unknown'}\n{next_step}\n\n"
            "Please check and resend it. This email has no customer or order details.\n\n"
            "Sent automatically by the Menu Agent.")
    return f"Menu Agent: order {reference} not sent to the Booking Agent", body
