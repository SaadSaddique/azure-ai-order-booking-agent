"""Opens the configured vector store. The only file that picks a store product.

Everything else uses LangChain's ``VectorStore`` interface. ``VECTOR_STORE_BACKEND`` chooses
``chroma`` (local folder) or ``azure_search``; each has its filter translation in ``filters.py``.
"""

from __future__ import annotations

from typing import Any

from langchain_core.embeddings import Embeddings
from langchain_core.vectorstores import VectorStore

from . import config
from .filters import SearchFilter, to_chroma, to_odata

BACKENDS = ("chroma", "azure_search")


class VectorStoreConfigurationError(RuntimeError):
    """``VECTOR_STORE_BACKEND`` names a store this code does not support."""


def _backend() -> str:
    name = config.backend()
    if name not in BACKENDS:
        raise VectorStoreConfigurationError(f"Vector store backend not supported: {name}")
    return name


def get_vector_store(embeddings: Embeddings, *, writable: bool = False) -> VectorStore:
    """``writable``: the indexing script, which may create the Azure index and needs the admin key."""
    if _backend() == "azure_search":
        from .azure_search import AzureSearchVectorStore, open_clients

        return AzureSearchVectorStore(open_clients(writable=writable), embeddings)
    from langchain_chroma import Chroma

    config.chroma_path().mkdir(parents=True, exist_ok=True)
    return Chroma(collection_name=config.COLLECTION_NAME, embedding_function=embeddings,
                  persist_directory=str(config.chroma_path()), collection_metadata={"hnsw:space": "cosine"})


def store_filter(search: SearchFilter) -> Any:
    """The filter in the configured store's own format."""
    return to_odata(search) if _backend() == "azure_search" else to_chroma(search)


def count_entries(store: VectorStore) -> int:
    if _backend() == "azure_search":
        return store.count()
    return store._collection.count()
