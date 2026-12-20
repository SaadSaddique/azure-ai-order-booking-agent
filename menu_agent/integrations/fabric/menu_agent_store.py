"""Durable session and draft checkpoints for the Menu Agent."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from ...domain import pricing
from ...domain.catalogue import MENU_PICKS
from .connection import FabricRepository

# the draft's follow-up columns (db/fabric/003), filled the same way in SQLite and Fabric.
DRAFT_FOLLOW_UP_COLUMNS = (
    "customer_id", "channel", "source_order_no", "budget_per_pax_from", "budget_per_pax_to", "recommended_menu_id",
    "estimate_subtotal", "estimate_delivery_fee", "estimate_extra_delivery_charge", "estimate_gst", "estimate_total",
    "currency_code",
)
CURRENCY = "SGD"
# Who and where a session is; shared with the SQLite store (sqlite_backend imports these).
SESSION_CONTEXT_FIELDS = ("channel", "customer_id", "channel_user_hash", "actor_role", "actor_id")
SESSION_DAYS = 30                    # a draft stays resumable this long after its last message
_NUMBER = re.compile(r"\d+(?:\.\d+)?")


def _budget(value: Any) -> tuple[Decimal | None, Decimal | None]:
    """"20" -> (20, 20); "20-25" or "$20 to $25 per guest" -> (20, 25); nothing usable -> (None, None)."""
    numbers = [Decimal(n) for n in _NUMBER.findall(str(value or "").replace(",", ""))]
    if not numbers:
        return None, None
    return min(numbers[:2]), max(numbers[:2])


def _recommended_menu(state: Mapping[str, Any]) -> str | None:
    """The top menu of the last recommendation shown (``menu_picks_shown``: picks in rank order)."""
    shown = state.get(MENU_PICKS)
    picks = shown.get("picks") if isinstance(shown, Mapping) else None
    if picks and isinstance(picks[0], (list, tuple)) and picks[0]:
        return str(picks[0][0])
    return None


def draft_follow_up(state: Mapping[str, Any], *, channel: str | None = None,
                    customer_id: Any = None) -> dict[str, Any]:
    """The 12 follow-up values of one draft. ``channel`` / ``customer_id``: the session's, when known (else the
    state's customer). The estimate is the one the review and the booking system get (``pricing.estimate``)."""
    estimate = pricing.estimate(dict(state))
    low, high = _budget(state.get("budget_per_pax"))
    customer = customer_id if customer_id is not None else state.get("customer_id")
    return {
        "customer_id": int(customer) if isinstance(customer, int) or str(customer or "").isdigit() else None,
        "channel": str(channel).upper() if channel else None,
        "source_order_no": state.get("fabric_order_id") or None,  # the MA- number, set when the order is confirmed
        "budget_per_pax_from": low,
        "budget_per_pax_to": high,
        "recommended_menu_id": _recommended_menu(state),
        "estimate_subtotal": estimate.subtotal if estimate else None,
        "estimate_delivery_fee": estimate.delivery_fee if estimate else None,
        "estimate_extra_delivery_charge": estimate.no_lift_surcharge if estimate else None,
        "estimate_gst": estimate.gst if estimate else None,
        "estimate_total": estimate.total if estimate else None,
        "currency_code": CURRENCY if estimate else None,
    }


def append_messages(existing: Any, *entries: dict[str, Any], kept: int = 100) -> str:
    """a conversation's JSON list (``conversation_json``) with ``entries`` added; the last ``kept`` stay."""
    try:
        messages = json.loads(existing) if isinstance(existing, str) and existing else list(existing or [])
        if not isinstance(messages, list):
            messages = []
    except (TypeError, ValueError):
        messages = []
    messages.extend(entries)
    return json.dumps(messages[-kept:], default=str, ensure_ascii=False)


class MenuAgentStore:
    """Persist validated conversation checkpoints without creating orders."""

    SESSION_SELECT_SQL = (
        "SELECT [conversation_json] FROM [dbo].[stg_menu_agent_session] "
        "WHERE [session_id] = ?"
    )
    # One draft per session, the latest (as in SQLite): a confirmed draft stays the session's draft.
    DRAFT_SELECT_SQL = (
        "SELECT TOP (1) [draft_id] FROM [dbo].[stg_menu_agent_draft] "
        "WHERE [session_id] = ? ORDER BY [draft_id] DESC"
    )

    def __init__(self, repository: FabricRepository | None = None) -> None:
        self.repository = repository or FabricRepository()

    @staticmethod
    def _json(value: Any) -> str:
        return json.dumps(value, default=str, ensure_ascii=False)

    @staticmethod
    def _missing_fields(state: dict[str, Any]) -> list[str]:
        required = [
            ("order_type", "order type"),
            ("contact_type", "contact type"),
            ("customer_name", "customer name"),
            ("customer_email", "customer email"),
            ("event_date", "event date"),
            ("packs_count", "guest count"),
            ("delivery_type", "delivery type"),
            ("menu_group", "menu group"),
            ("menu", "menu"),
        ]
        missing = [label for key, label in required if state.get(key) in (None, "")]
        if state.get("delivery_type") == "DELIVERY" and not state.get("delivery_address"):
            missing.append("delivery address")
        if state.get("stage") in {"dish", "addon"}:
            missing.append("menu items")
        return missing

    @staticmethod
    def _conversation(existing: Any, user_message: str, assistant_message: str) -> str:
        try:
            messages = json.loads(existing) if existing else []
            if not isinstance(messages, list):
                messages = []
        except (TypeError, ValueError):
            messages = []
        messages.extend([
            {"role": "user", "content": user_message},
            {"role": "assistant", "content": assistant_message},
        ])
        return MenuAgentStore._json(messages[-100:])

    def save_checkpoint(
        self,
        session_id: str,
        state: dict[str, Any],
        user_message: str,
        assistant_message: str,
        *,
        context: dict[str, Any] | None = None,
    ) -> int:
        """One turn into ``stg_menu_agent_session`` and its draft, in one transaction; the same rules as
        ``SqliteMenuAgentStore.save_checkpoint``: the turn moves the session's expiry
        forward; ``context`` (channel, customer_id, channel_user_hash, actor_role, actor_id) sets who and where; the
        draft takes the session's channel and customer; a session that was handed off is not changed (``PermissionError``)."""
        missing = self._missing_fields(state)
        ready = state.get("stage") == "complete"
        confirmed = state.get("order_status") == "CONFIRMED"
        session_status = "CONFIRMED" if confirmed else ("READY_FOR_CONFIRMATION" if ready else "ACTIVE")
        draft_status = "CONFIRMED" if confirmed else ("READY_FOR_CONFIRMATION" if ready else "INCOMPLETE")
        given = {key: value for key, value in (context or {}).items() if value is not None}
        unknown = set(given) - set(SESSION_CONTEXT_FIELDS)
        if unknown:
            raise ValueError(f"Not a session context field: {', '.join(sorted(unknown))}")
        expires = (datetime.now(UTC) + timedelta(days=SESSION_DAYS)).replace(tzinfo=None, microsecond=0)
        extra = {"expires_at": expires, **given}
        state_json = self._json(state)
        locked = False
        draft_id = 0

        with self.repository.transaction() as connection:
            cursor = connection.cursor()
            cursor.execute(
                "SELECT [conversation_json], [handoff_status] FROM [dbo].[stg_menu_agent_session] "
                "WHERE [session_id] = ?", (session_id,))
            row = cursor.fetchone()
            if row and row[1]:
                locked = True  # raised after the transaction: an error inside it would read as a failure
            else:
                conversation_json = self._conversation(row[0] if row else "[]", user_message, assistant_message)
                if row:
                    cursor.execute(
                        "UPDATE [dbo].[stg_menu_agent_session] SET [customer_key] = ?, [status] = ?, "
                        "[current_stage] = ?, [last_user_message] = ?, [last_assistant_message] = ?, "
                        "[conversation_json] = ?, [state_json] = ?, "
                        + "".join(f"[{name}] = ?, " for name in extra)
                        + "[version_no] = [version_no] + 1, [updated_at] = SYSUTCDATETIME() WHERE [session_id] = ?",
                        (state.get("customer_email"), session_status, state.get("stage", ""), user_message,
                         assistant_message, conversation_json, state_json, *extra.values(), session_id))
                else:
                    columns = ("session_id", "customer_key", "status", "current_stage", "last_user_message",
                               "last_assistant_message", "conversation_json", "state_json", "session_status",
                               "processed_message_ids", *extra)
                    cursor.execute(
                        f"INSERT INTO [dbo].[stg_menu_agent_session] ({', '.join(f'[{c}]' for c in columns)}, "
                        "[version_no], [created_at], [updated_at]) "
                        f"VALUES ({', '.join('?' for _ in columns)}, 1, SYSUTCDATETIME(), SYSUTCDATETIME())",
                        (session_id, state.get("customer_email"), session_status, state.get("stage", ""),
                         user_message, assistant_message, conversation_json, state_json, "ACTIVE", "[]",
                         *extra.values()))

                # The draft takes the session's own channel and customer (as in SQLite).
                cursor.execute("SELECT [channel], [customer_id] FROM [dbo].[stg_menu_agent_session] "
                               "WHERE [session_id] = ?", (session_id,))
                session = cursor.fetchone()
                channel, customer_id = (session[0], session[1]) if session else (None, None)
                cursor.execute(self.DRAFT_SELECT_SQL, (session_id,))
                draft_row = cursor.fetchone()
                draft_values = self._draft_values(session_id, state, missing, draft_status, channel, customer_id)
                if draft_row:
                    draft_id = int(draft_row[0])
                    update_columns = [column for column in draft_values if column != "session_id"]
                    assignments = ", ".join(f"[{column}] = ?" for column in update_columns)
                    cursor.execute(
                        f"UPDATE [dbo].[stg_menu_agent_draft] SET {assignments}, "
                        "[confirmed_at] = CASE WHEN ? = 1 THEN SYSUTCDATETIME() END, "
                        "[version_no] = [version_no] + 1, [updated_at] = SYSUTCDATETIME() WHERE [draft_id] = ?",
                        (*(draft_values[column] for column in update_columns), int(confirmed), draft_id),
                    )
                else:
                    insert_columns = tuple(draft_values)
                    cursor.execute(
                        f"INSERT INTO [dbo].[stg_menu_agent_draft] ({', '.join(f'[{c}]' for c in insert_columns)}) "
                        f"OUTPUT INSERTED.[draft_id] VALUES ({', '.join('?' for _ in insert_columns)})",
                        tuple(draft_values[column] for column in insert_columns),
                    )
                    inserted = cursor.fetchone()
                    if inserted is None:
                        raise RuntimeError("Fabric draft insert did not return a draft identifier.")
                    draft_id = int(inserted[0])
        if locked:
            raise PermissionError("This order was handed off; the Menu Agent no longer changes it.")
        return draft_id

    def append_conversation(self, session_id: str, *entries: dict[str, Any]) -> bool:
        """messages of a CSO chat added to the session's conversation without a turn of the agent (as
        ``SqliteMenuAgentStore.append_conversation``). False when there is no row yet or the order was handed off."""
        with self.repository.transaction() as connection:
            cursor = connection.cursor()
            cursor.execute("SELECT [conversation_json], [handoff_status] FROM [dbo].[stg_menu_agent_session] "
                           "WITH (UPDLOCK, ROWLOCK) WHERE [session_id] = ?", (session_id,))
            row = cursor.fetchone()
            if row is None or row[1]:
                return False
            cursor.execute("UPDATE [dbo].[stg_menu_agent_session] SET [conversation_json] = ? WHERE [session_id] = ?",
                           (append_messages(row[0], *entries), session_id))
            return True

    def _draft_values(self, session_id: str, state: dict[str, Any], missing: list[str], draft_status: str,
                      channel: Any, customer_id: Any) -> dict[str, Any]:
        return {
            "session_id": session_id,
            "draft_status": draft_status,
            **{column: state.get(column) for column in (
                "order_type", "contact_type", "customer_name", "customer_email", "customer_source_code",
                "billing_attention", "billing_phone", "billing_mobile", "billing_address", "billing_postal_code",
                "billing_country", "occasion", "event_date", "packs_count", "eating_time", "delivery_date",
                "delivery_time_from", "delivery_time_to", "delivery_type", "delivery_address",
                "delivery_postal_code", "delivery_attention", "delivery_phone", "lift_available",
                "parking_available", "setup_required", "special_instruction")},
            "menu_group_id": state.get("menu_group"),
            "menu_id": state.get("menu"),
            "selected_dishes_json": self._json(state.get("dishes") or []),
            "selected_addons_json": self._json(state.get("addons") or []),
            "missing_fields_json": self._json(missing),
            "validation_status": draft_status,
            **draft_follow_up(state, channel=channel, customer_id=customer_id),
        }
