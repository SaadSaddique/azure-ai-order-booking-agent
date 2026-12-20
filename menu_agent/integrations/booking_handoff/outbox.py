"""One record per confirmed order: what was (or will be) sent and what happened to it.

``payload`` is the intake JSON (sent by the API), ``body`` the HTML email (sent by email);
``method`` says how it was sent and ``response_ref`` keeps the ID the intake API gave it. ``booking_order_no`` and ``booking_outcome`` keep the order number the booking system stored and its first outcome.
Older databases get the new columns at first use.

Keyed by the booking reference, so an order is never queued or sent twice. Statuses:
PENDING (waiting to send), SENT, SKIPPED (switch off), FAILED (gave up; see ``last_error``).
``retryable`` is 1 when the last failure was one worth another try (throttling, a server
or network error, a timeout), so the retry job sends it again for an hour. ``alerted_at`` is when
the "not sent" email went, so it goes once.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

PENDING, SENT, SKIPPED, FAILED = "PENDING", "SENT", "SKIPPED", "FAILED"

SCHEMA = """
CREATE TABLE IF NOT EXISTS booking_handoff_outbox (
    booking_reference TEXT PRIMARY KEY,
    session_id TEXT,
    status TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    subject TEXT NOT NULL,
    body TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    sent_at TEXT,
    payload TEXT,
    method TEXT,
    response_ref TEXT,
    booking_order_no TEXT,
    booking_outcome TEXT,
    retryable INTEGER,
    alerted_at TEXT
)
"""
EXTRA_COLUMNS = (("payload", "TEXT"), ("method", "TEXT"), ("response_ref", "TEXT"),
                 ("booking_order_no", "TEXT"), ("booking_outcome", "TEXT"),  # the intake API's answer
                 ("retryable", "INTEGER"), ("alerted_at", "TEXT"))


@dataclass(frozen=True)
class HandoffRecord:
    booking_reference: str
    session_id: str | None
    status: str
    attempts: int
    last_error: str | None
    subject: str
    body: str
    created_at: str
    updated_at: str
    sent_at: str | None
    payload: str | None = None
    method: str | None = None
    response_ref: str | None = None
    booking_order_no: str | None = None
    booking_outcome: str | None = None
    retryable: int | None = None
    alerted_at: str | None = None


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class HandoffOutbox:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._ready = False  # the file and table are made on first use, not when the app starts

    def _connect(self) -> sqlite3.Connection:
        if not self._ready:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        if not self._ready:
            with db:
                db.execute(SCHEMA)
                present = {row[1] for row in db.execute("PRAGMA table_info(booking_handoff_outbox)")}
                for column, kind in EXTRA_COLUMNS:
                    if column not in present:
                        db.execute(f"ALTER TABLE booking_handoff_outbox ADD COLUMN {column} {kind}")
            self._ready = True
        return db

    def add(self, reference: str, session_id: str | None, subject: str, body: str,
            payload: str | None = None) -> tuple[HandoffRecord, bool]:
        """Record a new hand-off as PENDING. Returns (record, created); an existing one is left unchanged."""
        now = _now()
        with closing(self._connect()) as db, db:
            cursor = db.execute(
                "INSERT OR IGNORE INTO booking_handoff_outbox (booking_reference, session_id, status, subject, body, "
                "payload, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (reference, session_id, PENDING, subject, body, payload, now, now))
            created = cursor.rowcount == 1
        record = self.get(reference)
        assert record is not None
        return record, created

    def get(self, reference: str) -> HandoffRecord | None:
        with closing(self._connect()) as db:
            row = db.execute("SELECT * FROM booking_handoff_outbox WHERE booking_reference = ?",
                             (reference,)).fetchone()
        return HandoffRecord(**dict(row)) if row else None

    def claim(self, reference: str) -> bool:
        """Move a PENDING, SKIPPED or FAILED record to PENDING for sending; False when it was already SENT."""
        with closing(self._connect()) as db, db:
            cursor = db.execute("UPDATE booking_handoff_outbox SET status = ?, updated_at = ? "
                                "WHERE booking_reference = ? AND status <> ?", (PENDING, _now(), reference, SENT))
            return cursor.rowcount == 1

    def mark(self, reference: str, status: str, *, error: str | None = None, attempted: bool = False,
             method: str | None = None, response_ref: str | None = None, booking_order_no: str | None = None,
             booking_outcome: str | None = None, retryable: bool | None = None) -> None:
        with closing(self._connect()) as db, db:
            db.execute(
                "UPDATE booking_handoff_outbox SET status = ?, last_error = ?, updated_at = ?, "
                "attempts = attempts + ?, sent_at = CASE WHEN ? = 'SENT' THEN ? ELSE sent_at END, "
                "method = COALESCE(?, method), response_ref = COALESCE(?, response_ref), "
                "booking_order_no = COALESCE(?, booking_order_no), booking_outcome = COALESCE(?, booking_outcome), "
                "retryable = COALESCE(?, retryable) WHERE booking_reference = ?",
                (status, error, _now(), 1 if attempted else 0, status, _now(), method, response_ref,
                 booking_order_no, booking_outcome, None if retryable is None else int(retryable), reference))

    def due_for_alert(self, created_since: str, retried_until: str) -> list[str]:
        """FAILED orders recorded since ``created_since`` with no alert yet: those not worth another try, and
        those retried for an hour (recorded before ``retried_until``). Oldest first."""
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT booking_reference FROM booking_handoff_outbox WHERE status = ? AND alerted_at IS NULL AND "
                "created_at >= ? AND (COALESCE(retryable, 0) = 0 OR created_at < ?) ORDER BY created_at",
                (FAILED, created_since, retried_until)).fetchall()
        return [row[0] for row in rows]

    def mark_alerted(self, reference: str) -> None:
        with closing(self._connect()) as db, db:
            db.execute("UPDATE booking_handoff_outbox SET alerted_at = ? WHERE booking_reference = ?",
                       (_now(), reference))

    def due_for_retry(self, created_since: str, idle_before: str) -> list[str]:
        """orders recorded since ``created_since`` that failed in a way worth another try, or were left
        PENDING (not touched since ``idle_before``: the app stopped while sending). Oldest first."""
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT booking_reference FROM booking_handoff_outbox WHERE created_at >= ? AND "
                "((status = ? AND retryable = 1) OR (status = ? AND updated_at <= ?)) ORDER BY created_at",
                (created_since, FAILED, PENDING, idle_before)).fetchall()
        return [row[0] for row in rows]

    def recent(self, limit: int = 20) -> list[HandoffRecord]:
        with closing(self._connect()) as db:
            rows = db.execute("SELECT * FROM booking_handoff_outbox ORDER BY created_at DESC LIMIT ?",
                              (limit,)).fetchall()
        return [HandoffRecord(**dict(row)) for row in rows]
