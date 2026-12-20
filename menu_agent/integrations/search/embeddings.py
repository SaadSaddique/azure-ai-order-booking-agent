"""Embeddings with batching, token pacing, retries and saved vectors.

``PacedEmbeddings`` keeps indexing under the Azure quota: at most ``batch_size`` texts per request,
and a wait whenever the last minute's tokens would pass the limit. A rate-limit error waits and
retries, so a quota problem pauses the run. Tokens are estimated from characters, on the high side.
"""

from __future__ import annotations

import logging
import os
import time
from collections import deque
from collections.abc import Callable
from typing import Any, TypeVar

from langchain_classic.embeddings import CacheBackedEmbeddings
from langchain_core.embeddings import Embeddings
from langchain_openai import OpenAIEmbeddings

from . import config
from .embedding_cache import SqliteByteStore

logger = logging.getLogger(__name__)
T = TypeVar("T")

CHARACTERS_PER_TOKEN = 3  # about 4 in practice; lower on purpose, so the estimate stays above the real count
MAX_WAIT_SECONDS = 60.0
INDEXING_TIMEOUT_SECONDS = 60.0
SEARCH_TIMEOUT_SECONDS = 5.0  # a customer is waiting; on failure the agent works without the search


class EmbeddingConfigurationError(RuntimeError):
    """The embedding settings are incomplete."""


def _setting(*names: str) -> str:
    return next((os.environ[name] for name in names if os.environ.get(name)), "")


def _estimate(text: str) -> int:
    return len(text) // CHARACTERS_PER_TOKEN + 1


def _retryable(error: Exception) -> bool:
    status = getattr(error, "status_code", None)
    if status is not None:
        return status == 429 or status >= 500
    return type(error).__name__ in {"APITimeoutError", "APIConnectionError"}


def _retry_delay(error: Exception, attempt: int) -> float:
    headers = getattr(getattr(error, "response", None), "headers", None) or {}
    try:
        return min(float(headers.get("retry-after", "")), MAX_WAIT_SECONDS)
    except ValueError:
        return min(2.0 ** attempt, MAX_WAIT_SECONDS)


class PacedEmbeddings(Embeddings):
    def __init__(self, embedder: Embeddings, *, batch_size: int = config.BATCH_SIZE,
                 tokens_per_minute: int | None = None, max_attempts: int = 6,
                 sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic) -> None:
        self._embedder = embedder
        self._batch_size = batch_size
        self._limit = tokens_per_minute or config.tokens_per_minute()
        self._max_attempts = max(1, max_attempts)
        self._sleep = sleep
        self._clock = clock
        self._spent: deque[tuple[float, int]] = deque()

    def _pace(self, tokens: int) -> None:
        while True:
            now = self._clock()
            while self._spent and now - self._spent[0][0] >= 60.0:
                self._spent.popleft()
            used = sum(amount for _, amount in self._spent)
            if not self._spent or used + tokens <= self._limit:  # an oversized batch still goes through alone
                self._spent.append((now, tokens))
                return
            self._sleep(max(60.0 - (now - self._spent[0][0]), 0.1))

    def _attempt(self, call: Callable[[], T]) -> T:
        for attempt in range(1, self._max_attempts + 1):
            try:
                return call()
            except Exception as error:
                if attempt == self._max_attempts or not _retryable(error):
                    raise
                delay = _retry_delay(error, attempt)
                logger.warning("embedding_retry attempt=%s wait=%.0fs", attempt, delay)
                self._sleep(delay)
        raise AssertionError("unreachable")

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        vectors: list[list[float]] = []
        for start in range(0, len(texts), self._batch_size):
            batch = texts[start:start + self._batch_size]
            self._pace(sum(_estimate(text) for text in batch))
            vectors += self._attempt(lambda current=batch: self._embedder.embed_documents(current))
        return vectors

    def embed_query(self, text: str) -> list[float]:
        self._pace(_estimate(text))
        return self._attempt(lambda: self._embedder.embed_query(text))


def _azure_embedder(timeout: float) -> OpenAIEmbeddings:
    deployment = _setting("AZURE_OPENAI_EMBEDDING_DEPLOYMENT", "AZURE_OPENAI_EMBEDDING_MODEL")
    api_key = _setting("AZURE_OPENAI_EMBEDDING_API_KEY", "AZURE_OPENAI_API_KEY")
    base_url = _setting("AZURE_OPENAI_EMBEDDING_BASE_URL", "AZURE_OPENAI_BASE_URL")
    if not (deployment and api_key and base_url):
        raise EmbeddingConfigurationError("The Azure OpenAI embedding settings are missing from .env")
    return OpenAIEmbeddings(model=deployment, dimensions=config.EMBEDDING_DIMENSIONS, api_key=api_key,
                            base_url=base_url, chunk_size=config.BATCH_SIZE, max_retries=0, timeout=timeout,
                            check_embedding_ctx_length=False)


def cached(embedder: Embeddings, namespace: str, **options: Any) -> CacheBackedEmbeddings:
    return CacheBackedEmbeddings.from_bytes_store(
        embedder, SqliteByteStore(config.embedding_cache_path()), namespace=namespace,
        batch_size=config.BATCH_SIZE, query_embedding_cache=True, key_encoder="sha256", **options)


def build_embeddings(*, for_search: bool = False) -> CacheBackedEmbeddings:
    """``for_search``: one quick attempt for a live conversation. Otherwise paced and patient, for indexing."""
    timeout = SEARCH_TIMEOUT_SECONDS if for_search else INDEXING_TIMEOUT_SECONDS
    embedder = _azure_embedder(timeout)
    paced = PacedEmbeddings(embedder, max_attempts=1 if for_search else 6)
    return cached(paced, f"{embedder.model}-{config.EMBEDDING_DIMENSIONS}")
