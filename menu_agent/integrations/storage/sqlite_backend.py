"""Local SQLite development backend (no Fabric).

Enabled by ``MENU_AGENT_STORAGE_BACKEND=sqlite``; the file is
``MENU_AGENT_SQLITE_PATH`` (default ``data/local_catalogue_and_orders.db``: the full
``dev_erp_reference`` copied from Fabric on by ``sqlite/load_app_catalogue.py``;
the CSV ``archive/catalogue_csv_1490_rows_2026-10-29.db`` and synthetic ``archive/catalogue_synthetic_30_rows_2026-10-24.db`` are kept). It mirrors
the five DEV tables by their exact names and columns (read-only
metadata):

* ``dev_erp_reference``   catalogue (composite primary key)
* ``stg_menu_agent_session`` / ``stg_menu_agent_draft``   booking input (checkpoints)
* ``dev_booking_order`` / ``dev_booking_order_line``     confirmed bookings

Local fixes over the DEV design (documented in next-stage ``03``):

* ``source_order_no`` is unique only when NOT NULL (DEV: one NULL blocks every
  other insert, S-1) and is filled with a local booking reference;
* ``idempotency_key`` (local column) is UNIQUE, so a retried confirmation
  returns the existing order instead of a duplicate;
* ``review_version`` and ``booking_reference`` are stored (local columns);
* a ``MENU`` line and line quantities are configurable (decisions pending).

Catalogue seed: synthetic by default. ``MENU_AGENT_SQLITE_SEED=csv`` loads
``MENU_AGENT_SQLITE_SEED_CSV`` (a ``stg_erp_reference`` export; default
``data/seed_catalogue_top1500.csv``) into an empty database instead. The export has
no ``is_public`` column, so "active means public" is assumed (decision CQ-D2).

Nothing here talks to Fabric, STG or any production database.
"""

from __future__ import annotations

import csv
import json
import os
import secrets
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from menu_agent.domain.order_number import new_order_number
from menu_agent.integrations.fabric.booking_order_mapper import map_validated_state
from menu_agent.integrations.fabric.menu_agent_store import (
    DRAFT_FOLLOW_UP_COLUMNS,
    SESSION_CONTEXT_FIELDS,
    SESSION_DAYS,
    MenuAgentStore,
    append_messages,
    draft_follow_up,
)
from menu_agent.services.submission import (
    DefinitiveSubmissionFailure,
    SubmissionRequest,
)

from ...domain import pricing
from ...domain.catalogue import original_label
from .synthetic_catalogue import DISHES, GROUPS, MENUS

SCHEMA_VERSION = 1
DEFAULT_PATH = "data/local_catalogue_and_orders.db"  # full Fabric catalogue (was archive/catalogue_csv_1490_rows_2026-10-29.db)


def sqlite_backend_enabled() -> bool:
    return os.getenv("MENU_AGENT_STORAGE_BACKEND", "").strip().lower() == "sqlite"


def fabric_backend_enabled() -> bool:
    """catalogue, sessions, drafts and customers live on Fabric; the local SQLite
    file keeps only the agent's order bookkeeping (MA- numbers, confirm-once guard, hand-off queue)."""
    return os.getenv("MENU_AGENT_STORAGE_BACKEND", "").strip().lower() == "fabric"


def sqlite_path(base_dir: Path | None = None) -> Path:
    configured = os.getenv("MENU_AGENT_SQLITE_PATH", "").strip()
    path = Path(configured) if configured else Path(DEFAULT_PATH)
    return path if path.is_absolute() or base_dir is None else base_dir / path


_INTEGER = {"order_version", "pax", "lift_landing", "row_version_no", "lift_available", "parking_available",
            "setup_required", "order_id", "line_no", "system_generated", "active_flag", "packs_count"}
_NUMERIC = {"overall_confidence", "subtotal", "delivery_charge", "extra_delivery_charge", "discount_amount",
            "gst_amount", "amount_paid", "grand_total", "quantity", "unit_price", "line_total", "confidence"}


def _type(column: str) -> str:
    return "INTEGER" if column in _INTEGER else "NUMERIC" if column in _NUMERIC else "TEXT"


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


# --------------------------------------------------------------------------
# Schema (exact DEV names and columns; "!" = NOT NULL in DEV)
# --------------------------------------------------------------------------

_REFERENCE = """
CREATE TABLE IF NOT EXISTS dev_erp_reference (
    reference_domain TEXT NOT NULL, reference_code TEXT NOT NULL, external_id TEXT NOT NULL,
    reference_label TEXT NOT NULL, parent_code TEXT NOT NULL, price NUMERIC, uom TEXT,
    active_flag INTEGER NOT NULL, effective_from TEXT, effective_to TEXT, source_updated_at TEXT,
    fabric_refreshed_at TEXT NOT NULL, extra_attributes TEXT, is_public INTEGER NOT NULL,
    reference_label_2 TEXT,
    PRIMARY KEY (reference_domain, reference_code, parent_code)
);
CREATE INDEX IF NOT EXISTS IX_dev_erp_reference_domain_code ON dev_erp_reference (reference_domain, reference_code);
CREATE INDEX IF NOT EXISTS IX_dev_erp_reference_domain_parent ON dev_erp_reference (reference_domain, parent_code);
"""

_SESSION = """
CREATE TABLE IF NOT EXISTS stg_menu_agent_session (
    session_id TEXT PRIMARY KEY, customer_key TEXT, status TEXT NOT NULL, current_stage TEXT NOT NULL,
    last_user_message TEXT, last_assistant_message TEXT, conversation_json TEXT NOT NULL,
    state_json TEXT NOT NULL, version_no INTEGER NOT NULL, created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL, expires_at TEXT
);
"""

DRAFT_COLUMNS = (
    "session_id", "draft_status", "order_type", "contact_type", "customer_name", "customer_email",
    "customer_source_code", "billing_attention", "billing_phone", "billing_mobile", "billing_address",
    "billing_postal_code", "billing_country", "occasion", "event_date", "packs_count", "eating_time",
    "delivery_date", "delivery_time_from", "delivery_time_to", "delivery_type", "delivery_address",
    "delivery_postal_code", "delivery_attention", "delivery_phone", "lift_available", "parking_available",
    "setup_required", "special_instruction", "menu_group_id", "menu_id", "selected_dishes_json",
    "selected_addons_json", "missing_fields_json", "validation_status",
)
_DRAFT = f"""
CREATE TABLE IF NOT EXISTS stg_menu_agent_draft (
    draft_id INTEGER PRIMARY KEY AUTOINCREMENT,
    {", ".join(f"{c} {_type(c)}" + (" NOT NULL" if c in {"session_id", "draft_status", "selected_dishes_json",
                                               "selected_addons_json", "missing_fields_json",
                                               "validation_status"} else "") for c in DRAFT_COLUMNS)},
    version_no INTEGER NOT NULL DEFAULT 1, confirmed_at TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
    FOREIGN KEY (session_id) REFERENCES stg_menu_agent_session (session_id)
);
CREATE INDEX IF NOT EXISTS IX_stg_menu_agent_draft_session ON stg_menu_agent_draft (session_id);
"""

ORDER_COLUMNS = (
    "correlation_id", "order_version", "source_order_no", "source_channel", "order_type", "status",
    "overall_confidence", "validation_status", "assigned_to", "last_validation_run_id", "last_validation_at",
    "erp_customer_id", "contact_type", "company_group", "company_group_type", "prefix_method", "customer_name",
    "billing_attention", "customer_email", "billing_phone", "billing_mobile", "billing_address",
    "billing_block_no", "billing_building_name", "billing_floor_no", "billing_unit_no", "billing_postal_code",
    "billing_country", "customer_source_code", "occasion_code", "event_date", "delivery_date",
    "delivery_time_from", "delivery_time_to", "eating_time", "delivery_type", "pax", "delivery_attention",
    "delivery_phone", "delivery_address", "delivery_block_no", "delivery_building_name", "delivery_floor_no",
    "delivery_unit_no", "delivery_postal_code", "delivery_country", "lift_available", "lift_landing",
    "parking_available", "setup_required", "special_instruction", "po_no", "reference_no", "promo_code",
    "pay_type", "pay_reference", "payment_transaction_ref", "subtotal", "delivery_charge",
    "extra_delivery_charge", "discount_amount", "gst_amount", "amount_paid", "grand_total", "currency_code",
    "row_version_no", "updated_by", "completed_at", "retention_expiry_date", "archive_status", "archived_at",
)
_ORDER_NOT_NULL = {"order_version", "source_channel", "order_type", "status", "overall_confidence",
                   "validation_status", "customer_name", "customer_email", "subtotal", "delivery_charge",
                   "extra_delivery_charge", "amount_paid", "grand_total", "currency_code", "row_version_no",
                   "updated_by", "archive_status"}
_ORDER = f"""
CREATE TABLE IF NOT EXISTS dev_booking_order (
    order_id INTEGER PRIMARY KEY AUTOINCREMENT,
    {", ".join(f"{c} {_type(c)}" + (" NOT NULL" if c in _ORDER_NOT_NULL else "") for c in ORDER_COLUMNS)},
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
    idempotency_key TEXT, review_version TEXT, booking_reference TEXT
);
CREATE INDEX IF NOT EXISTS IX_dev_booking_order_correlation_id ON dev_booking_order (correlation_id);
CREATE UNIQUE INDEX IF NOT EXISTS UX_dev_booking_order_source_order_no
    ON dev_booking_order (source_order_no) WHERE source_order_no IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS UX_dev_booking_order_idempotency_key
    ON dev_booking_order (idempotency_key) WHERE idempotency_key IS NOT NULL;
"""

LINE_COLUMNS = (
    "order_id", "line_no", "line_type", "menu_group_id", "menu_id", "item_id", "erp_item_id", "description",
    "quantity", "uom", "unit_price", "discount_amount", "gst_amount", "line_total", "confidence", "source_type",
    "system_generated", "rule_id", "active_flag", "retention_expiry_date", "menu_note",
)
_LINE = f"""
CREATE TABLE IF NOT EXISTS dev_booking_order_line (
    order_line_id INTEGER PRIMARY KEY AUTOINCREMENT,
    {", ".join(f"{c} {_type(c)}" + (" NOT NULL" if c in {"order_id", "line_no", "line_type", "quantity",
                                                  "source_type"} else "") for c in LINE_COLUMNS)},
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
    FOREIGN KEY (order_id) REFERENCES dev_booking_order (order_id),
    UNIQUE (order_id, line_no)
);
"""

_MIGRATIONS = """
CREATE TABLE IF NOT EXISTS schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL);
"""

# customer IDs and resumable conversations. ``stg_menu_agent_customer`` is the one new table: the
# customer is told their ``customer_code`` and gives it on any channel to continue (decision: the ID
# works from anywhere; no phone or email is kept). Sessions stay in ``stg_menu_agent_session``, which gains the
# columns below (local columns, not in DEV yet); it is the only place a conversation is resumed from.
_CUSTOMER = """
CREATE TABLE IF NOT EXISTS stg_menu_agent_customer (
    customer_id INTEGER PRIMARY KEY AUTOINCREMENT, customer_code TEXT NOT NULL UNIQUE, customer_name TEXT,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
"""

# Added to stg_menu_agent_session (trimmed to what resuming needs). ``status`` keeps its DEV
# meaning (order progress: ACTIVE / READY_FOR_CONFIRMATION / CONFIRMED); ``session_status`` is the
# conversation's lifecycle. The web cookie key stays in ``session_access`` (data/chat_drafts_and_sessions.db). The
# order, event date and summary are read from ``state_json``; the booking order from its ``correlation_id``.
# Rows saved before these columns have no ``expires_at``, so they are never offered for resuming.
SESSION_EXTRA_COLUMNS = (
    ("customer_id", "INTEGER REFERENCES stg_menu_agent_customer (customer_id)"),
    ("channel", "TEXT NOT NULL DEFAULT 'WEB'"),         # WEB / WHATSAPP / VOICE / SALES_UI, latest used
    ("channel_user_hash", "TEXT"),                      # hashed WhatsApp number (WhatsApp only)
    ("actor_role", "TEXT NOT NULL DEFAULT 'CUSTOMER'"),  # CUSTOMER / SALES_MANAGER
    ("actor_id", "TEXT"),                               # Sales Manager's user id
    ("session_status", "TEXT NOT NULL DEFAULT 'ACTIVE'"),  # ACTIVE / SET_ASIDE / HANDED_OFF / COMPLETED / ...
    ("processed_message_ids", "TEXT NOT NULL DEFAULT '[]'"),  # recent WhatsApp ids: no double answers
    ("handoff_status", "TEXT"),                         # set = locked
    # a CSO joins the customer's WhatsApp chat (channels/whatsapp/cso.py). Separate from
    # ``handoff_status`` (the confirmed order's hand-off to the booking system).
    ("cso_status", "TEXT"),                             # none / invited / active / ended
    ("cso_actor_id", "TEXT"),                           # the CSO's the booking system user id
    ("cso_reason", "TEXT"),                             # customer_request / allergy / halal / stuck_step / ...
    ("cso_invited_at", "TEXT"),
    ("cso_joined_at", "TEXT"),
    ("cso_ended_at", "TEXT"),
    ("cso_involved", "INTEGER"),                        # 1 once a CSO has handled the chat (tracking)
    ("confirmed_by", "TEXT"),                           # ai / cso / customer (tracking)
)
# nobody types a customer ID or signs in inside the chat any more, so the
# wrong-ID pause columns go (dropped from existing local databases at start-up).
DROPPED_SESSION_COLUMNS = ("code_attempts", "code_locked_until")
_SESSION_INDEXES = """
CREATE INDEX IF NOT EXISTS IX_stg_menu_agent_session_customer
    ON stg_menu_agent_session (customer_id, session_status, updated_at);
CREATE INDEX IF NOT EXISTS IX_stg_menu_agent_session_channel_user
    ON stg_menu_agent_session (channel, channel_user_hash, session_status);
CREATE INDEX IF NOT EXISTS IX_stg_menu_agent_session_cso
    ON stg_menu_agent_session (cso_status, cso_actor_id);
"""
# the handoff columns a store may set (``set_cso_state``) and the values ``cso_status`` takes.
CSO_FIELDS = ("cso_status", "cso_actor_id", "cso_reason", "cso_invited_at", "cso_joined_at", "cso_ended_at",
              "cso_involved", "confirmed_by")
CSO_STATUSES = ("none", "invited", "active", "ended")
CSO_TIMES = ("cso_invited_at", "cso_joined_at", "cso_ended_at")


def check_cso_fields(fields: dict[str, Any]) -> None:
    unknown = set(fields) - set(CSO_FIELDS)
    if unknown:
        raise ValueError(f"Not a CSO field: {', '.join(sorted(unknown))}")
    if "cso_status" in fields and fields["cso_status"] not in CSO_STATUSES:
        raise ValueError(f"Unknown CSO status: {fields['cso_status']}")


# a WhatsApp customer is found by their number, not a typed ID. ``phone_hash`` is the
# number's keyed hash (``services.customer_session.channel_user_hash``, the same as the sessions'
# ``channel_user_hash``); the number itself is never stored. One customer per number (unique when set).
CUSTOMER_EXTRA_COLUMNS = (("phone_hash", "TEXT"),)
# Sales Managers sign in on the order UI , so their SM- rows and the email kept
# for the old chat sign-in are removed from existing local databases at start-up (``_remove_sales_managers``).
# ``preferences_consent`` was never set; dropped before the table goes to Fabric.
DROPPED_CUSTOMER_COLUMNS = ("customer_email", "preferences_consent")
OLD_SALES_MANAGER_PREFIX = "SM"
_CUSTOMER_INDEXES = """
CREATE UNIQUE INDEX IF NOT EXISTS UX_stg_menu_agent_customer_phone_hash
    ON stg_menu_agent_customer (phone_hash) WHERE phone_hash IS NOT NULL;
"""


def _add_customer_columns(db: sqlite3.Connection) -> None:
    present = {row[1] for row in db.execute("PRAGMA table_info(stg_menu_agent_customer)")}
    for name, definition in CUSTOMER_EXTRA_COLUMNS:
        if name not in present:
            db.execute(f"ALTER TABLE stg_menu_agent_customer ADD COLUMN {name} {definition}")
    db.executescript(_CUSTOMER_INDEXES)
    _remove_sales_managers(db)
    for name in DROPPED_CUSTOMER_COLUMNS:
        if name in present:
            db.execute(f"ALTER TABLE stg_menu_agent_customer DROP COLUMN {name}")
    _link_phone_numbers(db)


def _remove_sales_managers(db: sqlite3.Connection) -> int:
    """Migration (idempotent): delete the old chat sign-in's SM- customer rows. Their sessions keep
    ``actor_role`` SALES_MANAGER and ``actor_id`` and lose only the customer link. Returns the rows deleted."""
    pattern = OLD_SALES_MANAGER_PREFIX + "-%"
    db.execute("UPDATE stg_menu_agent_session SET customer_id = NULL WHERE customer_id IN "
               "(SELECT customer_id FROM stg_menu_agent_customer WHERE customer_code LIKE ?)", (pattern,))
    return db.execute("DELETE FROM stg_menu_agent_customer WHERE customer_code LIKE ?", (pattern,)).rowcount


def _link_phone_numbers(db: sqlite3.Connection) -> int:
    """Migration (idempotent): each WhatsApp number with sessions gets one customer. The customer of the
    number's latest session takes its hash, and the number's other WhatsApp sessions move to that customer, so
    "My orders" from the number shows them all. Returns numbers linked."""
    linked = 0
    hashes = db.execute(
        "SELECT channel_user_hash FROM stg_menu_agent_session WHERE channel = 'WHATSAPP' "
        "AND channel_user_hash IS NOT NULL AND customer_id IS NOT NULL GROUP BY channel_user_hash").fetchall()
    for (number_hash,) in hashes:
        owner = db.execute("SELECT customer_id FROM stg_menu_agent_customer WHERE phone_hash = ?",
                           (number_hash,)).fetchone()
        if owner is None:
            owner = db.execute(
                "SELECT c.customer_id FROM stg_menu_agent_session AS s "
                "JOIN stg_menu_agent_customer AS c ON c.customer_id = s.customer_id "
                "WHERE s.channel = 'WHATSAPP' AND s.channel_user_hash = ? AND c.status = 'ACTIVE' "
                "AND c.phone_hash IS NULL ORDER BY s.updated_at DESC, s.rowid DESC LIMIT 1",
                (number_hash,)).fetchone()
            if owner is None:
                continue
            db.execute("UPDATE stg_menu_agent_customer SET phone_hash = ?, updated_at = ? WHERE customer_id = ?",
                       (number_hash, _now(), owner[0]))
            linked += 1
        db.execute(
            "UPDATE stg_menu_agent_session SET customer_id = ? WHERE channel = 'WHATSAPP' AND channel_user_hash = ? "
            "AND customer_id IS NOT NULL AND customer_id <> ?", (owner[0], number_hash, owner[0]))
    return linked


# Fabric's ``reference_label_2`` (the catalogue's customer name).
REFERENCE_EXTRA_COLUMNS = (("reference_label_2", "TEXT"),)
# our own display names are gone; the catalogue's names are shown as they are.
DROPPED_REFERENCE_COLUMNS = ("display_label",)


def _add_reference_columns(db: sqlite3.Connection) -> None:
    present = {row[1] for row in db.execute("PRAGMA table_info(dev_erp_reference)")}
    for name, definition in REFERENCE_EXTRA_COLUMNS:
        if name not in present:
            db.execute(f"ALTER TABLE dev_erp_reference ADD COLUMN {name} {definition}")
    for name in DROPPED_REFERENCE_COLUMNS:
        if name in present:
            db.execute(f"ALTER TABLE dev_erp_reference DROP COLUMN {name}")


def _add_session_columns(db: sqlite3.Connection) -> None:
    present = {row[1] for row in db.execute("PRAGMA table_info(stg_menu_agent_session)")}
    for name, definition in SESSION_EXTRA_COLUMNS:
        if name not in present:
            db.execute(f"ALTER TABLE stg_menu_agent_session ADD COLUMN {name} {definition}")
    for name in DROPPED_SESSION_COLUMNS:
        if name in present:
            db.execute(f"ALTER TABLE stg_menu_agent_session DROP COLUMN {name}")
    db.executescript(_SESSION_INDEXES)


# the local tables carry the Fabric names (db/fabric/001-003), so the switch to Fabric
# is a setting, not a rename. Existing local databases are renamed at start-up; rows, IDs and links are kept.
RENAMED_TABLES = (
    ("menu_agent_customer", "stg_menu_agent_customer"),
    ("dev_menu_agent_session", "stg_menu_agent_session"),
    ("dev_menu_agent_draft", "stg_menu_agent_draft"),
)
OLD_INDEXES = ("IX_dev_menu_agent_draft_session", "IX_dev_menu_agent_session_customer",
               "IX_dev_menu_agent_session_channel_user", "UX_menu_agent_customer_phone_hash")
RENAME_BACKUP_SUFFIX = ".before-stg-rename.db"

# the draft columns db/fabric/003 added on Fabric, for following up unfinished orders, filled on every turn
# (``draft_follow_up``): the local table matches Fabric's 52 columns.
_FOLLOW_UP_TYPES = {"customer_id": "INTEGER", "channel": "TEXT", "source_order_no": "TEXT",
                    "recommended_menu_id": "TEXT", "currency_code": "TEXT"}  # the others: amounts
DRAFT_EXTRA_COLUMNS = tuple((name, _FOLLOW_UP_TYPES.get(name, "NUMERIC")) for name in DRAFT_FOLLOW_UP_COLUMNS)


def _tables(db: sqlite3.Connection) -> set[str]:
    return {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def _rows(db: sqlite3.Connection, table: str) -> int:
    return db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def _rename_to_fabric_names(path: Path) -> list[str]:
    """Migration (idempotent): rename the old local tables to the Fabric names. A backup of the file is made
    first (once). An empty new table left by an earlier start is replaced by the old one; if both hold rows,
    start-up stops instead of guessing. Returns the tables renamed."""
    if not path.exists():
        return []
    with closing(sqlite3.connect(path, timeout=10)) as db:
        present = _tables(db)
        pending = [(old, new) for old, new in RENAMED_TABLES if old in present]
        if not pending:
            return []
        for old, new in pending:
            if new in present and _rows(db, new) and _rows(db, old):
                raise RuntimeError(f"Both {old} and {new} hold rows in {path.name}; merge them before starting.")
        backup = path.with_name(path.stem + RENAME_BACKUP_SUFFIX)
        if not backup.exists():
            with closing(sqlite3.connect(backup)) as copy:
                db.backup(copy)
        renamed = []
        with db:
            for old, new in pending:
                if new in present:
                    if _rows(db, old):
                        db.execute(f"DROP TABLE {new}")  # empty: the old table's rows win
                    else:
                        db.execute(f"DROP TABLE {old}")
                        continue
                db.execute(f"ALTER TABLE {old} RENAME TO {new}")  # also updates links (FOREIGN KEY) to it
                renamed.append(new)
            for index in OLD_INDEXES:
                db.execute(f"DROP INDEX IF EXISTS {index}")  # recreated under the stg_ names
        return renamed


def _add_draft_columns(db: sqlite3.Connection) -> None:
    present = {row[1] for row in db.execute("PRAGMA table_info(stg_menu_agent_draft)")}
    for name, definition in DRAFT_EXTRA_COLUMNS:
        if name not in present:
            db.execute(f"ALTER TABLE stg_menu_agent_draft ADD COLUMN {name} {definition}")
    _fill_draft_follow_up(db)


def _fill_draft_follow_up(db: sqlite3.Connection) -> int:
    """Migration (idempotent): drafts saved before the follow-up columns get them from their session's saved
    state, channel and customer. A draft's channel is set once filled (sessions always have one), so filled drafts
    are skipped on the next start. Returns the drafts filled."""
    pending = db.execute(
        "SELECT d.draft_id, s.state_json, s.channel, s.customer_id FROM stg_menu_agent_draft AS d "
        "JOIN stg_menu_agent_session AS s ON s.session_id = d.session_id WHERE d.channel IS NULL").fetchall()
    for draft_id, state_json, channel, customer_id in pending:
        try:
            state = json.loads(state_json or "{}")
        except ValueError:
            state = {}
        values = draft_follow_up(state if isinstance(state, dict) else {}, channel=channel or "WEB",
                                 customer_id=customer_id)
        values = {k: str(v) if isinstance(v, Decimal) else v for k, v in values.items()}
        db.execute(f"UPDATE stg_menu_agent_draft SET {', '.join(f'{c} = ?' for c in values)} WHERE draft_id = ?",
                   (*values.values(), draft_id))
    return len(pending)


@contextmanager
def connect(path: Path) -> Iterator[sqlite3.Connection]:
    connection = sqlite3.connect(path, timeout=10)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    try:
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


SQLITE_JOURNAL = "MENU_AGENT_SQLITE_JOURNAL"
_JOURNAL_MODES = ("WAL", "DELETE", "TRUNCATE", "PERSIST")


def sqlite_journal_mode() -> str:
    """WAL by default; DELETE on Azure App Service, whose /home is a network share where
    WAL's shared memory does not work. Anything else falls back to WAL."""
    mode = os.getenv(SQLITE_JOURNAL, "WAL").strip().upper()
    return mode if mode in _JOURNAL_MODES else "WAL"


def initialize(path: Path, *, seed: bool = True) -> dict[str, int]:
    """Idempotent schema creation and synthetic catalogue seed. Returns row counts."""
    path.parent.mkdir(parents=True, exist_ok=True)
    _rename_to_fabric_names(path)
    with connect(path) as db:
        db.execute(f"PRAGMA journal_mode = {sqlite_journal_mode()}")
        db.executescript(_MIGRATIONS + _REFERENCE + _SESSION + _DRAFT + _ORDER + _LINE + _CUSTOMER)
        _add_session_columns(db)
        _add_draft_columns(db)
        _add_customer_columns(db)
        _add_reference_columns(db)
        db.execute("INSERT OR IGNORE INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                   (SCHEMA_VERSION, _now()))
        if seed and not db.execute("SELECT 1 FROM dev_erp_reference LIMIT 1").fetchone():
            csv_path = seed_csv_path()
            _seed_csv(db, csv_path) if csv_path else _seed_synthetic(db)
        return {table: db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                for table in ("dev_erp_reference", "stg_menu_agent_session", "stg_menu_agent_draft",
                              "dev_booking_order", "dev_booking_order_line")}


CSV_DOMAINS = ("MENU_GROUP", "MENU", "PACKAGE_DISH", "PACKAGE_ADDON")
DEFAULT_SEED_CSV = "data/seed_catalogue_top1500.csv"


def seed_csv_path(base_dir: Path | None = None) -> Path | None:
    """The catalogue CSV to seed from, or None for the synthetic seed (the default)."""
    if os.getenv("MENU_AGENT_SQLITE_SEED", "synthetic").strip().lower() != "csv":
        return None
    configured = os.getenv("MENU_AGENT_SQLITE_SEED_CSV", "").strip() or DEFAULT_SEED_CSV
    path = Path(configured)
    return path if path.is_absolute() else (base_dir or Path(__file__).resolve().parents[2]) / path


def _seed_csv(db: sqlite3.Connection, path: Path) -> None:
    """Load a reference export read-only; only catalogue domains, active rows treated as public (CQ-D2). An export
    without ``reference_label_2`` uses its label as label 2 (customers see only records with one)."""
    refreshed = _now()
    with path.open(encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle):
            if row.get("reference_domain") not in CSV_DOMAINS:
                continue
            active = str(row.get("active_flag", "")).strip().lower() in {"true", "1"}
            price = (row.get("price") or "").strip() or None
            db.execute(
                "INSERT OR IGNORE INTO dev_erp_reference (reference_domain, reference_code, external_id, "
                "reference_label, parent_code, price, uom, active_flag, effective_from, effective_to, "
                "source_updated_at, fabric_refreshed_at, extra_attributes, is_public, reference_label_2) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?)",
                (row["reference_domain"], row["reference_code"], row.get("external_id") or row["reference_code"],
                 row["reference_label"], row.get("parent_code") or "", price, (row.get("uom") or None),
                 int(active), row.get("effective_from") or None, row.get("effective_to") or None, refreshed,
                 json.dumps({"source": "csv", "file": path.name}), int(active),
                 row.get("reference_label_2") or row["reference_label"]),
            )


def _seed_synthetic(db: sqlite3.Connection) -> None:
    """The DEV test catalogue. Its names are already customer names, so they are its label 2 as well (customers are offered only records with a label 2; the old seeds predate the column)."""
    refreshed = _now()
    for row in (*GROUPS, *MENUS, *DISHES):
        db.execute(
            "INSERT OR IGNORE INTO dev_erp_reference (reference_domain, reference_code, external_id, "
            "reference_label, parent_code, price, uom, active_flag, effective_from, effective_to, "
            "source_updated_at, fabric_refreshed_at, extra_attributes, is_public, reference_label_2) "
            "VALUES (?, ?, ?, ?, ?, NULL, NULL, ?, NULL, NULL, NULL, ?, ?, ?, ?)",
            (row["reference_domain"], row["reference_code"], f"SYN-{row['reference_code']}", row["reference_label"],
             row["parent_code"], int(row["active_flag"]), refreshed,
             json.dumps({"source": "synthetic"}), int(row["is_public"]), row["reference_label"]),
        )


# --------------------------------------------------------------------------
# Catalogue (same query contract as menu_agent.integrations.fabric.catalogue_repository)
# --------------------------------------------------------------------------

# ``reference_label`` is the catalogue's customer name, ``reference_label_2`` as it is
# (Chinese part included), else the original label; ``source_label`` is the original, for Sales Managers,
# booking lines and name matching. We never rename a record ourselves.
_COLUMNS = ("reference_domain, reference_code, external_id, "
            "COALESCE(NULLIF(TRIM(reference_label_2), ''), reference_label) AS reference_label, "
            "reference_label AS source_label, "
            "reference_label_2, parent_code, price, uom, active_flag, is_public, effective_from, effective_to, "
            "source_updated_at, fabric_refreshed_at, extra_attributes")


class SqliteCatalogueRepository:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.fabric_repository = self  # app.py calls catalogue_repository.fabric_repository.test_connection

    def _rows(self, sql: str, params: tuple = ()) -> list[dict[str, Any]]:
        with connect(self.path) as db:
            return [dict(row) for row in db.execute(sql, params).fetchall()]

    def test_connection(self) -> bool:
        return bool(self._rows("SELECT 1 AS ok"))

    def list_active_menu_groups(self) -> list[dict[str, Any]]:
        return self._rows(f"SELECT {_COLUMNS} FROM dev_erp_reference WHERE reference_domain = 'MENU_GROUP' "
                          "AND active_flag = 1 ORDER BY reference_label, reference_code, parent_code")

    def list_active_menus(self, menu_group_code: str) -> list[dict[str, Any]]:
        return self._rows(
            f"SELECT {_COLUMNS} FROM dev_erp_reference AS m WHERE m.reference_domain = 'MENU' "
            "AND m.active_flag = 1 AND m.parent_code = ? AND EXISTS (SELECT 1 FROM dev_erp_reference AS g "
            "WHERE g.reference_domain = 'MENU_GROUP' AND g.active_flag = 1 AND g.reference_code = m.parent_code) "
            "ORDER BY m.reference_label, m.reference_code", (menu_group_code,))

    def list_active_dishes(self, menu_code: str, menu_group_code: str | None = None) -> list[dict[str, Any]]:
        group_filter = "AND m.parent_code = ?" if menu_group_code is not None else ""
        params = (menu_code, menu_group_code) if menu_group_code is not None else (menu_code,)
        return self._rows(
            f"SELECT {_COLUMNS} FROM dev_erp_reference AS d WHERE d.reference_domain = 'PACKAGE_DISH' "
            "AND d.active_flag = 1 AND d.parent_code = ? AND EXISTS (SELECT 1 FROM dev_erp_reference AS m "
            f"WHERE m.reference_domain = 'MENU' AND m.active_flag = 1 AND m.reference_code = d.parent_code {group_filter} "
            "AND EXISTS (SELECT 1 FROM dev_erp_reference AS g WHERE g.reference_domain = 'MENU_GROUP' "
            "AND g.active_flag = 1 AND g.reference_code = m.parent_code)) "
            "ORDER BY d.rowid", params)

    def list_active_dishes_for_group(self, menu_group_code: str) -> list[dict[str, Any]]:
        """Every active dish of the group's active menus (which menus have dishes, one query)."""
        return self._rows(
            f"SELECT {_COLUMNS} FROM dev_erp_reference AS d WHERE d.reference_domain = 'PACKAGE_DISH' "
            "AND d.active_flag = 1 AND EXISTS (SELECT 1 FROM dev_erp_reference AS m WHERE m.reference_domain = "
            "'MENU' AND m.active_flag = 1 AND m.reference_code = d.parent_code AND m.parent_code = ?)",
            (menu_group_code,))

    def list_active_addons(self) -> list[dict[str, Any]]:
        return self._rows(f"SELECT {_COLUMNS} FROM dev_erp_reference WHERE reference_domain = 'PACKAGE_ADDON' "
                          "AND active_flag = 1 ORDER BY reference_label")

    def list_active_seminars(self) -> list[dict[str, Any]]:
        """the seminar packages (each names the menus it bundles)."""
        return self._rows(f"SELECT {_COLUMNS} FROM dev_erp_reference WHERE reference_domain = 'SEMINAR' "
                          "AND active_flag = 1 ORDER BY reference_label, reference_code")

    def list_all_for_index(self) -> list[dict[str, Any]]:
        return self._rows(f"SELECT {_COLUMNS} FROM dev_erp_reference "
                          "ORDER BY reference_domain, reference_code, parent_code")

    def get_record(self, reference_domain: str, reference_code: str, parent_code: str) -> dict[str, Any] | None:
        rows = self._rows(f"SELECT {_COLUMNS} FROM dev_erp_reference WHERE reference_domain = ? "
                          "AND reference_code = ? AND parent_code = ?", (reference_domain, reference_code, parent_code))
        return rows[0] if rows else None


# --------------------------------------------------------------------------
# Booking input: session + draft checkpoints (same interface as MenuAgentStore)
# --------------------------------------------------------------------------


class SqliteMenuAgentStore:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def save_checkpoint(self, session_id: str, state: dict[str, Any], user_message: str,
                        assistant_message: str, *, context: dict[str, Any] | None = None) -> int:
        """One turn into ``stg_menu_agent_session`` and ``stg_menu_agent_draft``. Since the turn also
        moves the session's expiry forward; ``context`` (channel, customer_id, channel_user_hash, actor_role,
        actor_id) sets who and where, when given. A session that was handed off is not changed."""
        now = _now()
        missing = MenuAgentStore._missing_fields(state)
        confirmed = state.get("order_status") == "CONFIRMED"
        ready = state.get("stage") == "complete"
        status = "CONFIRMED" if confirmed else ("READY_FOR_CONFIRMATION" if ready else "ACTIVE")
        draft_status = "CONFIRMED" if confirmed else ("READY_FOR_CONFIRMATION" if ready else "INCOMPLETE")
        given = {key: value for key, value in (context or {}).items() if value is not None}
        unknown = set(given) - set(SESSION_CONTEXT_FIELDS)
        if unknown:
            raise ValueError(f"Not a session context field: {', '.join(sorted(unknown))}")
        extra = {"expires_at": _later(days=SESSION_DAYS), **given}
        with connect(self.path) as db:
            row = db.execute("SELECT conversation_json, handoff_status FROM stg_menu_agent_session "
                             "WHERE session_id = ?", (session_id,)).fetchone()
            if row and row["handoff_status"]:
                raise PermissionError("This order was handed off; the Menu Agent no longer changes it.")
            conversation = MenuAgentStore._conversation(row[0] if row else "[]", user_message, assistant_message)
            state_json = json.dumps(state, default=str, ensure_ascii=False)
            if row:
                db.execute("UPDATE stg_menu_agent_session SET customer_key = ?, status = ?, current_stage = ?, "
                           "last_user_message = ?, last_assistant_message = ?, conversation_json = ?, state_json = ?, "
                           f"{''.join(f'{name} = ?, ' for name in extra)}"
                           "version_no = version_no + 1, updated_at = ? WHERE session_id = ?",
                           (state.get("customer_email"), status, state.get("stage", ""), user_message,
                            assistant_message, conversation, state_json, *extra.values(), now, session_id))
            else:
                db.execute("INSERT INTO stg_menu_agent_session (session_id, customer_key, status, current_stage, "
                           "last_user_message, last_assistant_message, conversation_json, state_json, version_no, "
                           f"created_at, updated_at{''.join(f', {name}' for name in extra)}) "
                           f"VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?{', ?' * len(extra)})",
                           (session_id, state.get("customer_email"), status, state.get("stage", ""), user_message,
                            assistant_message, conversation, state_json, now, now, *extra.values()))
            values = {column: state.get(column) for column in DRAFT_COLUMNS}
            values.update(session_id=session_id, draft_status=draft_status, menu_group_id=state.get("menu_group"),
                          menu_id=state.get("menu"),
                          selected_dishes_json=json.dumps(state.get("dishes") or [], default=str),
                          selected_addons_json=json.dumps(state.get("addons") or [], default=str),
                          missing_fields_json=json.dumps(missing), validation_status=draft_status)
            # the follow-up columns, with the session's own channel and customer
            session = db.execute("SELECT channel, customer_id FROM stg_menu_agent_session WHERE session_id = ?",
                                 (session_id,)).fetchone()
            values.update(draft_follow_up(state, channel=session["channel"], customer_id=session["customer_id"]))
            values = {k: (int(v) if isinstance(v, bool) else str(v) if isinstance(v, Decimal) else v)
                      for k, v in values.items()}
            all_columns = (*DRAFT_COLUMNS, *DRAFT_FOLLOW_UP_COLUMNS)
            draft = db.execute("SELECT draft_id FROM stg_menu_agent_draft WHERE session_id = ? "
                               "ORDER BY draft_id DESC LIMIT 1", (session_id,)).fetchone()
            if draft:
                columns = [c for c in all_columns if c != "session_id"]
                db.execute(f"UPDATE stg_menu_agent_draft SET {', '.join(f'{c} = ?' for c in columns)}, "
                           "version_no = version_no + 1, updated_at = ?, confirmed_at = ? WHERE draft_id = ?",
                           (*(values[c] for c in columns), now, now if confirmed else None, draft[0]))
                return int(draft[0])
            cursor = db.execute(
                f"INSERT INTO stg_menu_agent_draft ({', '.join(all_columns)}, created_at, updated_at) "
                f"VALUES ({', '.join('?' for _ in all_columns)}, ?, ?)",
                (*(values[c] for c in all_columns), now, now))
            return int(cursor.lastrowid)

    def append_conversation(self, session_id: str, *entries: dict[str, Any]) -> bool:
        """messages of a CSO chat (``{"role": "user" | "cso", "content": ...}``) added to the session's
        conversation without a turn of the agent. False when there is no row yet or the order was handed off."""
        with connect(self.path) as db:
            row = db.execute("SELECT conversation_json, handoff_status FROM stg_menu_agent_session "
                             "WHERE session_id = ?", (session_id,)).fetchone()
            if row is None or row["handoff_status"]:
                return False
            db.execute("UPDATE stg_menu_agent_session SET conversation_json = ? WHERE session_id = ?",
                       (append_messages(row["conversation_json"], *entries), session_id))
            return True


# --------------------------------------------------------------------------
# Customer IDs and resumable conversations
# --------------------------------------------------------------------------

# Crockford base32: no I, L, O or U.
CODE_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
# a customer found by their WhatsApp number gets an internal WA-XXXX-XXXX code. It is never
# shown or asked for; it stays the customer's stable reference for the hand-off (email now, the Booking Order
# Agent's API later). no other customer codes are made (the web's typed SC- IDs and the
# Sales Managers' SM- IDs are gone); SC- rows made before stay, with their orders.
PHONE_PREFIX = "WA"
CODE_RANDOM_LENGTH = 7               # plus one check character: WA-XXXX-XXXX
OPEN_STATUSES = ("ACTIVE", "SET_ASIDE")
SESSION_STATUSES = ("ACTIVE", "SET_ASIDE", "HANDED_OFF", "COMPLETED", "ESCALATED", "EXPIRED",
                    "CONTINUED")  # CONTINUED: its order was carried into a newer conversation
PROCESSED_IDS_KEPT = 50              # recent channel message ids, to skip repeated deliveries
MY_ORDERS_SHOWN = 8                  # "My orders" lists 8, newest first (was 5), then
                                     # "More orders" (the next 8) and "Start a new order": 10 rows, WhatsApp's limit


def _code_check(body: str) -> str:
    return CODE_ALPHABET[sum((i + 1) * CODE_ALPHABET.index(c) for i, c in enumerate(body)) % len(CODE_ALPHABET)]


def new_customer_code(prefix: str = PHONE_PREFIX) -> str:
    body = "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_RANDOM_LENGTH))
    full = body + _code_check(body)
    return f"{prefix}-{full[:4]}-{full[4:]}"


def is_phone_code(code: Any) -> bool:
    """an internal code of a customer found by their WhatsApp number (never shown to them)."""
    return str(code or "").startswith(PHONE_PREFIX + "-")


def _later(**delta: int) -> str:
    return (datetime.now(UTC) + timedelta(**delta)).isoformat(timespec="seconds")


# an order "has details" once something beyond the order type is given; an order with only
# "menu catering" is an empty start (not listed, and "continue my order" may replace it).
DETAIL_FIELDS = ("contact_type", "customer_name", "customer_email", "occasion", "event_date", "packs_count",
                 "eating_time", "budget_per_pax", "delivery_type", "menu_group", "menu", "dishes")


def has_details(state: dict[str, Any]) -> bool:
    return any(state.get(name) not in (None, "", [], {}) for name in DETAIL_FIELDS)


def session_summary(state: dict[str, Any]) -> str | None:
    """Short label for a welcome-back message: "Birthday · 40 guests · · BUFFET_A"."""
    guests = state.get("packs_count")
    parts = [str(state.get("occasion") or "").strip().capitalize(), f"{guests} guests" if guests else "",
             str(state.get("event_date") or ""), str(state.get("menu") or state.get("menu_group") or "")]
    return " · ".join(part for part in parts if part) or None


def _session_row(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    session = dict(row)
    for column in ("state_json", "conversation_json", "processed_message_ids"):
        session[column] = json.loads(session[column] or "[]")
    return session


class SqliteCustomerSessionStore:
    """Customer IDs (``stg_menu_agent_customer``) and finding a conversation to resume in
    ``stg_menu_agent_session``. Each turn is written by ``SqliteMenuAgentStore.save_checkpoint``;
    this class reads sessions and changes their lifecycle."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    # Customers ------------------------------------------------------------

    def create_customer(self, *, phone_hash: str, customer_name: str | None = None) -> dict[str, Any]:
        """the customer of a WhatsApp number (its keyed hash), with an internal WA- code."""
        now = _now()
        with connect(self.path) as db:
            for _ in range(5):  # a clash between two random codes is very unlikely; try again if it happens
                code = new_customer_code()
                try:
                    cursor = db.execute(
                        "INSERT INTO stg_menu_agent_customer (customer_code, customer_name, phone_hash, "
                        "created_at, updated_at) VALUES (?, ?, ?, ?, ?)", (code, customer_name, phone_hash, now, now))
                except sqlite3.IntegrityError:
                    if self.customer_for_phone(phone_hash) is not None:
                        raise  # the number already has a customer: find it instead (``customer_for_phone``)
                    continue
                return dict(db.execute("SELECT * FROM stg_menu_agent_customer WHERE customer_id = ?",
                                       (cursor.lastrowid,)).fetchone())
        raise RuntimeError("Could not issue a unique customer code.")

    def customer_for_phone(self, phone_hash: str | None, *, create: bool = False,
                           customer_name: str | None = None) -> dict[str, Any] | None:
        """the active customer for a WhatsApp number's hash; ``create``: a new one when there is none
        (when the number starts its first order). None without a hash, or for a blocked or deleted customer."""
        if not phone_hash:
            return None
        with connect(self.path) as db:
            row = db.execute("SELECT * FROM stg_menu_agent_customer WHERE phone_hash = ?", (phone_hash,)).fetchone()
        if row is not None:
            return dict(row) if row["status"] == "ACTIVE" else None
        if not create:
            return None
        try:
            return self.create_customer(customer_name=customer_name, phone_hash=phone_hash)
        except sqlite3.IntegrityError:  # created a moment ago by another delivery from the same number
            return self.customer_for_phone(phone_hash)

    def update_customer(self, customer_id: int, **fields: Any) -> None:
        allowed = {"customer_name", "status"}  # status: ACTIVE / BLOCKED / DELETED
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"Not a customer field: {', '.join(sorted(unknown))}")
        now = _now()
        assignments = "".join(f"{name} = ?, " for name in fields)
        with connect(self.path) as db:
            db.execute(f"UPDATE stg_menu_agent_customer SET {assignments}updated_at = ? WHERE customer_id = ?",
                       (*fields.values(), now, customer_id))

    # Sessions -------------------------------------------------------------

    def load_session(self, session_id: str) -> dict[str, Any] | None:
        with connect(self.path) as db:
            return _session_row(db.execute("SELECT * FROM stg_menu_agent_session WHERE session_id = ?",
                                           (session_id,)).fetchone())

    def open_session_for_customer(self, customer_id: int, *, exclude_session_id: str | None = None
                                  ) -> dict[str, Any] | None:
        """The customer's latest unfinished, unexpired conversation (any channel), or None."""
        with connect(self.path) as db:
            return _session_row(db.execute(
                "SELECT * FROM stg_menu_agent_session WHERE customer_id = ? "
                f"AND session_status IN ({_marks(OPEN_STATUSES)}) AND handoff_status IS NULL AND expires_at > ? "
                "AND session_id <> ? ORDER BY updated_at DESC LIMIT 1",
                (customer_id, *OPEN_STATUSES, _now(), exclude_session_id or "")).fetchone())

    def active_session_for_channel_user(self, channel: str, channel_user_hash: str) -> dict[str, Any] | None:
        """The conversation a WhatsApp number is in right now, or None. fix: only the number's
        latest conversation counts. After a confirmed order an older unfinished one is not reopened (it stays in
        "My orders" to continue)."""
        with connect(self.path) as db:
            latest = _session_row(db.execute(
                "SELECT * FROM stg_menu_agent_session WHERE channel = ? AND channel_user_hash = ? "
                "ORDER BY updated_at DESC, rowid DESC LIMIT 1", (channel, channel_user_hash)).fetchone())
        if latest is None or latest["session_status"] != "ACTIVE" or not latest.get("expires_at") \
                or latest["expires_at"] <= _now():
            return None
        return latest

    def first_delivery(self, session_id: str, message_id: str) -> bool:
        """Record a channel message id; False when it was already handled (Meta can deliver twice)."""
        with connect(self.path) as db:
            row = db.execute("SELECT processed_message_ids FROM stg_menu_agent_session WHERE session_id = ?",
                             (session_id,)).fetchone()
            if row is None:
                return True
            seen = json.loads(row[0] or "[]")
            if message_id in seen:
                return False
            db.execute("UPDATE stg_menu_agent_session SET processed_message_ids = ? WHERE session_id = ?",
                       (json.dumps([*seen, message_id][-PROCESSED_IDS_KEPT:]), session_id))
            return True

    def set_session_status(self, session_id: str, session_status: str) -> None:
        if session_status not in SESSION_STATUSES:
            raise ValueError(f"Unknown session status: {session_status}")
        with connect(self.path) as db:
            db.execute("UPDATE stg_menu_agent_session SET session_status = ?, updated_at = ? WHERE session_id = ?",
                       (session_status, _now(), session_id))

    def set_aside_copy(self, state: dict[str, Any], *, context: dict[str, Any]) -> str:
        """the order in progress, saved as its own set-aside conversation before
        another order takes its place in the chat; it stays in "My orders" to continue. The copy has no
        ``channel_user_hash``, so it is never taken for the number's current conversation."""
        prefix = "whatsapp" if context.get("channel") == "WHATSAPP" else "session"
        session_id = f"{prefix}-{secrets.token_hex(16)}"
        given = {key: value for key, value in context.items() if key != "channel_user_hash"}
        SqliteMenuAgentStore(self.path).save_checkpoint(session_id, state, "", "", context=given)
        self.set_session_status(session_id, "SET_ASIDE")
        return session_id

    def mark_handed_off(self, session_id: str, handoff_status: str = "SUBMITTED") -> None:
        """Lock the conversation: after handoff the Menu Agent changes nothing. The booking
        order is found through ``dev_booking_order.correlation_id`` (the session id)."""
        with connect(self.path) as db:
            db.execute("UPDATE stg_menu_agent_session SET session_status = 'HANDED_OFF', handoff_status = ?, "
                       "updated_at = ? WHERE session_id = ?", (handoff_status, _now(), session_id))

    def set_cso_state(self, session_id: str, **fields: Any) -> bool:
        """the CSO handoff columns (``CSO_FIELDS``; times as datetimes or ISO text). ``updated_at`` is left
        alone: the chat's handoff is not a change to the order. False when the session has no row yet."""
        check_cso_fields(fields)
        values = [value.isoformat(timespec="seconds") if isinstance(value, datetime) else value
                  for value in fields.values()]
        with connect(self.path) as db:
            cursor = db.execute(f"UPDATE stg_menu_agent_session SET {', '.join(f'{n} = ?' for n in fields)} "
                                "WHERE session_id = ?", (*values, session_id))
            return cursor.rowcount > 0

    def cso_sessions(self, statuses: tuple[str, ...] = ("invited", "active")) -> list[dict[str, Any]]:
        """the conversations whose CSO handoff is in ``statuses`` (the queue and the chats CSOs hold), oldest
        invite first."""
        with connect(self.path) as db:
            rows = db.execute(
                "SELECT session_id, channel_user_hash, cso_status, cso_actor_id, cso_reason, cso_invited_at, "
                f"cso_joined_at, state_json FROM stg_menu_agent_session WHERE cso_status IN ({_marks(statuses)}) "
                "ORDER BY cso_invited_at", statuses).fetchall()
        return [{**dict(row), "state_json": json.loads(row["state_json"] or "{}")} for row in rows]

    def orders_for_customer(self, customer_id: int, *, limit: int = MY_ORDERS_SHOWN, exclude_session_id: str | None = None,
                            offset: int = 0) -> list[dict[str, Any]]:
        """The customer's latest orders, newest first: confirmed ones (with their booking reference) and
        unfinished, unexpired ones; set-aside orders count as unfinished. An unfinished
        ``exclude_session_id`` (the conversation asking) is left out; unfinished orders without details
        (``has_details``) are empty starts and are left out too. ``offset`` skips that many
        newer orders (the "More orders" pages)."""
        with connect(self.path) as db:
            rows = db.execute(
                "SELECT s.session_id, s.session_status, s.state_json, s.updated_at, o.booking_reference "
                "FROM stg_menu_agent_session AS s LEFT JOIN dev_booking_order AS o ON o.correlation_id = s.session_id "
                "WHERE s.customer_id = ? AND (s.handoff_status IS NOT NULL "
                f"OR (s.session_status IN ({_marks(OPEN_STATUSES)}) AND s.expires_at > ? AND s.session_id <> ?)) "
                "ORDER BY s.updated_at DESC, s.rowid DESC", (customer_id, *OPEN_STATUSES, _now(), exclude_session_id or "")
            ).fetchall()
        orders: list[dict[str, Any]] = []
        skipped = 0
        for row in rows:
            state = json.loads(row["state_json"] or "{}")
            confirmed = row["session_status"] == "HANDED_OFF"
            if not confirmed and not has_details(state):
                continue
            if skipped < offset:
                skipped += 1
                continue
            orders.append({"session_id": row["session_id"], "confirmed": confirmed,
                           "booking_reference": row["booking_reference"], "summary": session_summary(state),
                           "stage": state.get("stage"), "state": state})
            if len(orders) == limit:
                break
        return orders


def _free_order_number(db: sqlite3.Connection) -> str:
    """a new ``MA-YYMMDD-XXXX`` number no order has yet (drawn again in the rare case it is taken)."""
    for _ in range(20):
        number = new_order_number()
        if db.execute("SELECT 1 FROM dev_booking_order WHERE source_order_no = ?", (number,)).fetchone() is None:
            return number
    raise DefinitiveSubmissionFailure("no free order number")


def _marks(values: tuple[str, ...]) -> str:
    return ", ".join("?" for _ in values)


# --------------------------------------------------------------------------
# Booking writer (SubmissionWriter + reconciler for the coordinator)
# --------------------------------------------------------------------------


def _local_policy() -> dict[str, Any]:
    """Provisional local booking semantics (decisions P6-D4/P5 booking design)."""
    return {
        "menu_line": os.getenv("MENU_AGENT_LOCAL_MENU_LINE", "true").strip().lower() != "false",
        "line_quantity": os.getenv("MENU_AGENT_LOCAL_LINE_QUANTITY", "pax").strip().lower(),  # pax | zero
    }


def _sql_value(value: Any) -> Any:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, Decimal):
        return str(value)
    return value


def _apply_estimate(order: dict[str, Any], lines: list[dict[str, Any]], state: dict[str, Any]) -> None:
    """The estimate (``domain.pricing``) in the booking: ``subtotal``, ``gst_amount`` and ``grand_total``
    (the Menu Agent adds GST; the delivery fee is the booking system's), and the price of the
    menu line, of premium dishes and of each add-on (quantity = items)."""
    estimate = pricing.estimate(state)
    if estimate is None:
        return
    order.update(subtotal=estimate.subtotal, gst_amount=estimate.gst, grand_total=estimate.total,
                 extra_delivery_charge=estimate.no_lift_surcharge,  # the no-lift surcharge
                 delivery_charge=estimate.delivery_fee or 0)  # the menu's delivery fee
    priced = {(line.kind, line.code): line for line in estimate.lines}
    for line in lines:
        kind = str(line.get("line_type"))
        if kind == "ADDON":
            chosen = next((a for a in state.get("addons") or [] if str(a.get("reference_code")) == str(line.get("item_id"))),
                          None)
            if chosen is not None:
                line["quantity"] = Decimal(pricing.addon_quantity(chosen))
        found = priced.get((kind, str(line.get("item_id"))))
        if found is not None:
            line.update(unit_price=found.unit_price, line_total=found.total)


class SqliteBookingWriter:
    """Writes one confirmed booking (header + lines) in one transaction.

    The payload comes from the production mapper ``map_validated_state``; local
    rules only fill what the mapper leaves as placeholders. The idempotency key
    is UNIQUE in the database, so a retry returns the first order id.
    """

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def reconcile(self, key: str) -> str | None:
        """Existing booking reference for an idempotency key, None if absent."""
        with connect(self.path) as db:
            row = db.execute("SELECT booking_reference FROM dev_booking_order WHERE idempotency_key = ?",
                             (key,)).fetchone()
            return str(row[0]) if row else None

    def __call__(self, request: SubmissionRequest) -> str:
        """Returns the booking reference (shown to the customer as the confirmation ID)."""
        state = dict(request.state)
        payload = map_validated_state(request.session_id, state)
        policy = _local_policy()
        now = _now()
        order = {**payload.order, "status": "CONFIRMED", "source_channel": "MENU_AGENT_LOCAL",
                 "validation_status": "VALIDATED", "updated_by": "menu-agent-local", "archive_status": "ACTIVE",
                 "currency_code": payload.order.get("currency_code") or "SGD"}
        pax = state.get("packs_count")
        quantity = Decimal(str(pax)) if policy["line_quantity"] == "pax" and pax else Decimal("0.00")
        lines = []
        if policy["menu_line"] and state.get("menu"):
            menu = state.get("menu_record") or {}
            lines.append({**payload.lines[0], "line_type": "MENU", "item_id": state.get("menu"),
                          "erp_item_id": menu.get("external_id"), "description": original_label(menu),
                          "uom": menu.get("uom")} if payload.lines else {
                "line_type": "MENU", "menu_group_id": state.get("menu_group"), "menu_id": state.get("menu"),
                "item_id": state.get("menu"), "erp_item_id": menu.get("external_id"),
                "description": original_label(menu), "uom": menu.get("uom"), "unit_price": None,
                "discount_amount": None, "gst_amount": None, "line_total": None, "confidence": None,
                "source_type": "", "system_generated": None, "rule_id": None, "active_flag": True,
                "retention_expiry_date": None, "menu_note": None})
        lines += [dict(line) for line in payload.lines]
        for number, line in enumerate(lines, 1):
            line.update(line_no=number, quantity=quantity, source_type=line.get("source_type") or "MENU_AGENT_LOCAL")
        _apply_estimate(order, lines, state)
        try:
            with connect(self.path) as db:
                existing = db.execute("SELECT booking_reference FROM dev_booking_order WHERE idempotency_key = ?",
                                      (request.idempotency_key,)).fetchone()
                if existing:
                    return str(existing[0])  # duplicate confirmation: no second booking
                columns = [*ORDER_COLUMNS, "created_at", "updated_at", "idempotency_key", "review_version"]
                values = {**order, "created_at": now, "updated_at": now, "idempotency_key": request.idempotency_key,
                          "review_version": request.revision}
                cursor = db.execute(
                    f"INSERT INTO dev_booking_order ({', '.join(columns)}) VALUES ({', '.join('?' for _ in columns)})",
                    tuple(_sql_value(values.get(c)) for c in columns))
                order_id = int(cursor.lastrowid)
                reference = _free_order_number(db)
                db.execute("UPDATE dev_booking_order SET source_order_no = ?, booking_reference = ? WHERE order_id = ?",
                           (reference, reference, order_id))
                for line in lines:
                    row = {**line, "order_id": order_id}
                    line_columns = [*LINE_COLUMNS, "created_at", "updated_at"]
                    db.execute(f"INSERT INTO dev_booking_order_line ({', '.join(line_columns)}) "
                               f"VALUES ({', '.join('?' for _ in line_columns)})",
                               tuple(_sql_value({**row, "created_at": now, "updated_at": now}.get(c))
                                     for c in line_columns))
                return reference
        except sqlite3.IntegrityError as error:
            raise DefinitiveSubmissionFailure("local booking constraint rejected the write") from error
