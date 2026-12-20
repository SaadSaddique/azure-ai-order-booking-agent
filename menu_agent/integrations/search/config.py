"""Vector store settings, read at call time."""

from __future__ import annotations

import os
from pathlib import Path

DATA_DIR = Path(__file__).resolve().parents[3] / "data" / "vector_store"
COLLECTION_NAME = "catalogue_v1"
EMBEDDING_DIMENSIONS = 1536
BATCH_SIZE = 64
DEFAULT_TOKENS_PER_MINUTE = 60_000


def backend() -> str:
    """``VECTOR_STORE_BACKEND``: ``chroma`` (local folder) or ``azure_search``."""
    return os.getenv("VECTOR_STORE_BACKEND", "chroma").strip().lower()


def tokens_per_minute() -> int:
    """``MENU_AGENT_EMBEDDING_TOKENS_PER_MINUTE``: set it to the Azure deployment's quota."""
    value = os.getenv("MENU_AGENT_EMBEDDING_TOKENS_PER_MINUTE", "").strip()
    return int(value) if value.isdigit() and int(value) > 0 else DEFAULT_TOKENS_PER_MINUTE


def chroma_path() -> Path:
    return DATA_DIR / "chroma_db"


def embedding_cache_path() -> Path:
    return DATA_DIR / "embedding_cache.db"


def manifest_path() -> Path:
    """One per store (and per Azure index), so filling one never makes another skip rows it does not have."""
    name = backend()
    if name == "chroma":
        return DATA_DIR / "index_manifest.json"
    if name == "azure_search":
        return DATA_DIR / f"index_manifest_azure_search_{azure_search_index_name()}.json"
    return DATA_DIR / f"index_manifest_{name}.json"


AZURE_SEARCH_DEFAULT_INDEX = "menu-catalogue-v2"  # v2: English word forms for hybrid search
SEARCH_MODES = ("vector", "hybrid")


def search_mode() -> str:
    """``VECTOR_SEARCH_MODE`` (Azure only): ``vector`` matches meaning; ``hybrid`` (default) also matches
    the words themselves, so an exact dish name ranks first. Chroma is always ``vector``."""
    value = os.getenv("VECTOR_SEARCH_MODE", "").strip().lower() or "hybrid"
    if value not in SEARCH_MODES:
        raise ValueError(f"VECTOR_SEARCH_MODE must be one of {SEARCH_MODES}, not {value!r}")
    return value


def azure_search_endpoint() -> str:
    return os.getenv("AZURE_SEARCH_ENDPOINT", "").strip().rstrip("/")


def azure_search_index_name() -> str:
    return os.getenv("AZURE_SEARCH_INDEX_NAME", "").strip() or AZURE_SEARCH_DEFAULT_INDEX


def azure_search_key(*, writable: bool) -> str:
    """The indexing script writes with the admin key; the app reads with the query key (admin key if none)."""
    names = ("AZURE_SEARCH_ADMIN_KEY",) if writable else ("AZURE_SEARCH_QUERY_KEY", "AZURE_SEARCH_ADMIN_KEY")
    return next((os.environ[name].strip() for name in names if os.environ.get(name, "").strip()), "")
