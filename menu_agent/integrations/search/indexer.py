"""Fill and update the vector store from the catalogue rows.

Each run embeds the unique texts that are not saved yet, then writes only new or changed
entries and removes rows that left the source. The manifest is saved after every batch, so a
stopped run continues where it stopped. It works from rows, so SQLite and Fabric share it.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from langchain_core.documents import Document
from langchain_core.vectorstores import VectorStore

from . import config
from .documents import fingerprint
from .factory import count_entries


class EmptySourceError(RuntimeError):
    """An empty source must never wipe the index."""


@dataclass(frozen=True)
class SyncResult:
    source_rows: int
    new: int
    changed: int
    unchanged: int
    removed: int
    unique_texts: int
    entries_in_store: int | None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _read_manifest(path: Path, store: VectorStore) -> dict[str, str]:
    if count_entries(store) == 0 or not path.exists():
        return {}  # an empty store has nothing the manifest could vouch for
    return json.loads(path.read_text(encoding="utf-8"))


def _write_manifest(path: Path, manifest: Mapping[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(manifest), encoding="utf-8")
    os.replace(temporary, path)


def sync(documents: list[Document], store: VectorStore, *, manifest: Path | None = None, apply: bool = False,
         prune: bool = True, batch_size: int = config.BATCH_SIZE,
         progress: Callable[[str], None] = lambda _: None) -> SyncResult:
    """``apply=False`` reports what would change. ``prune=False`` keeps rows missing from ``documents``."""
    if not documents:
        raise EmptySourceError("The catalogue source returned no rows; nothing was changed.")
    path = manifest or config.manifest_path()
    saved = _read_manifest(path, store)
    wanted = {document.id: fingerprint(document) for document in documents}
    new = [d for d in documents if d.id not in saved]
    changed = [d for d in documents if d.id in saved and saved[d.id] != wanted[d.id]]
    removed = sorted(set(saved) - set(wanted)) if prune else []
    pending = new + changed
    texts = list(dict.fromkeys(d.page_content for d in pending))
    if apply:
        if texts:  # each unique text once; the writes below then find every vector saved
            progress(f"embedding {len(texts)} unique texts")
            store.embeddings.embed_documents(texts)
        for start in range(0, len(pending), batch_size):
            batch = pending[start:start + batch_size]
            store.add_documents(batch, ids=[d.id for d in batch])
            saved.update({d.id: wanted[d.id] for d in batch})
            _write_manifest(path, saved)
            progress(f"written {min(start + batch_size, len(pending))} of {len(pending)}")
        if removed:
            store.delete(ids=removed)
            for item in removed:
                saved.pop(item, None)
            _write_manifest(path, saved)
    return SyncResult(source_rows=len(documents), new=len(new), changed=len(changed),
                      unchanged=len(documents) - len(pending), removed=len(removed), unique_texts=len(texts),
                      entries_in_store=count_entries(store))
