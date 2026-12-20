"""Submission-state safety model for confirmed Menu Agent orders.

This module makes the outcome of one booking write explicit and durable:

* the submission is recorded as ``SUBMISSION_IN_PROGRESS`` *before* the writer
  is invoked, keyed by a deterministic idempotency key for the reviewed order
  revision;
* only a definitive pre-commit failure becomes ``SUBMISSION_FAILED`` (retry
  allowed on the next explicit confirmation);
* any outcome where the writer may have committed becomes
  ``SUBMISSION_UNKNOWN`` and blocks further writes until reconciliation;
* ``SUBMITTED`` never invokes the writer again.

The graph's ``confirmation_guard`` uses it through ``ChatService``, only with an
explicitly injected state store and writer. It never
imports or calls the production booking writer, and the local SQLite store
gives durability and cross-instance coordination only for processes that share
the same file; it is not a database uniqueness guarantee.
"""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from ..domain.validation.billing_information import (
    validate_address,
    validate_billing_attention,
    validate_phone,
    validate_postal_code,
)
from ..domain.validation.customer_information import (
    validate_contact_type,
    validate_customer_email,
    validate_customer_name,
    validate_order_type,
)
from ..domain.validation.event_delivery import (
    validate_delivery_type,
    validate_iso_date,
    validate_iso_time,
    validate_positive_integer,
)
from ..integrations.fabric.booking_order_mapper import BookingMappingError
from ..integrations.fabric.connection import FabricConfigurationError

logger = logging.getLogger(__name__)

IDEMPOTENCY_KEY_VERSION = "v1"
DEFAULT_STALE_IN_PROGRESS_SECONDS = 120.0


class SubmissionStatus(StrEnum):
    DRAFT = "DRAFT"
    READY_FOR_CONFIRMATION = "READY_FOR_CONFIRMATION"
    SUBMISSION_IN_PROGRESS = "SUBMISSION_IN_PROGRESS"
    SUBMITTED = "SUBMITTED"
    SUBMISSION_FAILED = "SUBMISSION_FAILED"
    # UNKNOWN *is* the reconciliation-required state: it can only leave via a
    # reconciliation result (SUBMITTED or SUBMISSION_FAILED).
    SUBMISSION_UNKNOWN = "SUBMISSION_UNKNOWN"


ALLOWED_TRANSITIONS: dict[SubmissionStatus, frozenset[SubmissionStatus]] = {
    SubmissionStatus.DRAFT: frozenset({SubmissionStatus.READY_FOR_CONFIRMATION}),
    SubmissionStatus.READY_FOR_CONFIRMATION: frozenset(
        {SubmissionStatus.DRAFT, SubmissionStatus.SUBMISSION_IN_PROGRESS}
    ),
    SubmissionStatus.SUBMISSION_IN_PROGRESS: frozenset(
        {
            SubmissionStatus.SUBMITTED,
            SubmissionStatus.SUBMISSION_FAILED,
            SubmissionStatus.SUBMISSION_UNKNOWN,
        }
    ),
    SubmissionStatus.SUBMISSION_UNKNOWN: frozenset(
        {SubmissionStatus.SUBMITTED, SubmissionStatus.SUBMISSION_FAILED}
    ),
    SubmissionStatus.SUBMISSION_FAILED: frozenset(
        {SubmissionStatus.SUBMISSION_IN_PROGRESS, SubmissionStatus.DRAFT}
    ),
    SubmissionStatus.SUBMITTED: frozenset(),
}

# States in which no new write may start.
WRITE_BLOCKING_STATUSES = frozenset(
    {
        SubmissionStatus.SUBMISSION_IN_PROGRESS,
        SubmissionStatus.SUBMISSION_UNKNOWN,
        SubmissionStatus.SUBMITTED,
    }
)


class InvalidSubmissionTransition(ValueError):
    """A state change outside ``ALLOWED_TRANSITIONS`` was requested."""


class SubmissionStoreError(RuntimeError):
    """The submission-state store could not be read or written safely."""


class DefinitiveSubmissionFailure(RuntimeError):
    """Raised by a writer adapter when it is certain nothing was committed."""


def check_transition(current: SubmissionStatus, target: SubmissionStatus) -> None:
    if target not in ALLOWED_TRANSITIONS[current]:
        raise InvalidSubmissionTransition(f"{current} -> {target} is not allowed")



# --------------------------------------------------------------------------
# Final validation immediately before the writer boundary
# --------------------------------------------------------------------------


def final_validation_problems(state: Mapping[str, Any]) -> list[str]:
    """Re-run the existing field validators on the exact state to be written.

    Only existing validators are used; no new business rule is introduced.
    Returns customer-safe field labels, never values.
    """
    problems: list[str] = []

    def check(label: str, result: Any) -> None:
        if not result.valid:
            problems.append(label)

    def text(key: str) -> str:
        value = state.get(key)
        return value if isinstance(value, str) else ""

    check("order type", validate_order_type(text("order_type")))
    check("contact type", validate_contact_type(text("contact_type")))
    check("customer name", validate_customer_name(text("customer_name")))
    check("customer email", validate_customer_email(text("customer_email")))
    check("event date", validate_iso_date(text("event_date"), required=True))
    packs = state.get("packs_count")
    if isinstance(packs, bool) or not isinstance(packs, (int, str)):
        problems.append("guest count")
    else:
        check("guest count", validate_positive_integer(packs, "guest count"))
    for key, label in (("eating_time", "eating time"), ("delivery_time_from", "delivery start time")):
        if state.get(key) not in (None, ""):
            check(label, validate_iso_time(text(key), required=True))
    if state.get("delivery_date") not in (None, ""):
        check("delivery date", validate_iso_date(text("delivery_date"), required=True))
    # billing details for every order; the phone, like the delivery phone, only when given
    for key, label, validate in (("billing_attention", "billing attention", validate_billing_attention),
                                 ("billing_address", "billing address", validate_address)):
        result = validate(text(key))
        if not result.valid or not result.value:
            problems.append(label)
    check("billing postal code", validate_postal_code(text("billing_postal_code")))
    if state.get("billing_phone") not in (None, ""):
        check("billing phone number", validate_phone(text("billing_phone"), "billing phone number"))
    delivery = validate_delivery_type(text("delivery_type"))
    check("delivery type", delivery)
    if delivery.valid and delivery.value == "DELIVERY":
        address = validate_address(text("delivery_address"))
        if not address.valid or not address.value:
            problems.append("delivery address")
        check("delivery postal code", validate_postal_code(text("delivery_postal_code")))
        if state.get("delivery_time_from") in (None, ""):
            problems.append("delivery start time")
    for key, label in (("menu_group", "menu group"), ("menu", "menu")):
        if not text(key).strip():
            problems.append(label)
    return list(dict.fromkeys(problems))


# --------------------------------------------------------------------------
# Idempotency key
# --------------------------------------------------------------------------

_ORDER_FIELDS = (
    "order_type", "contact_type", "customer_name", "customer_email",
    "billing_attention", "billing_phone", "billing_address", "billing_postal_code",
    "occasion", "event_date", "packs_count", "eating_time",
    "delivery_date", "delivery_time_from", "delivery_type", "delivery_address",
    "delivery_postal_code", "delivery_attention", "delivery_phone",
    "lift_available", "parking_available", "setup_required",
    "special_instruction", "menu_group", "menu",
)


def _catalogue_identities(records: Any) -> list[list[str]]:
    identities = {
        (
            str(record.get("reference_domain", "")),
            str(record.get("reference_code", "")),
            str(record.get("parent_code", "")),
        )
        for record in (records or [])
        if isinstance(record, Mapping)
    }
    return [list(identity) for identity in sorted(identities)]


def order_revision_payload(state: Mapping[str, Any]) -> str:
    """Canonical JSON of the fields that define one orderable revision."""
    payload = {field: state.get(field) for field in _ORDER_FIELDS}
    payload["dishes"] = _catalogue_identities(state.get("dishes"))
    payload["addons"] = _catalogue_identities(state.get("addons"))
    # an add-on quantity is part of the order; a new quantity is a new revision to review
    quantities = sorted(
        (str(record.get("reference_code", "")), str(record.get("parent_code", "")), str(record.get("quantity")))
        for record in state.get("addons") or []
        if isinstance(record, Mapping) and record.get("quantity") is not None
    )
    if quantities:
        payload["addon_quantities"] = [list(item) for item in quantities]
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)


def order_revision(state: Mapping[str, Any]) -> str:
    return hashlib.sha256(order_revision_payload(state).encode("utf-8")).hexdigest()[:16]


def session_reference(session_id: str) -> str:
    return hashlib.sha256(f"menu-agent/session\0{session_id}".encode()).hexdigest()


def idempotency_key(session_id: str, state: Mapping[str, Any]) -> str:
    """Deterministic key for one session's reviewed order revision.

    Stable across retries of the same content; changes when any order field
    changes. Contains only hashes: no session identifier or personal data.
    """
    material = "\0".join(
        (
            f"menu-agent/submission/{IDEMPOTENCY_KEY_VERSION}",
            session_reference(session_id),
            order_revision_payload(state),
        )
    )
    digest = hashlib.sha256(material.encode("utf-8")).hexdigest()
    return f"msk-{IDEMPOTENCY_KEY_VERSION}-{digest}"


# --------------------------------------------------------------------------
# Durable state record and local store
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class SubmissionRecord:
    session_ref: str
    idempotency_key: str
    revision: str
    status: SubmissionStatus
    attempt: int
    order_id: str | None
    error_category: str | None
    updated_at: float
    version: int


@dataclass(frozen=True)
class ClaimResult:
    claimed: bool
    record: SubmissionRecord


class LocalSubmissionStateStore:
    """SQLite-backed submission state shared by processes using the same file.

    Claims use ``BEGIN IMMEDIATE`` so two service instances (or processes) on
    the same file serialize their compare-and-set. The path must be supplied by
    the caller; there is deliberately no default location.
    """

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        try:
            with self._connect() as connection:
                connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS submission_state (
                        session_ref TEXT PRIMARY KEY,
                        idempotency_key TEXT NOT NULL,
                        revision TEXT NOT NULL,
                        status TEXT NOT NULL,
                        attempt INTEGER NOT NULL,
                        order_id TEXT,
                        error_category TEXT,
                        updated_at REAL NOT NULL,
                        version INTEGER NOT NULL
                    )
                    """
                )
        except sqlite3.Error as exc:
            raise SubmissionStoreError("Submission state store is unavailable.") from exc

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        connection.row_factory = sqlite3.Row
        return connection

    @staticmethod
    def _record(row: sqlite3.Row | None) -> SubmissionRecord | None:
        if row is None:
            return None
        return SubmissionRecord(
            session_ref=row["session_ref"],
            idempotency_key=row["idempotency_key"],
            revision=row["revision"],
            status=SubmissionStatus(row["status"]),
            attempt=int(row["attempt"]),
            order_id=row["order_id"],
            error_category=row["error_category"],
            updated_at=float(row["updated_at"]),
            version=int(row["version"]),
        )

    def get(self, session_ref: str) -> SubmissionRecord | None:
        try:
            with self._connect() as connection:
                row = connection.execute(
                    "SELECT * FROM submission_state WHERE session_ref = ?", (session_ref,)
                ).fetchone()
        except sqlite3.Error as exc:
            raise SubmissionStoreError("Submission state store is unavailable.") from exc
        return self._record(row)

    def claim(
        self, session_ref: str, key: str, revision: str, now: float
    ) -> ClaimResult:
        """Atomically move to SUBMISSION_IN_PROGRESS unless a write is blocked."""
        try:
            connection = self._connect()
            try:
                connection.execute("BEGIN IMMEDIATE")
                current = self._record(
                    connection.execute(
                        "SELECT * FROM submission_state WHERE session_ref = ?",
                        (session_ref,),
                    ).fetchone()
                )
                if current is not None and current.status in WRITE_BLOCKING_STATUSES:
                    connection.execute("ROLLBACK")
                    return ClaimResult(False, current)
                if current is None:
                    check_transition(
                        SubmissionStatus.READY_FOR_CONFIRMATION,
                        SubmissionStatus.SUBMISSION_IN_PROGRESS,
                    )
                    attempt = 1
                    version = 1
                else:
                    check_transition(current.status, SubmissionStatus.SUBMISSION_IN_PROGRESS)
                    attempt = current.attempt + 1 if current.idempotency_key == key else 1
                    version = current.version + 1
                connection.execute(
                    """
                    INSERT INTO submission_state (
                        session_ref, idempotency_key, revision, status, attempt,
                        order_id, error_category, updated_at, version
                    ) VALUES (?, ?, ?, ?, ?, NULL, NULL, ?, ?)
                    ON CONFLICT(session_ref) DO UPDATE SET
                        idempotency_key = excluded.idempotency_key,
                        revision = excluded.revision,
                        status = excluded.status,
                        attempt = excluded.attempt,
                        order_id = NULL,
                        error_category = NULL,
                        updated_at = excluded.updated_at,
                        version = excluded.version
                    """,
                    (
                        session_ref,
                        key,
                        revision,
                        SubmissionStatus.SUBMISSION_IN_PROGRESS.value,
                        attempt,
                        now,
                        version,
                    ),
                )
                connection.execute("COMMIT")
            except BaseException:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                raise
            finally:
                connection.close()
        except sqlite3.Error as exc:
            raise SubmissionStoreError("Submission state store is unavailable.") from exc
        claimed = self.get(session_ref)
        assert claimed is not None
        return ClaimResult(True, claimed)

    def record_outcome(
        self,
        session_ref: str,
        key: str,
        target: SubmissionStatus,
        now: float,
        *,
        order_id: str | None = None,
        error_category: str | None = None,
    ) -> SubmissionRecord:
        """Record an outcome for ``key`` only; a stale attempt cannot overwrite."""
        try:
            connection = self._connect()
            try:
                connection.execute("BEGIN IMMEDIATE")
                current = self._record(
                    connection.execute(
                        "SELECT * FROM submission_state WHERE session_ref = ?",
                        (session_ref,),
                    ).fetchone()
                )
                if current is None or current.idempotency_key != key:
                    connection.execute("ROLLBACK")
                    raise InvalidSubmissionTransition(
                        "Outcome does not belong to the current submission attempt."
                    )
                check_transition(current.status, target)
                connection.execute(
                    """
                    UPDATE submission_state
                    SET status = ?, order_id = ?, error_category = ?,
                        updated_at = ?, version = version + 1
                    WHERE session_ref = ? AND version = ?
                    """,
                    (
                        target.value,
                        order_id,
                        error_category,
                        now,
                        session_ref,
                        current.version,
                    ),
                )
                connection.execute("COMMIT")
            except BaseException:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                raise
            finally:
                connection.close()
        except sqlite3.Error as exc:
            raise SubmissionStoreError("Submission state store is unavailable.") from exc
        recorded = self.get(session_ref)
        assert recorded is not None
        return recorded


# --------------------------------------------------------------------------
# Writer contract and outcome classification
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class SubmissionRequest:
    idempotency_key: str
    session_id: str
    revision: str
    attempt: int
    state: Mapping[str, Any]


SubmissionWriter = Callable[[SubmissionRequest], Any]
# Returns the existing order id for a key, None if definitely absent; raises if
# the lookup itself cannot be completed.
SubmissionReconciler = Callable[[str], Any]

# Exceptions that prove nothing was committed. Everything else is ambiguous.
DEFINITIVE_FAILURES: tuple[type[BaseException], ...] = (
    DefinitiveSubmissionFailure,
    BookingMappingError,
    FabricConfigurationError,
)


def legacy_writer_adapter(order_writer: Callable[[str, dict[str, Any]], Any]) -> SubmissionWriter:
    """Adapt an explicitly injected ``order_writer(session_id, state)`` callable."""

    def write(request: SubmissionRequest) -> Any:
        return order_writer(request.session_id, dict(request.state))

    return write


def _valid_order_id(value: Any) -> str | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and value > 0:
        return str(value)
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


# --------------------------------------------------------------------------
# Coordinator
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class SubmissionResult:
    outcome: str  # submitted | duplicate | blocked | failed | unknown | invalid | store_error | not_configured
    status: SubmissionStatus | None
    order_id: str | None = None
    error_category: str | None = None
    problems: tuple[str, ...] = ()


class SubmissionCoordinator:
    """Runs one guarded submission attempt against an injected store and writer."""

    def __init__(
        self,
        store: LocalSubmissionStateStore | None,
        writer: SubmissionWriter | None,
        *,
        reconciler: SubmissionReconciler | None = None,
        clock: Callable[[], float] = time.time,
        stale_in_progress_seconds: float = DEFAULT_STALE_IN_PROGRESS_SECONDS,
    ) -> None:
        self.store = store
        self.writer = writer
        self.reconciler = reconciler
        self.clock = clock
        self.stale_in_progress_seconds = stale_in_progress_seconds

    @property
    def configured(self) -> bool:
        return self.store is not None and self.writer is not None

    def current(self, session_id: str) -> SubmissionRecord | None:
        if self.store is None:
            raise SubmissionStoreError("Submission state store is not configured.")
        return self.store.get(session_reference(session_id))

    def _mark_unknown_if_stale(self, record: SubmissionRecord) -> SubmissionRecord:
        if (
            self.store is not None
            and record.status == SubmissionStatus.SUBMISSION_IN_PROGRESS
            and self.clock() - record.updated_at >= self.stale_in_progress_seconds
        ):
            return self.store.record_outcome(
                record.session_ref,
                record.idempotency_key,
                SubmissionStatus.SUBMISSION_UNKNOWN,
                self.clock(),
                error_category="stale_in_progress",
            )
        return record

    def resolve_existing(self, session_id: str) -> SubmissionResult | None:
        """Handle a session whose last attempt blocks new writes.

        Returns ``None`` when a new attempt may start (no record or FAILED).
        """
        if not self.configured:
            return SubmissionResult("not_configured", None, error_category="submission_not_configured")
        try:
            record = self.current(session_id)
            if record is None or record.status == SubmissionStatus.SUBMISSION_FAILED:
                return None
            if record.status == SubmissionStatus.SUBMITTED:
                return SubmissionResult("duplicate", record.status, order_id=record.order_id)
            record = self._mark_unknown_if_stale(record)
            if record.status == SubmissionStatus.SUBMISSION_IN_PROGRESS:
                return SubmissionResult("blocked", record.status, error_category="submission_in_progress")
            return self._reconcile(record)
        except SubmissionStoreError:
            return SubmissionResult("store_error", None, error_category="submission_store_unavailable")

    def _reconcile(self, record: SubmissionRecord) -> SubmissionResult:
        assert self.store is not None
        if self.reconciler is None:
            return SubmissionResult("unknown", record.status, error_category="reconciliation_unavailable")
        try:
            found = self.reconciler(record.idempotency_key)
        except Exception as error:  # noqa: BLE001 - lookup failure keeps UNKNOWN
            logger.warning(
                "operation=submission_reconcile result=unavailable error_category=%s",
                type(error).__name__,
            )
            return SubmissionResult("unknown", record.status, error_category="reconciliation_unavailable")
        order_id = _valid_order_id(found)
        if order_id is not None:
            updated = self.store.record_outcome(
                record.session_ref, record.idempotency_key, SubmissionStatus.SUBMITTED,
                self.clock(), order_id=order_id,
            )
            return SubmissionResult("duplicate", updated.status, order_id=order_id)
        updated = self.store.record_outcome(
            record.session_ref, record.idempotency_key, SubmissionStatus.SUBMISSION_FAILED,
            self.clock(), error_category="reconciled_not_found",
        )
        return SubmissionResult("failed", updated.status, error_category="reconciled_not_found")

    def submit(self, session_id: str, state: Mapping[str, Any]) -> SubmissionResult:
        """Final validation -> key -> durable IN_PROGRESS -> writer -> outcome."""
        if not self.configured:
            return SubmissionResult("not_configured", None, error_category="submission_not_configured")
        assert self.store is not None and self.writer is not None
        problems = final_validation_problems(state)
        if problems:
            return SubmissionResult(
                "invalid", SubmissionStatus.DRAFT, error_category="final_validation",
                problems=tuple(problems),
            )
        snapshot = json.loads(json.dumps(dict(state), default=str))
        key = idempotency_key(session_id, snapshot)
        revision = order_revision(snapshot)
        session_ref = session_reference(session_id)
        try:
            claim = self.store.claim(session_ref, key, revision, self.clock())
        except SubmissionStoreError:
            return SubmissionResult("store_error", None, error_category="submission_store_unavailable")
        if not claim.claimed:
            existing = self.resolve_existing(session_id)
            return existing or SubmissionResult(
                "blocked", claim.record.status, error_category="submission_in_progress"
            )
        request = SubmissionRequest(key, session_id, revision, claim.record.attempt, snapshot)
        try:
            raw_result = self.writer(request)
        except DEFINITIVE_FAILURES as error:
            return self._finish(session_ref, key, SubmissionStatus.SUBMISSION_FAILED,
                                error_category=type(error).__name__)
        except Exception as error:  # noqa: BLE001 - commit may have happened
            return self._finish(session_ref, key, SubmissionStatus.SUBMISSION_UNKNOWN,
                                error_category=type(error).__name__)
        order_id = _valid_order_id(raw_result)
        if order_id is None:
            return self._finish(session_ref, key, SubmissionStatus.SUBMISSION_UNKNOWN,
                                error_category="invalid_writer_result")
        return self._finish(session_ref, key, SubmissionStatus.SUBMITTED, order_id=order_id)

    def _finish(
        self,
        session_ref: str,
        key: str,
        target: SubmissionStatus,
        *,
        order_id: str | None = None,
        error_category: str | None = None,
    ) -> SubmissionResult:
        assert self.store is not None
        outcome = {
            SubmissionStatus.SUBMITTED: "submitted",
            SubmissionStatus.SUBMISSION_FAILED: "failed",
            SubmissionStatus.SUBMISSION_UNKNOWN: "unknown",
        }[target]
        logger.info(
            "operation=submission_attempt result=%s error_category=%s",
            outcome,
            error_category or "none",
        )
        try:
            record = self.store.record_outcome(
                session_ref, key, target, self.clock(),
                order_id=order_id, error_category=error_category,
            )
        except (SubmissionStoreError, InvalidSubmissionTransition) as error:
            # The durable record stays SUBMISSION_IN_PROGRESS; after the stale
            # window it becomes UNKNOWN and requires reconciliation, so no
            # blind repeat write is possible.
            logger.warning(
                "operation=submission_record_outcome result=failed error_category=%s",
                type(error).__name__,
            )
            return SubmissionResult(
                outcome, target, order_id=order_id,
                error_category=error_category or "submission_state_not_recorded",
            )
        return SubmissionResult(
            outcome, record.status, order_id=order_id, error_category=error_category
        )
