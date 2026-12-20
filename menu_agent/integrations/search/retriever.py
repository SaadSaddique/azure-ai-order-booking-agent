"""LangChain retriever over the catalogue.

The visibility filter is built here from the verified actor and cannot be passed in, so no
caller or chat message can widen it. Results are candidates only: callers keep the records
they got from ``MenuService``.
"""

from __future__ import annotations

from typing import Any

from langchain_core.callbacks import CallbackManagerForRetrieverRun
from langchain_core.documents import Document
from langchain_core.retrievers import BaseRetriever
from langchain_core.vectorstores import VectorStore

from menu_agent.domain.access import ActorContext

from . import config
from .embeddings import build_embeddings
from .factory import count_entries, get_vector_store, store_filter
from .filters import SearchFilter

VISIBILITY_FIELD = {"public": "customer_visible", "private": "sales_visible"}


class VectorSearchError(RuntimeError):
    """The search could not run; the caller continues without it."""


def visibility_filter(actor: ActorContext, reference_domain: str = "") -> dict[str, bool] | None:
    """``None`` for an actor who may see nothing. A Sales Manager searches the private menus only
    (the menu or its group is private); groups and dishes stay "any active one" because the
    approved list from ``MenuService`` decides them."""
    field = VISIBILITY_FIELD.get(actor.catalogue_scope)
    if not field:
        return None
    if actor.catalogue_scope == "private" and reference_domain == "MENU":
        return {field: True, "customer_visible": False}  # the menus a customer cannot see
    return {field: True}


class CatalogueRetriever(BaseRetriever):
    store: VectorStore
    top_k: int = 12

    def _get_relevant_documents(self, query: str, *, run_manager: CallbackManagerForRetrieverRun,
                                actor: ActorContext, reference_domain: str, top_k: int | None = None,
                                equals: dict[str, Any] | None = None,
                                at_most: dict[str, float] | None = None) -> list[Document]:
        visibility = visibility_filter(actor, reference_domain)
        if visibility is None:
            return []
        search = SearchFilter(equals={**(equals or {}), "reference_domain": reference_domain, **visibility},
                              at_most=at_most or {})
        try:
            return self.store.similarity_search(query, k=top_k or self.top_k, filter=store_filter(search))
        except Exception as error:
            raise VectorSearchError("The catalogue search failed.") from error


def open_catalogue_retriever() -> tuple[CatalogueRetriever, int]:
    """One store for the app's lifetime; the first search is warmed up here, not on a customer."""
    store = get_vector_store(build_embeddings(for_search=True))
    entries = count_entries(store)
    if entries:
        store.similarity_search_by_vector([1.0] + [0.0] * (config.EMBEDDING_DIMENSIONS - 1), k=1)
    return CatalogueRetriever(store=store), entries
