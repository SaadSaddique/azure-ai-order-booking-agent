"""Saved embeddings in one SQLite file (LangChain byte store).

Repeated text is embedded once, a stopped run resumes without paying twice, and a repeated
customer search needs no Azure call. ``langchain_community``'s ``SQLStore`` needs ``greenlet``,
so this small store is used instead.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator, Sequence
from pathlib import Path
from threading import Lock

from langchain_core.stores import BaseStore


class SqliteByteStore(BaseStore[str, bytes]):
    def __init__(self, path: Path | str) -> None:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = Lock()
        self._db = sqlite3.connect(str(path), check_same_thread=False)
        self._db.execute("CREATE TABLE IF NOT EXISTS embedding_cache (key TEXT PRIMARY KEY, value BLOB NOT NULL)")
        self._db.commit()

    def mget(self, keys: Sequence[str]) -> list[bytes | None]:
        with self._lock:
            found: dict[str, bytes] = {}
            for start in range(0, len(keys), 500):  # SQLite limits the number of parameters
                part = keys[start:start + 500]
                marks = ",".join("?" * len(part))
                found.update(self._db.execute(
                    f"SELECT key, value FROM embedding_cache WHERE key IN ({marks})", part).fetchall())
        return [found.get(key) for key in keys]

    def mset(self, key_value_pairs: Sequence[tuple[str, bytes]]) -> None:
        with self._lock:
            self._db.executemany("INSERT OR REPLACE INTO embedding_cache (key, value) VALUES (?, ?)", key_value_pairs)
            self._db.commit()

    def mdelete(self, keys: Sequence[str]) -> None:
        with self._lock:
            self._db.executemany("DELETE FROM embedding_cache WHERE key = ?", [(key,) for key in keys])
            self._db.commit()

    def yield_keys(self, *, prefix: str | None = None) -> Iterator[str]:
        with self._lock:
            keys = [row[0] for row in self._db.execute("SELECT key FROM embedding_cache").fetchall()]
        yield from (key for key in keys if prefix is None or key.startswith(prefix))

    def count(self) -> int:
        with self._lock:
            return self._db.execute("SELECT COUNT(*) FROM embedding_cache").fetchone()[0]
