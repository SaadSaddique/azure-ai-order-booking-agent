"""Microsoft Fabric SQL Database access with Entra authentication.

The connection supports normal read/write transactions. This module does not
implement business writes, accept arbitrary SQL from the LLM, or store a
password, client secret, or access token.

for local development the same ``FabricRepository`` can also reach a plain
SQL Server (e.g. a local database shared with the booking system) with SQL
login. Set ``FABRIC_AUTHENTICATION=SqlPassword`` and ``FABRIC_USERNAME`` / ``FABRIC_PASSWORD``; set
``FABRIC_TRUST_SERVER_CERTIFICATE=true`` for a self-signed certificate. DEV/PROD keep the default
``ActiveDirectoryDefault`` (Entra). The credentials are read at connect time and handed to the driver,
not persisted on the config object.

The current project uses Python 3.14. ``mssql-python`` is not installed and
was not selected for this environment, so the implementation uses ``pyodbc``
with Microsoft ODBC Driver 18 for SQL Server. The import is lazy so existing
CSV/Chroma chat behavior and unit tests do not require a native driver.
"""

from __future__ import annotations

import os
import re
import struct
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any


class FabricConnectionError(RuntimeError):
    """Base class for safe, user-facing Fabric connection failures."""


def safe_error_category(error: BaseException) -> str:
    """Error category and SQLSTATE only (for logs/diagnostics), never database details."""
    current: BaseException | None = error
    categories = []
    while current is not None and len(categories) < 6:
        categories.append(type(current).__name__)
        args = getattr(current, "args", ())
        sqlstate = str(args[0]).strip() if args else ""
        if re.fullmatch(r"[0-9A-Z]{5}", sqlstate):
            return f"{type(error).__name__} ({sqlstate})"
        current = getattr(current, "__cause__", None)
    return " via ".join(categories)


class FabricConfigurationError(FabricConnectionError):
    """Required Fabric configuration is missing or invalid."""


class FabricAuthenticationError(FabricConnectionError):
    """Microsoft Entra authentication failed."""


class FabricPermissionError(FabricConnectionError):
    """The authenticated identity is not allowed to perform the operation."""


class FabricTimeoutError(FabricConnectionError):
    """The Fabric connection or read timed out."""


class FabricQueryError(FabricConnectionError):
    """A Fabric query or transaction operation failed."""


@dataclass(frozen=True)
class FabricConfig:
    """Non-secret connection settings loaded from the process environment."""

    server: str
    database: str
    authentication: str = "ActiveDirectoryDefault"
    timeout_seconds: int = 15

    @classmethod
    def from_env(cls) -> FabricConfig:
        server = os.getenv("FABRIC_SERVER", "").strip()
        database = os.getenv("FABRIC_DATABASE", "").strip()
        authentication = os.getenv(
            "FABRIC_AUTHENTICATION", "ActiveDirectoryDefault"
        ).strip()

        missing = [
            name
            for name, value in (
                ("FABRIC_SERVER", server),
                ("FABRIC_DATABASE", database),
            )
            if not value
        ]
        if missing:
            raise FabricConfigurationError(
                "Missing required Fabric configuration: " + ", ".join(missing)
            )
        if not authentication:
            raise FabricConfigurationError(
                "FABRIC_AUTHENTICATION must not be empty."
            )
        return cls(server=server, database=database, authentication=authentication)


def _odbc_braced(value: str) -> str:
    """Wrap an ODBC connection-string value in braces so ``;`` ``}`` ``=`` in a password are literal."""
    return "{" + value.replace("}", "}}") + "}"


def _trust_server_certificate() -> bool:
    """``FABRIC_TRUST_SERVER_CERTIFICATE``: trust a self-signed cert (local SQL Server). Default off (DEV/PROD)."""
    return os.getenv("FABRIC_TRUST_SERVER_CERTIFICATE", "").strip().lower() in ("1", "true", "yes")


def _load_pyodbc() -> Any:
    try:
        import pyodbc  # type: ignore[import-not-found]
    except ImportError as exc:
        raise FabricConfigurationError(
            "pyodbc is required for Fabric access; install the project requirements "
            "and Microsoft ODBC Driver 18 for SQL Server."
        ) from exc
    return pyodbc


DATABASE_SCOPE = "https://database.windows.net/.default"
CREDENTIAL_KINDS = ("auto", "cli", "managed_identity")
_managed_identity: Any = None  # one per process: azure-identity caches its token


def fabric_credential_kind() -> str:
    """Which Entra identity logs in to Fabric.

    ``MENU_AGENT_FABRIC_CREDENTIAL``: ``cli`` (your ``az login``, the Mac), ``managed_identity`` (the Azure Web App's
    own identity; ``AZURE_CLIENT_ID`` picks a user-assigned one) or ``auto`` (default): the managed identity where App
    Service provides one (``IDENTITY_ENDPOINT`` is set), else the CLI. So nothing changes locally.
    """
    kind = os.getenv("MENU_AGENT_FABRIC_CREDENTIAL", "").strip().lower() or "auto"
    if kind not in CREDENTIAL_KINDS:
        raise FabricConfigurationError(
            f"MENU_AGENT_FABRIC_CREDENTIAL must be one of {', '.join(CREDENTIAL_KINDS)}."
        )
    if kind == "auto":
        return "managed_identity" if os.getenv("IDENTITY_ENDPOINT", "").strip() else "cli"
    return kind


def _credential(kind: str) -> Any:
    global _managed_identity
    if kind == "managed_identity":
        if _managed_identity is None:
            from azure.identity import ManagedIdentityCredential

            client_id = os.getenv("AZURE_CLIENT_ID", "").strip() or None
            _managed_identity = ManagedIdentityCredential(client_id=client_id)
        return _managed_identity
    from azure.identity import AzureCliCredential

    return AzureCliCredential()


def _default_credential_access_token() -> bytes:
    """Return a pyodbc access-token attribute without exposing the token."""
    # ActiveDirectoryDefault is the project configuration value. ODBC Driver 18 does not accept that literal as
    # Authentication=..., so the token comes from azure-identity: the az login locally, the managed identity on Azure.
    kind = fabric_credential_kind()
    try:
        token = _credential(kind).get_token(DATABASE_SCOPE).token
    except Exception as exc:
        raise FabricAuthenticationError(
            "Microsoft Entra authentication failed while acquiring a database token."
        ) from exc

    token_bytes = token.encode("utf-16-le")
    # SQL_COPT_SS_ACCESS_TOKEN = 1256. The driver expects a 4-byte length
    # followed by the UTF-16LE token bytes.
    return struct.pack(f"<I{len(token_bytes)}s", len(token_bytes), token_bytes)


def _error_kind(error: BaseException) -> str:
    text = str(error).lower()
    if any(term in text for term in ("timeout", "timed out", "login timeout")):
        return "timeout"
    if any(
        term in text
        for term in (
            "login failed",
            "authentication",
            "access token",
            "aad",
            "active directory",
            "invalid credentials",
        )
    ):
        return "authentication"
    if any(term in text for term in ("permission", "not authorized", "access denied")):
        return "permission"
    return "query"


# opening a Fabric connection takes ~0.3 s, and a turn made up to 7. Finished
# connections go back to a small pool per server and database and are used again. A connection idle for more than
# POOL_CHECK_AFTER seconds is checked with "SELECT 1" before use; one older than POOL_MAX_AGE, or idle longer than
# POOL_MAX_IDLE, is closed. A connection whose work failed is never pooled.
POOL_SIZE = 4
POOL_CHECK_AFTER = 60.0
POOL_MAX_IDLE = 240.0
POOL_MAX_AGE = 30 * 60.0
_pool_lock = threading.Lock()
_pools: dict[tuple[str, str], list[tuple[float, float, Any]]] = {}  # key -> [(opened, last used, connection)]
_opened_at: dict[int, float] = {}


def _close_quietly(connection: Any) -> None:
    _opened_at.pop(id(connection), None)
    try:
        connection.close()
    except Exception:  # noqa: BLE001, S110 - closing a broken connection may fail; nothing else to do
        pass


def clear_pool() -> None:
    """Close every pooled connection (tests, shutdown)."""
    with _pool_lock:
        idle = [entry for pool in _pools.values() for entry in pool]
        _pools.clear()
    for _opened, _used, connection in idle:
        _close_quietly(connection)


class FabricRepository:
    """Shared Fabric connection foundation for reads and authorized writes."""

    SAMPLE_BOOKING_ORDER_SQL = (
        "SELECT TOP (1) source_order_no, overall_confidence "
        "FROM [dbo].[stg_booking_order] "
        "ORDER BY order_id"
    )
    ERP_REFERENCE_SQL = (
        "SELECT reference_domain, reference_code, external_id, "
        "reference_label, parent_code, price, uom, active_flag, "
        "is_public, effective_from, effective_to, source_updated_at, "
        "fabric_refreshed_at, extra_attributes "
        "FROM [dbo].[stg_erp_reference] "
        "ORDER BY reference_domain, reference_code, external_id"
    )

    def __init__(
        self,
        config: FabricConfig | None = None,
        *,
        connection_factory: Callable[..., Any] | None = None,
    ) -> None:
        self.config = config or FabricConfig.from_env()
        self._connection_factory = connection_factory

    def _connection_string_and_kwargs(self) -> tuple[str, dict[str, Any]]:
        """Build the ODBC connection string and pyodbc kwargs for this config.

        Entra (``ActiveDirectoryDefault``, the DEV/PROD default) passes an access token; ``SqlPassword``
        (local SQL Server) adds ``UID``/``PWD`` from the environment. When a connection factory is injected
        (tests) no authentication is assembled. No secret is stored on the config object.
        """
        trust = "yes" if _trust_server_certificate() else "no"
        connection_string = (
            "DRIVER={ODBC Driver 18 for SQL Server};"
            f"SERVER={self.config.server};"
            f"DATABASE={self.config.database};"
            f"Encrypt=yes;TrustServerCertificate={trust};"
        )
        connection_kwargs: dict[str, Any] = {"timeout": self.config.timeout_seconds}
        if self._connection_factory is not None:
            return connection_string, connection_kwargs
        if self.config.authentication == "ActiveDirectoryDefault":
            connection_kwargs["attrs_before"] = {1256: _default_credential_access_token()}
        elif self.config.authentication == "SqlPassword":
            username = os.getenv("FABRIC_USERNAME", "").strip()
            password = os.getenv("FABRIC_PASSWORD", "")
            if not username or not password:
                raise FabricConfigurationError(
                    "FABRIC_AUTHENTICATION=SqlPassword requires FABRIC_USERNAME and FABRIC_PASSWORD."
                )
            connection_string += (
                f"UID={_odbc_braced(username)};PWD={_odbc_braced(password)};Authentication=SqlPassword;"
            )
        else:
            connection_string += f"Authentication={self.config.authentication};"
        return connection_string, connection_kwargs

    def _connect(self) -> Any:
        factory = self._connection_factory
        if factory is None:
            pyodbc = _load_pyodbc()
            factory = pyodbc.connect

        connection_string, connection_kwargs = self._connection_string_and_kwargs()
        try:
            connection = factory(connection_string, **connection_kwargs)
            # pyodbc defaults to manual commit. Set it explicitly so callers
            # can use commit/rollback transactions safely.
            if hasattr(connection, "autocommit"):
                connection.autocommit = False
            return connection
        except Exception as exc:
            kind = _error_kind(exc)
            error_type: type[FabricConnectionError] = {
                "timeout": FabricTimeoutError,
                "authentication": FabricAuthenticationError,
                "permission": FabricPermissionError,
            }.get(kind, FabricConnectionError)
            raise error_type(
                "Fabric connection failed. Check Microsoft Entra authentication, "
                "permissions, network access, and ODBC Driver 18 installation."
            ) from exc

    def _pool_key(self) -> tuple[str, str] | None:
        # Only real connections are pooled; an injected factory (tests) gets a new connection every time.
        return None if self._connection_factory is not None else (self.config.server, self.config.database)

    def _acquire(self) -> Any:
        key = self._pool_key()
        while key is not None:
            now = time.monotonic()
            with _pool_lock:
                pool = _pools.get(key) or []
                entry = pool.pop() if pool else None
            if entry is None:
                break
            opened, used, connection = entry
            if now - used > POOL_MAX_IDLE or now - opened > POOL_MAX_AGE:
                _close_quietly(connection)
                continue
            if now - used > POOL_CHECK_AFTER:
                try:
                    cursor = connection.cursor()
                    cursor.execute("SELECT 1")
                    cursor.fetchone()
                    connection.commit()
                except Exception:  # noqa: BLE001 - a dropped connection: open another
                    _close_quietly(connection)
                    continue
            return connection
        connection = self._connect()
        _opened_at[id(connection)] = time.monotonic()
        return connection

    def _release(self, connection: Any, *, healthy: bool) -> None:
        key = self._pool_key()
        if key is None or not healthy:
            _close_quietly(connection) if key is not None else connection.close()
            return
        now = time.monotonic()
        opened = _opened_at.get(id(connection), now)
        with _pool_lock:
            pool = _pools.setdefault(key, [])
            if len(pool) < POOL_SIZE and now - opened < POOL_MAX_AGE:
                pool.append((opened, now, connection))
                return
        _close_quietly(connection)

    @staticmethod
    def _rows(cursor: Any) -> list[dict[str, Any]]:
        columns = [column[0] for column in cursor.description]
        return [dict(zip(columns, row)) for row in cursor.fetchall()]

    def test_connection(self) -> bool:
        """Run a harmless connectivity query and return whether it succeeded."""
        connection = self._connect()
        try:
            cursor = connection.cursor()
            cursor.execute("SELECT 1 AS connection_test")
            row = cursor.fetchone()
            return bool(row and row[0] == 1)
        except Exception as exc:
            kind = _error_kind(exc)
            error_type: type[FabricConnectionError] = {
                "timeout": FabricTimeoutError,
                "authentication": FabricAuthenticationError,
                "permission": FabricPermissionError,
            }.get(kind, FabricQueryError)
            raise error_type("Fabric connection test failed.") from exc
        finally:
            connection.close()

    def get_erp_reference_rows(self) -> list[dict[str, Any]]:
        """Read the complete ERP catalogue for local retrieval indexing."""
        connection = self._connect()
        try:
            cursor = connection.cursor()
            cursor.execute(self.ERP_REFERENCE_SQL)
            return self._rows(cursor)
        except Exception as exc:
            kind = _error_kind(exc)
            error_type: type[FabricConnectionError] = {
                "timeout": FabricTimeoutError,
                "authentication": FabricAuthenticationError,
                "permission": FabricPermissionError,
            }.get(kind, FabricQueryError)
            raise error_type("Fabric ERP catalogue lookup failed.") from exc
        finally:
            connection.close()

    def execute_read(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        """Execute one application-owned read query and return named rows."""
        connection = self._acquire()
        cursor = None
        healthy = False
        try:
            cursor = connection.cursor()
            cursor.execute(sql, *params)
            rows = self._rows(cursor)
            connection.commit()  # ends the read's transaction before the connection is used again
            healthy = True
            return rows
        except Exception as exc:
            kind = _error_kind(exc)
            error_type: type[FabricConnectionError] = {
                "timeout": FabricTimeoutError,
                "authentication": FabricAuthenticationError,
                "permission": FabricPermissionError,
            }.get(kind, FabricQueryError)
            raise error_type("Fabric read query failed.") from exc
        finally:
            if cursor is not None and hasattr(cursor, "close"):
                cursor.close()
            self._release(connection, healthy=healthy)

    def transaction(self):
        """Return a context manager for one commit-or-rollback transaction.

        Callers must still use parameterized SQL and must obtain authorization
        for any write. No transaction is opened until this method is entered.
        """
        from contextlib import contextmanager

        @contextmanager
        def managed_transaction():
            connection = self._acquire()
            healthy = False
            try:
                yield connection
                connection.commit()
                healthy = True
            except Exception as exc:
                try:
                    connection.rollback()
                except Exception as rollback_error:
                    raise FabricQueryError(
                        "Fabric transaction failed and rollback could not be confirmed."
                    ) from rollback_error
                kind = _error_kind(exc)
                error_type: type[FabricConnectionError] = {
                    "timeout": FabricTimeoutError,
                    "authentication": FabricAuthenticationError,
                    "permission": FabricPermissionError,
                }.get(kind, FabricQueryError)
                raise error_type("Fabric transaction failed and was rolled back.") from exc
            finally:
                self._release(connection, healthy=healthy)

        return managed_transaction()


# Backward-compatible name used by the existing temporary read-only test path.
