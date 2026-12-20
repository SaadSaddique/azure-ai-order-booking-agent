"""Local draft persistence for conversation data; never writes to Fabric."""

from __future__ import annotations

import hashlib
import hmac
import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from ...domain.access import ActorContext

_BILLING_COLUMNS = ("billing_phone", "billing_address", "billing_postal_code")


class DraftStoreError(RuntimeError):
    """Base class for local draft storage failures."""


class DraftCorruptError(DraftStoreError):
    """A saved draft exists but cannot be safely restored."""


class SessionAccessError(DraftStoreError):
    """A durable session-access record cannot authorize recovery."""


class DraftStore:
    """Persist temporary order drafts and conversation events in SQLite."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._initialise()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path)
        connection.row_factory = sqlite3.Row
        return connection

    def _initialise(self) -> None:
        with self._connect() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS draft_orders (
                    session_id TEXT PRIMARY KEY,
                    order_type TEXT,
                    contact_type TEXT,
                    customer_name TEXT,
                    customer_email TEXT,
                    billing_attention TEXT,
                    billing_phone TEXT,
                    billing_address TEXT,
                    billing_postal_code TEXT,
                    occasion TEXT,
                    event_date TEXT,
                    packs_count INTEGER,
                    eating_time TEXT,
                    delivery_date TEXT,
                    delivery_time_from TEXT,
                    delivery_type TEXT,
                    delivery_address TEXT,
                    delivery_postal_code TEXT,
                    menu_group TEXT,
                    menu TEXT,
                    state_json TEXT NOT NULL,
                    validation_status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS draft_events (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    message TEXT NOT NULL,
                    state_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS session_access (
                    session_id TEXT PRIMARY KEY,
                    capability_hash TEXT NOT NULL,
                    actor_id TEXT,
                    actor_role TEXT NOT NULL,
                    actor_authenticated INTEGER NOT NULL,
                    expires_at TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )
            # drafts saved before the billing details were asked get the columns
            columns = {row["name"] for row in connection.execute("PRAGMA table_info(draft_orders)")}
            for column in _BILLING_COLUMNS:
                if column not in columns:
                    connection.execute(f"ALTER TABLE draft_orders ADD COLUMN {column} TEXT")

    @staticmethod
    def _capability_hash(capability: str) -> str:
        return hashlib.sha256(capability.encode("utf-8")).hexdigest()

    @staticmethod
    def _parse_timestamp(value: str) -> datetime:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC)

    @staticmethod
    def _validate_state(state: Any) -> dict[str, Any]:
        if not isinstance(state, dict):
            raise DraftCorruptError("Saved draft state is not an object.")
        stage = state.get("stage")
        if not isinstance(stage, str) or not stage.strip():
            raise DraftCorruptError("Saved draft state has no valid stage.")
        for key in (
            "dishes",
            "addons",
            "missing_fields",
            "recommendation_terms",
            "recommendation_seen",
        ):
            if key in state and not isinstance(state[key], list):
                raise DraftCorruptError(f"Saved draft field {key} is invalid.")
        for key in ("menu_group_record", "menu_record"):
            if key in state and state[key] is not None and not isinstance(state[key], dict):
                raise DraftCorruptError(f"Saved draft field {key} is invalid.")
        return state

    def updated_at(self, session_id: str) -> str | None:
        """When the session's local draft was last saved (ISO text), or None."""
        try:
            with self._connect() as connection:
                row = connection.execute(
                    "SELECT updated_at FROM draft_orders WHERE session_id = ?", (session_id,)
                ).fetchone()
        except sqlite3.Error as exc:
            raise DraftStoreError("Draft storage is unavailable.") from exc
        return str(row[0]) if row and row[0] else None

    def has_draft(self, session_id: str) -> bool:
        try:
            with self._connect() as connection:
                row = connection.execute(
                    "SELECT 1 FROM draft_orders WHERE session_id = ? LIMIT 1",
                    (session_id,),
                ).fetchone()
        except sqlite3.Error as exc:
            raise DraftStoreError("Draft storage is unavailable.") from exc
        return row is not None

    def load(self, session_id: str) -> dict[str, Any] | None:
        """Load and structurally validate the latest saved state for a session."""
        try:
            with self._connect() as connection:
                row = connection.execute(
                    "SELECT state_json FROM draft_orders WHERE session_id = ?",
                    (session_id,),
                ).fetchone()
        except sqlite3.Error as exc:
            raise DraftStoreError("Draft storage is unavailable.") from exc
        if row is None:
            return None
        try:
            state = json.loads(row[0])
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise DraftCorruptError("Saved draft JSON could not be parsed.") from exc
        return self._validate_state(state)

    def create_session_access(
        self,
        session_id: str,
        capability: str,
        actor: ActorContext,
        *,
        ttl_seconds: int,
    ) -> bool:
        """Create a durable access record without replacing an existing owner."""
        now = datetime.now(UTC)
        expires_at = now + timedelta(seconds=ttl_seconds)
        try:
            with self._connect() as connection:
                cursor = connection.execute(
                    """
                    INSERT INTO session_access (
                        session_id, capability_hash, actor_id, actor_role,
                        actor_authenticated, expires_at, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(session_id) DO NOTHING
                    """,
                    (
                        session_id,
                        self._capability_hash(capability),
                        actor.actor_id,
                        actor.role,
                        int(actor.authenticated),
                        expires_at.isoformat(),
                        now.isoformat(),
                        now.isoformat(),
                    ),
                )
                return cursor.rowcount == 1
        except sqlite3.Error as exc:
            raise DraftStoreError("Draft storage is unavailable.") from exc

    def get_session_access(self, session_id: str) -> dict[str, Any] | None:
        try:
            with self._connect() as connection:
                row = connection.execute(
                    """
                    SELECT session_id, capability_hash, actor_id, actor_role,
                           actor_authenticated, expires_at, created_at, updated_at
                    FROM session_access
                    WHERE session_id = ?
                    """,
                    (session_id,),
                ).fetchone()
        except sqlite3.Error as exc:
            raise DraftStoreError("Draft storage is unavailable.") from exc
        return dict(row) if row is not None else None

    @classmethod
    def verify_session_access(
        cls,
        record: dict[str, Any],
        capability: str | None,
        actor: ActorContext,
    ) -> str:
        if not capability:
            raise SessionAccessError("Session capability is required.")
        try:
            expires_at = cls._parse_timestamp(str(record["expires_at"]))
        except (KeyError, TypeError, ValueError) as exc:
            raise SessionAccessError("Session access is invalid.") from exc
        if expires_at <= datetime.now(UTC):
            raise SessionAccessError("Session access has expired.")
        if (
            record.get("actor_id") != actor.actor_id
            or record.get("actor_role") != actor.role
            or bool(record.get("actor_authenticated")) != actor.authenticated
        ):
            raise SessionAccessError("Session ownership could not be verified.")
        expected = str(record.get("capability_hash", ""))
        supplied = cls._capability_hash(capability)
        if not expected or not hmac.compare_digest(expected, supplied):
            raise SessionAccessError("Session capability is invalid.")
        return "authorized"

    def save(
        self,
        session_id: str,
        message: str,
        state: dict[str, Any],
        validation_status: str,
        *,
        record_event: bool = True,
    ) -> None:
        now = datetime.now(UTC).isoformat()
        encoded = json.dumps(state, default=str, sort_keys=True)
        values = (
            session_id,
            state.get("order_type"),
            state.get("contact_type"),
            state.get("customer_name"),
            state.get("customer_email"),
            state.get("billing_attention"),
            *(state.get(column) for column in _BILLING_COLUMNS),
            state.get("occasion"),
            state.get("event_date"),
            state.get("packs_count"),
            state.get("eating_time"),
            state.get("delivery_date"),
            state.get("delivery_time_from"),
            state.get("delivery_type"),
            state.get("delivery_address"),
            state.get("delivery_postal_code"),
            state.get("menu_group"),
            state.get("menu"),
            encoded,
            validation_status,
            now,
            now,
        )
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO draft_orders (
                    session_id, order_type, contact_type, customer_name,
                    customer_email, billing_attention, billing_phone, billing_address,
                    billing_postal_code, occasion, event_date,
                    packs_count, eating_time, delivery_date, delivery_time_from,
                    delivery_type, delivery_address, delivery_postal_code,
                    menu_group, menu, state_json, validation_status,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    order_type=excluded.order_type,
                    contact_type=excluded.contact_type,
                    customer_name=excluded.customer_name,
                    customer_email=excluded.customer_email,
                    billing_attention=excluded.billing_attention,
                    billing_phone=excluded.billing_phone,
                    billing_address=excluded.billing_address,
                    billing_postal_code=excluded.billing_postal_code,
                    occasion=excluded.occasion,
                    event_date=excluded.event_date,
                    packs_count=excluded.packs_count,
                    eating_time=excluded.eating_time,
                    delivery_date=excluded.delivery_date,
                    delivery_time_from=excluded.delivery_time_from,
                    delivery_type=excluded.delivery_type,
                    delivery_address=excluded.delivery_address,
                    delivery_postal_code=excluded.delivery_postal_code,
                    menu_group=excluded.menu_group,
                    menu=excluded.menu,
                    state_json=excluded.state_json,
                    validation_status=excluded.validation_status,
                    updated_at=excluded.updated_at
                """,
                values,
            )
            if record_event:
                connection.execute(
                    "INSERT INTO draft_events (session_id, message, state_json, created_at) VALUES (?, ?, ?, ?)",
                    (session_id, message, encoded, now),
                )

