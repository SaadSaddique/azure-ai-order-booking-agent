"""Azure AI Search as a LangChain ``VectorStore``, so the indexer and retriever stay unchanged.

Same behaviour as the Chroma store: cosine similarity, filters applied before the nearest
entries are picked, the same metadata returned. ``VECTOR_SEARCH_MODE=hybrid`` (default)
also matches the query's words, so exact dish names rank first; ``vector`` is meaning only, as Chroma. Each metadata key is its own typed, filterable
field (LangChain's ready-made ``AzureSearch`` puts it in one JSON text field, which cannot be
filtered reliably). A metadata key the schema does not know fails loudly instead of being lost.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import Any

from langchain_core.documents import Document
from langchain_core.embeddings import Embeddings
from langchain_core.vectorstores import VectorStore

from . import config

KEY_FIELD, TEXT_FIELD, VECTOR_FIELD = "id", "content", "content_vector"
VECTOR_PROFILE, VECTOR_ALGORITHM = "catalogue-vector-profile", "catalogue-hnsw"
TEXT_ANALYZER = "en.microsoft"  # English word forms: "curries" finds "curry", "dishes" finds "dish"
DELETE_BATCH = 1000
# Hybrid: each half brings this many candidates and Azure merges the two rankings (reciprocal rank
# fusion); more than ``k`` so an entry ranked well by only one half can still make the top ``k``.
HYBRID_CANDIDATES = 50

# Metadata written by integrations/search/documents.py, with its Azure type.
METADATA_FIELDS: dict[str, str] = {
    "reference_domain": "Edm.String",
    "reference_code": "Edm.String",
    "reference_label": "Edm.String",
    "source_label": "Edm.String",       # the original name; reference_label is the display name
    "parent_code": "Edm.String",
    "menu_group_code": "Edm.String",
    "dish_category": "Edm.String",
    "active_flag": "Edm.Boolean",
    "is_public": "Edm.Boolean",
    "customer_visible": "Edm.Boolean",
    "sales_visible": "Edm.Boolean",
    "minPax": "Edm.Int32",
    "noItem": "Edm.Int32",
    "price": "Edm.Double",
}
SELECTED_FIELDS = [KEY_FIELD, TEXT_FIELD, *METADATA_FIELDS]


class AzureSearchConfigurationError(RuntimeError):
    """The Azure AI Search settings are missing, or the index does not match this code."""


class AzureSearchWriteError(RuntimeError):
    """Azure AI Search did not accept every entry of a batch."""


def build_index(name: str, dimensions: int = config.EMBEDDING_DIMENSIONS) -> Any:
    from azure.search.documents.indexes.models import (
        HnswAlgorithmConfiguration,
        HnswParameters,
        SearchField,
        SearchFieldDataType,
        SearchIndex,
        SimpleField,
        VectorSearch,
        VectorSearchAlgorithmMetric,
        VectorSearchProfile,
    )

    fields = [
        SimpleField(name=KEY_FIELD, type=SearchFieldDataType.String, key=True, filterable=True),
        SearchField(name=TEXT_FIELD, type=SearchFieldDataType.String, searchable=True, analyzer_name=TEXT_ANALYZER),
        SearchField(name=VECTOR_FIELD, type=SearchFieldDataType.Collection(SearchFieldDataType.Single),
                    searchable=True, hidden=True, vector_search_dimensions=dimensions,
                    vector_search_profile_name=VECTOR_PROFILE),
    ]
    fields += [SimpleField(name=name, type=kind, filterable=True) for name, kind in METADATA_FIELDS.items()]
    vector_search = VectorSearch(
        algorithms=[HnswAlgorithmConfiguration(name=VECTOR_ALGORITHM,
                                               parameters=HnswParameters(metric=VectorSearchAlgorithmMetric.COSINE))],
        profiles=[VectorSearchProfile(name=VECTOR_PROFILE, algorithm_configuration_name=VECTOR_ALGORITHM)])
    return SearchIndex(name=name, fields=fields, vector_search=vector_search)


def ensure_index(index_client: Any, name: str, dimensions: int = config.EMBEDDING_DIMENSIONS) -> None:
    """Creates the index when it is missing and adds new metadata fields (Azure allows adding fields);
    refuses an index whose existing fields differ from this code."""
    from azure.core.exceptions import ResourceNotFoundError

    try:
        existing = index_client.get_index(name)
    except ResourceNotFoundError:
        index_client.create_index(build_index(name, dimensions))
        return
    have = {field.name: field for field in existing.fields}
    new_metadata = [field for field in build_index(name, dimensions).fields
                    if field.name in METADATA_FIELDS and field.name not in have]
    if new_metadata:
        existing.fields = [*existing.fields, *new_metadata]
        index_client.create_or_update_index(existing)
        have.update({field.name: field for field in new_metadata})
    missing = sorted(set(SELECTED_FIELDS + [VECTOR_FIELD]) - set(have))
    vector = have.get(VECTOR_FIELD)
    analyzer = getattr(have.get(TEXT_FIELD), "analyzer_name", None)
    if missing or vector is None or vector.vector_search_dimensions != dimensions or analyzer != TEXT_ANALYZER:
        raise AzureSearchConfigurationError(
            f"Index {name!r} does not match this code (missing fields: {missing or 'none'}, "
            f"vector size: {getattr(vector, 'vector_search_dimensions', None)}, expected {dimensions}; "
            f"text analyzer: {analyzer}, expected {TEXT_ANALYZER}). "
            "Use a new AZURE_SEARCH_INDEX_NAME or delete the old index.")


def open_clients(*, writable: bool) -> Any:
    """The search client; with ``writable`` it also makes sure the index exists (admin key needed)."""
    from azure.core.credentials import AzureKeyCredential
    from azure.search.documents import SearchClient
    from azure.search.documents.indexes import SearchIndexClient

    endpoint, key, name = (config.azure_search_endpoint(), config.azure_search_key(writable=writable),
                           config.azure_search_index_name())
    if not (endpoint and key):
        needed = "AZURE_SEARCH_ADMIN_KEY" if writable else "AZURE_SEARCH_QUERY_KEY or AZURE_SEARCH_ADMIN_KEY"
        raise AzureSearchConfigurationError(f"Set AZURE_SEARCH_ENDPOINT and {needed} in .env")
    credential = AzureKeyCredential(key)
    if writable:
        ensure_index(SearchIndexClient(endpoint, credential), name)
    return SearchClient(endpoint, name, credential)


def _metadata(item: dict[str, Any]) -> dict[str, Any]:
    # Chroma returns only the keys an entry has; Azure returns every field, unset ones as null.
    return {name: item[name] for name in METADATA_FIELDS if item.get(name) is not None}


def _relevance(item: dict[str, Any]) -> float | None:
    """A hit's relevance in ``[0, 1]`` (1 = closest), or ``None`` when the store returned no score.

    Prefers the semantic reranker score (Azure's run 0-4) when the index has a semantic
    configuration; otherwise the cosine ``@search.score`` (the COSINE metric already yields ~[0, 1]).
    A hybrid search's ``@search.score`` is a reciprocal-rank-fusion value, not a similarity, so a
    scored search must query the vector half only (see ``similarity_search_with_relevance_scores``).
    """
    reranker = item.get("@search.reranker_score")
    if reranker is not None:
        return min(max(float(reranker) / 4.0, 0.0), 1.0)
    score = item.get("@search.score")
    if score is None:
        return None
    return min(max(float(score), 0.0), 1.0)


class AzureSearchVectorStore(VectorStore):
    def __init__(self, client: Any, embedding: Embeddings) -> None:
        self.client = client
        self._embedding = embedding

    @property
    def embeddings(self) -> Embeddings:
        return self._embedding

    def add_texts(self, texts: Iterable[str], metadatas: list[dict] | None = None, *,
                  ids: list[str] | None = None, **kwargs: Any) -> list[str]:
        texts = list(texts)
        if ids is None or len(ids) != len(texts):
            raise ValueError("Every catalogue entry needs its own id.")
        metadatas = metadatas or [{} for _ in texts]
        unknown = sorted({key for metadata in metadatas for key in metadata} - set(METADATA_FIELDS))
        if unknown:
            raise AzureSearchConfigurationError(f"Metadata not in the Azure index schema: {unknown}")
        vectors = self._embedding.embed_documents(texts)
        entries = [{KEY_FIELD: entry_id, TEXT_FIELD: text, VECTOR_FIELD: vector, **metadata}
                   for entry_id, text, vector, metadata in zip(ids, texts, vectors, metadatas)]
        # upload replaces the whole entry, like Chroma's upsert: a field the row lost is cleared too
        failed = [result.key for result in self.client.upload_documents(documents=entries) if not result.succeeded]
        if failed:
            raise AzureSearchWriteError(f"{len(failed)} entries were not written, e.g. {failed[:3]}")
        return list(ids)

    def delete(self, ids: list[str] | None = None, **kwargs: Any) -> bool | None:
        ids = list(ids or [])
        for start in range(0, len(ids), DELETE_BATCH):
            batch = [{KEY_FIELD: entry_id} for entry_id in ids[start:start + DELETE_BATCH]]
            failed = [result.key for result in self.client.delete_documents(documents=batch) if not result.succeeded]
            if failed:
                raise AzureSearchWriteError(f"{len(failed)} entries were not removed, e.g. {failed[:3]}")
        return True

    def get_by_ids(self, ids: Sequence[str], /) -> list[Document]:
        from azure.core.exceptions import ResourceNotFoundError

        found = []
        for entry_id in ids:
            try:
                item = self.client.get_document(key=entry_id, selected_fields=SELECTED_FIELDS)
            except ResourceNotFoundError:
                continue
            found.append(Document(id=item[KEY_FIELD], page_content=item.get(TEXT_FIELD) or "",
                                  metadata=_metadata(item)))
        return found

    def count(self) -> int:
        from azure.core.exceptions import ResourceNotFoundError

        try:
            return int(self.client.get_document_count())
        except ResourceNotFoundError:
            return 0  # no index yet: a report run before the first --apply

    def _search(self, embedding: Sequence[float], k: int, filter: str | None, text: str | None) -> list[Document]:
        return [document for document, _ in self._search_scored(embedding, k, filter, text)]

    def _search_scored(self, embedding: Sequence[float], k: int, filter: str | None,
                       text: str | None) -> list[tuple[Document, float | None]]:
        """As ``_search``, but each hit carries its relevance (see ``_relevance``).

        ``text``: hybrid, the words are matched too. The filter limits both halves before ranking.
        """
        from azure.search.documents.models import VectorFilterMode, VectorizedQuery

        neighbours = max(k, HYBRID_CANDIDATES) if text else k
        query = VectorizedQuery(vector=list(embedding), k_nearest_neighbors=neighbours, fields=VECTOR_FIELD)
        options: dict[str, Any] = {"search_fields": [TEXT_FIELD]} if text else {}
        results = self.client.search(search_text=text, vector_queries=[query], filter=filter, top=k,
                                     select=SELECTED_FIELDS, vector_filter_mode=VectorFilterMode.PRE_FILTER,
                                     **options)
        return [(Document(id=item[KEY_FIELD], page_content=item.get(TEXT_FIELD) or "", metadata=_metadata(item)),
                 _relevance(item)) for item in results]

    def similarity_search_by_vector(self, embedding: Sequence[float], k: int = 4, filter: str | None = None,
                                    **kwargs: Any) -> list[Document]:
        return self._search(embedding, k, filter, None)  # no words to match: always by meaning

    def similarity_search(self, query: str, k: int = 4, filter: str | None = None, **kwargs: Any) -> list[Document]:
        text = query if config.search_mode() == "hybrid" and query.strip() else None
        return self._search(self._embedding.embed_query(query), k, filter, text)

    def similarity_search_with_relevance_scores(self, query: str, k: int = 4, filter: str | None = None,
                                                **kwargs: Any) -> list[tuple[Document, float]]:
        """Catalogue candidates for ``query`` with a relevance in ``[0, 1]`` (1 = closest).

        Scored by meaning (the vector/cosine half) regardless of ``VECTOR_SEARCH_MODE``: a hybrid
        search fuses two rankings into a reciprocal-rank-fusion ``@search.score`` that is not a
        similarity and not comparable to a confidence threshold, so scoring always uses the vector
        half. LangChain's base ``VectorStore`` leaves this method unimplemented (it needs a
        store-specific relevance function), so without this override every call would raise
        ``NotImplementedError``.
        """
        return self._search_scored(self._embedding.embed_query(query), k, filter, None)

    @classmethod
    def from_texts(cls, texts: list[str], embedding: Embeddings, metadatas: list[dict] | None = None, *,
                   ids: list[str] | None = None, **kwargs: Any) -> AzureSearchVectorStore:
        store = cls(open_clients(writable=True), embedding)
        store.add_texts(texts, metadatas, ids=ids)
        return store
