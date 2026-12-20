"""Daily refresh of the catalogue search index.

Inside the running app, once a day at ``MENU_AGENT_INDEX_REFRESH_AT`` (Singapore time, "HH:MM"; empty = off, the
default), the index is brought up to date from the catalogue the agent reads (Fabric ``stg_erp_reference`` in
Fabric mode): new and changed entries are embedded and written, entries that left the catalogue are removed. The same
work as ``tools/catalogue/index_catalogue.py --apply``, which stays for refreshing by hand.

Safety
* An empty catalogue changes nothing (``EmptySourceError``).
* When more than ``MENU_AGENT_INDEX_REFRESH_MAX_REMOVED`` (default 10%) of the indexed entries would be removed (a
  half-read catalogue, say), new and changed entries are still written but nothing is removed, and the result says so.
* One refresh at a time; a failure is logged and reported by /health and never stops the agent.
* Needs the index's admin key (``AZURE_SEARCH_ADMIN_KEY``) and, on a new server, the index manifest in
  ``data/vector_store`` (without it every entry counts as new and is embedded again).
"""

from __future__ import annotations

import logging
import os
import threading
from collections.abc import Callable
from datetime import UTC, datetime, time, timedelta, timezone
from typing import Any

from langchain_core.vectorstores import VectorStore

from .indexer import sync

REFRESH_AT = "MENU_AGENT_INDEX_REFRESH_AT"
MAX_REMOVED = "MENU_AGENT_INDEX_REFRESH_MAX_REMOVED"
DEFAULT_MAX_REMOVED = 0.10
SINGAPORE = timezone(timedelta(hours=8), "SGT")  # no daylight saving: a fixed offset is exact

logger = logging.getLogger(__name__)


def refresh_time() -> time | None:
    """The daily refresh time (Singapore), or None when off. A wrong value turns it off, with a warning."""
    value = os.getenv(REFRESH_AT, "").strip()
    if not value:
        return None
    try:
        hours, minutes = (int(part) for part in value.split(":"))
        return time(hours, minutes, tzinfo=SINGAPORE)
    except ValueError:
        logger.warning("%s=%r is not HH:MM; the daily index refresh is off.", REFRESH_AT, value)
        return None


def max_removed_share() -> float:
    try:
        return min(max(float(os.getenv(MAX_REMOVED, DEFAULT_MAX_REMOVED)), 0.0), 1.0)
    except ValueError:
        return DEFAULT_MAX_REMOVED


def seconds_until(at: time, now: datetime) -> float:
    """Seconds from ``now`` to the next ``at`` (today if still ahead, else tomorrow)."""
    local = now.astimezone(SINGAPORE)
    target = datetime.combine(local.date(), at.replace(tzinfo=None), SINGAPORE)
    if target <= local:
        target += timedelta(days=1)
    return (target - local).total_seconds()


def refresh_index(rows: Callable[[], list[dict[str, Any]]], store: VectorStore, *,
                  limit: float | None = None, manifest: Any = None) -> dict[str, Any]:
    """One refresh: report first, then write; removals only when they stay under the limit."""
    from .documents import build_documents

    documents = build_documents(rows())
    options = {"manifest": manifest} if manifest is not None else {}
    plan = sync(documents, store, apply=False, **options)
    indexed = plan.unchanged + plan.changed + plan.removed
    share = plan.removed / indexed if indexed else 0.0
    allowed = limit if limit is not None else max_removed_share()
    prune = share <= allowed
    if not prune:
        logger.warning("Index refresh: %d of %d entries would be removed (over %.0f%%); kept them.",
                       plan.removed, indexed, allowed * 100)
    result = sync(documents, store, apply=True, prune=prune, **options).as_dict()
    return {**result, "removal_skipped": 0 if prune else plan.removed}


class DailyIndexRefresh:
    """A background thread that runs ``refresh_index`` once a day; ``status`` is shown by /health."""

    def __init__(self, rows: Callable[[], list[dict[str, Any]]], store_factory: Callable[[], VectorStore],
                 at: time, *, clock: Callable[[], datetime] = lambda: datetime.now(UTC)) -> None:
        self._rows, self._store_factory, self.at, self._clock = rows, store_factory, at, clock
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self.status: dict[str, Any] = {"daily_at": at.strftime("%H:%M SGT"), "last_run": None, "last_result": None,
                                       "last_error": None}

    def run_once(self) -> bool:
        """Refresh now; False when one is already running."""
        if not self._lock.acquire(blocking=False):
            return False
        started = self._clock()
        try:
            result = refresh_index(self._rows, self._store_factory())
            self.status.update(last_result=result, last_error=None)
            logger.info("Index refresh done: %s", result)
        except Exception as error:  # noqa: BLE001 - reported by /health; the agent keeps working
            self.status["last_error"] = type(error).__name__
            logger.warning("Index refresh failed: %s", type(error).__name__)
        finally:
            self.status["last_run"] = started.isoformat(timespec="seconds")
            self._lock.release()
        return True

    def _loop(self) -> None:
        while not self._stop.wait(seconds_until(self.at, self._clock())):
            self.run_once()

    def start(self) -> threading.Thread:
        thread = threading.Thread(target=self._loop, name="index-refresh", daemon=True)
        thread.start()
        return thread

    def stop(self) -> None:
        self._stop.set()
