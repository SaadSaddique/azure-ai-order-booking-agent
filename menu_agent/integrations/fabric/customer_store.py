"""Customer IDs and resumable conversations on Fabric.

The Fabric twin of ``SqliteCustomerSessionStore``: the same methods and the same rules, on
``dbo.stg_menu_agent_customer`` and ``dbo.stg_menu_agent_session``. Each turn is written by
``MenuAgentStore.save_checkpoint``; this class reads sessions and changes their lifecycle.

Returned rows look like the SQLite store's: JSON columns parsed, dates as ISO text in UTC.
"""

from __future__ import annotations

import json
import secrets
from datetime import UTC, datetime
from typing import Any

from menu_agent.integrations.storage.sqlite_backend import (
    MY_ORDERS_SHOWN,
    OPEN_STATUSES,
    PROCESSED_IDS_KEPT,
    SESSION_STATUSES,
    check_cso_fields,
    has_details,
    new_customer_code,
    session_summary,
)

from .connection import FabricConnectionError, FabricRepository
from .menu_agent_store import MenuAgentStore

CUSTOMER_TABLE = "[dbo].[stg_menu_agent_customer]"
SESSION_TABLE = "[dbo].[stg_menu_agent_session]"
_OPEN = ", ".join(f"'{status}'" for status in OPEN_STATUSES)  # fixed values, not user input


class CustomerExistsError(RuntimeError):
    """The WhatsApp number already has a customer (another delivery created it a moment ago)."""


def _duplicate(error: BaseException) -> bool:
    """A unique-key clash (SQL Server 2627 / 2601, SQLSTATE 23000), however it was wrapped."""
    seen: BaseException | None = error
    while seen is not None:
        text = str(seen)
        if "2627" in text or "2601" in text or "23000" in text:
            return True
        seen = seen.__cause__
    return False


def _text(value: Any) -> Any:
    if isinstance(value, datetime):
        moment = value if value.tzinfo else value.replace(tzinfo=UTC)
        return moment.astimezone(UTC).isoformat(timespec="seconds")
    return value


def _row(cursor: Any) -> dict[str, Any] | None:
    found = cursor.fetchone()
    if found is None:
        return None
    names = [part[0] for part in cursor.description]
    return {name: _text(value) for name, value in zip(names, found, strict=True)}


def _session(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    for column in ("state_json", "conversation_json", "processed_message_ids"):
        row[column] = json.loads(row.get(column) or "[]")
    return row


class FabricCustomerSessionStore:
    def __init__(self, repository: FabricRepository | None = None) -> None:
        self.repository = repository or FabricRepository()

    def _one(self, sql: str, *params: Any) -> dict[str, Any] | None:
        with self.repository.transaction() as connection:
            cursor = connection.cursor()
            cursor.execute(sql, params)
            return _row(cursor)

    def _write(self, sql: str, *params: Any) -> None:
        with self.repository.transaction() as connection:
            connection.cursor().execute(sql, params)

    # Customers ------------------------------------------------------------

    def create_customer(self, *, phone_hash: str, customer_name: str | None = None) -> dict[str, Any]:
        """the customer of a WhatsApp number (its keyed hash), with an internal WA- code."""
        for _ in range(5):  # a clash between two random codes is very unlikely; try again if it happens
            try:
                with self.repository.transaction() as connection:
                    cursor = connection.cursor()
                    cursor.execute(
                        f"INSERT INTO {CUSTOMER_TABLE} ([customer_code], [customer_name], [phone_hash], [status], "
                        "[created_at], [updated_at]) OUTPUT INSERTED.* "
                        "VALUES (?, ?, ?, 'ACTIVE', SYSUTCDATETIME(), SYSUTCDATETIME())",
                        (new_customer_code(), customer_name, phone_hash))
                    created = _row(cursor)
            except FabricConnectionError as error:
                if not _duplicate(error):
                    raise
                if self._customer_row(phone_hash) is not None:
                    raise CustomerExistsError(phone_hash[:8]) from error
                continue
            if created is None:
                raise RuntimeError("Fabric customer insert did not return the customer.")
            return created
        raise RuntimeError("Could not issue a unique customer code.")

    def _customer_row(self, phone_hash: str) -> dict[str, Any] | None:
        return self._one(f"SELECT * FROM {CUSTOMER_TABLE} WHERE [phone_hash] = ?", phone_hash)

    def customer_for_phone(self, phone_hash: str | None, *, create: bool = False,
                           customer_name: str | None = None) -> dict[str, Any] | None:
        """the active customer for a WhatsApp number's hash; ``create``: a new one when there is none.
        None without a hash, or for a blocked or deleted customer."""
        if not phone_hash:
            return None
        row = self._customer_row(phone_hash)
        if row is not None:
            return row if row["status"] == "ACTIVE" else None
        if not create:
            return None
        try:
            return self.create_customer(customer_name=customer_name, phone_hash=phone_hash)
        except CustomerExistsError:  # created a moment ago by another delivery from the same number
            return self.customer_for_phone(phone_hash)

    def update_customer(self, customer_id: int, **fields: Any) -> None:
        allowed = {"customer_name", "status"}  # status: ACTIVE / BLOCKED / DELETED
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"Not a customer field: {', '.join(sorted(unknown))}")
        assignments = "".join(f"[{name}] = ?, " for name in fields)
        self._write(f"UPDATE {CUSTOMER_TABLE} SET {assignments}[updated_at] = SYSUTCDATETIME() "
                    "WHERE [customer_id] = ?", *fields.values(), customer_id)

    # Sessions -------------------------------------------------------------

    def load_session(self, session_id: str) -> dict[str, Any] | None:
        return _session(self._one(f"SELECT * FROM {SESSION_TABLE} WHERE [session_id] = ?", session_id))

    def open_session_for_customer(self, customer_id: int, *, exclude_session_id: str | None = None
                                  ) -> dict[str, Any] | None:
        """The customer's latest unfinished, unexpired conversation (any channel), or None."""
        return _session(self._one(
            f"SELECT TOP (1) * FROM {SESSION_TABLE} WHERE [customer_id] = ? AND [session_status] IN ({_OPEN}) "
            "AND [handoff_status] IS NULL AND [expires_at] > SYSUTCDATETIME() AND [session_id] <> ? "
            "ORDER BY [updated_at] DESC", customer_id, exclude_session_id or ""))

    def active_session_for_channel_user(self, channel: str, channel_user_hash: str) -> dict[str, Any] | None:
        """The conversation a WhatsApp number is in right now, or None: only the number's latest conversation
        counts, and only while it is ACTIVE and unexpired (fix)."""
        latest = _session(self._one(
            f"SELECT TOP (1) *, CASE WHEN [expires_at] > SYSUTCDATETIME() THEN 1 ELSE 0 END AS [_open] "
            f"FROM {SESSION_TABLE} WHERE [channel] = ? AND [channel_user_hash] = ? "
            "ORDER BY [updated_at] DESC, [created_at] DESC", channel, channel_user_hash))
        if latest is None or latest.pop("_open") != 1 or latest["session_status"] != "ACTIVE":
            return None
        return latest

    def first_delivery(self, session_id: str, message_id: str) -> bool:
        """Record a channel message id; False when it was already handled (Meta can deliver twice)."""
        with self.repository.transaction() as connection:
            cursor = connection.cursor()
            cursor.execute(f"SELECT [processed_message_ids] FROM {SESSION_TABLE} WITH (UPDLOCK, ROWLOCK) "
                           "WHERE [session_id] = ?", (session_id,))
            row = cursor.fetchone()
            if row is None:
                return True
            seen = json.loads(row[0] or "[]")
            if message_id in seen:
                return False
            cursor.execute(f"UPDATE {SESSION_TABLE} SET [processed_message_ids] = ? WHERE [session_id] = ?",
                           (json.dumps([*seen, message_id][-PROCESSED_IDS_KEPT:]), session_id))
            return True

    def set_session_status(self, session_id: str, session_status: str) -> None:
        if session_status not in SESSION_STATUSES:
            raise ValueError(f"Unknown session status: {session_status}")
        self._write(f"UPDATE {SESSION_TABLE} SET [session_status] = ?, [updated_at] = SYSUTCDATETIME() "
                    "WHERE [session_id] = ?", session_status, session_id)

    def set_aside_copy(self, state: dict[str, Any], *, context: dict[str, Any]) -> str:
        """the order in progress, saved as its own set-aside conversation (no ``channel_user_hash``, so it
        is never taken for the number's current conversation)."""
        prefix = "whatsapp" if context.get("channel") == "WHATSAPP" else "session"
        session_id = f"{prefix}-{secrets.token_hex(16)}"
        given = {key: value for key, value in context.items() if key != "channel_user_hash"}
        MenuAgentStore(self.repository).save_checkpoint(session_id, state, "", "", context=given)
        self.set_session_status(session_id, "SET_ASIDE")
        return session_id

    def mark_handed_off(self, session_id: str, handoff_status: str = "SUBMITTED") -> None:
        """Lock the conversation: after handoff the Menu Agent changes nothing."""
        self._write(f"UPDATE {SESSION_TABLE} SET [session_status] = 'HANDED_OFF', [handoff_status] = ?, "
                    "[updated_at] = SYSUTCDATETIME() WHERE [session_id] = ?", handoff_status, session_id)

    def set_cso_state(self, session_id: str, **fields: Any) -> bool:
        """the CSO handoff columns (db/fabric/006), as ``SqliteCustomerSessionStore.set_cso_state``. Times are
        stored as UTC; ``updated_at`` is left alone. False when the session has no row yet."""
        check_cso_fields(fields)
        values = [value.astimezone(UTC).replace(tzinfo=None) if isinstance(value, datetime) and value.tzinfo
                  else value for value in fields.values()]
        with self.repository.transaction() as connection:
            cursor = connection.cursor()
            cursor.execute(f"UPDATE {SESSION_TABLE} SET {', '.join(f'[{n}] = ?' for n in fields)} "
                           "WHERE [session_id] = ?", (*values, session_id))
            return cursor.rowcount > 0

    def cso_sessions(self, statuses: tuple[str, ...] = ("invited", "active")) -> list[dict[str, Any]]:
        """the conversations whose CSO handoff is in ``statuses``, oldest invite first."""
        with self.repository.transaction() as connection:
            cursor = connection.cursor()
            cursor.execute(
                "SELECT [session_id], [channel_user_hash], [cso_status], [cso_actor_id], [cso_reason], "
                f"[cso_invited_at], [cso_joined_at], [state_json] FROM {SESSION_TABLE} "
                f"WHERE [cso_status] IN ({', '.join('?' for _ in statuses)}) ORDER BY [cso_invited_at]", statuses)
            names = [part[0] for part in cursor.description]
            rows = [{name: _text(value) for name, value in zip(names, found, strict=True)}
                    for found in cursor.fetchall()]
        for row in rows:
            row["state_json"] = json.loads(row.get("state_json") or "{}")
        return rows

    def orders_for_customer(self, customer_id: int, *, limit: int = MY_ORDERS_SHOWN,
                            exclude_session_id: str | None = None, offset: int = 0) -> list[dict[str, Any]]:
        """The customer's latest orders, newest first, as the SQLite store gives them. The booking reference is
        the order's MA- number, kept in the session's state (``fabric_order_id``)."""
        with self.repository.transaction() as connection:
            cursor = connection.cursor()
            cursor.execute(
                f"SELECT [session_id], [session_status], [state_json] FROM {SESSION_TABLE} WHERE [customer_id] = ? "
                f"AND ([handoff_status] IS NOT NULL OR ([session_status] IN ({_OPEN}) "
                "AND [expires_at] > SYSUTCDATETIME() AND [session_id] <> ?)) "
                "ORDER BY [updated_at] DESC, [created_at] DESC", (customer_id, exclude_session_id or ""))
            rows = cursor.fetchall()
        orders: list[dict[str, Any]] = []
        skipped = 0
        for session_id, session_status, state_json in rows:
            state = json.loads(state_json or "{}")
            confirmed = session_status == "HANDED_OFF"
            if not confirmed and not has_details(state):
                continue
            if skipped < offset:
                skipped += 1
                continue
            reference = state.get("fabric_order_id")
            orders.append({"session_id": session_id, "confirmed": confirmed,
                           "booking_reference": str(reference) if confirmed and reference else None,
                           "summary": session_summary(state), "stage": state.get("stage"), "state": state})
            if len(orders) == limit:
                break
        return orders
