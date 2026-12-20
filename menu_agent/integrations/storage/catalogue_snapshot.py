"""A local snapshot of the Fabric catalogue.

The catalogue (``stg_erp_reference``) is read from Fabric once, at start-up and then on a schedule, into a local
SQLite file, and every catalogue question during a conversation (menu groups, menus, dishes, add-ons, seminars,
records) is answered from that file by ``SqliteCatalogueRepository``: the same queries the agent ran in SQLite mode.
A conversation then makes no catalogue calls to Fabric at all (it made up to 80 for one menu-group list).

* Each refresh writes a new file and switches to it only once it holds rows; the previous file is kept until the
  next switch, then removed. A failed or empty read keeps the snapshot in use (logged, shown by /health).
* ``MENU_AGENT_CATALOGUE_REFRESH_HOURS`` (default 6): how often it is refreshed; ``0`` = only at start-up and with
  the daily index refresh (``rows_for_index``).
"""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from .sqlite_backend import _REFERENCE, SqliteCatalogueRepository

REFRESH_HOURS = "MENU_AGENT_CATALOGUE_REFRESH_HOURS"
DEFAULT_REFRESH_HOURS = 6.0
COLUMNS = ("reference_domain", "reference_code", "external_id", "reference_label", "parent_code", "price", "uom",
           "active_flag", "effective_from", "effective_to", "source_updated_at", "fabric_refreshed_at",
           "extra_attributes", "is_public", "reference_label_2")

logger = logging.getLogger(__name__)


class EmptyCatalogueError(RuntimeError):
    """The source returned no catalogue rows; the snapshot in use is kept."""


def refresh_hours() -> float:
    try:
        return max(float(os.getenv(REFRESH_HOURS, DEFAULT_REFRESH_HOURS)), 0.0)
    except ValueError:
        return DEFAULT_REFRESH_HOURS


def _value(value: Any) -> Any:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def write_snapshot(rows: list[dict[str, Any]], path: Path) -> int:
    """The rows into a new SQLite file at ``path`` (the catalogue table the SQLite repository reads)."""
    if not rows:
        raise EmptyCatalogueError("The catalogue source returned no rows.")
    with sqlite3.connect(path) as db:
        db.executescript(_REFERENCE)
        db.executemany(
            f"INSERT OR REPLACE INTO dev_erp_reference ({', '.join(COLUMNS)}) "
            f"VALUES ({', '.join('?' for _ in COLUMNS)})",
            [tuple(_value(row.get(column)) for column in COLUMNS) for row in rows])
        count = db.execute("SELECT COUNT(*) FROM dev_erp_reference").fetchone()[0]
    return int(count)


class CatalogueSnapshot:
    """Answers the catalogue repository's questions from the latest snapshot file; ``refresh`` reads the source."""

    def __init__(self, source: Any, folder: Path, *, clock: Callable[[], datetime] = lambda: datetime.now(UTC)) -> None:
        self.source = source                       # the Fabric CatalogueRepository
        self.folder = Path(folder)
        self.folder.mkdir(parents=True, exist_ok=True)
        self._clock = clock
        self._lock = threading.Lock()
        self._current: SqliteCatalogueRepository | None = None
        self._previous: Path | None = None
        self._stop = threading.Event()
        self.status: dict[str, Any] = {"rows": None, "refreshed_at": None, "last_error": None}

    # The repository the agent uses: every other attribute is answered by the current snapshot.
    def __getattr__(self, name: str) -> Any:
        current = self.__dict__.get("_current")
        if current is None:
            raise AttributeError(name)
        return getattr(current, name)

    @property
    def fabric_repository(self) -> Any:
        return self.source.fabric_repository

    def refresh(self) -> list[dict[str, Any]]:
        """Read the whole catalogue from the source into a new snapshot and switch to it; returns the rows."""
        with self._lock:
            started = self._clock()
            try:
                rows = self.source.list_all_for_index()
                path = self.folder / f"catalogue_snapshot_{started.strftime('%Y%m%dT%H%M%S%f')}.db"
                count = write_snapshot(rows, path)
            except Exception as error:
                self.status["last_error"] = type(error).__name__
                logger.warning("Catalogue snapshot refresh failed: %s", type(error).__name__)
                raise
            old, self._current = self._current, SqliteCatalogueRepository(path)
            if self._previous is not None and self._previous != path:  # two back: no reader can still be on it
                self._previous.unlink(missing_ok=True)
            self._previous = old.path if old is not None else None
            self.status.update(rows=count, refreshed_at=started.isoformat(timespec="seconds"), last_error=None)
            logger.info("Catalogue snapshot: %d rows", count)
            return rows

    def rows_for_index(self) -> list[dict[str, Any]]:
        """For the daily index refresh: one Fabric read refreshes both the snapshot and the index."""
        return self.refresh()

    def remove_old_files(self) -> None:
        """At start-up: snapshot files left by an earlier run (the one in use is kept)."""
        keep = {self._current.path} if self._current is not None else set()
        for path in self.folder.glob("catalogue_snapshot_*.db"):
            if path not in keep:
                path.unlink(missing_ok=True)

    def start(self, hours: float) -> threading.Thread | None:
        if hours <= 0:
            return None

        def loop() -> None:
            while not self._stop.wait(hours * 3600):
                try:
                    self.refresh()
                except Exception as error:  # noqa: BLE001 - the snapshot in use is kept
                    logger.debug("Scheduled catalogue refresh skipped: %s", type(error).__name__)

        thread = threading.Thread(target=loop, name="catalogue-snapshot", daemon=True)
        thread.start()
        return thread

    def stop(self) -> None:
        self._stop.set()
