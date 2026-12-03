"""Embedding providers.

`OpenAIEmbedder` is the only provider used by the application. The OpenAI SDK retries
transient failures (429/5xx/timeouts) with exponential backoff (`max_retries`).
Query embeddings are cached in-process (bounded LRU) because employees ask the same
questions repeatedly; document embeddings are reused across ingestion runs by chunk_id.
"""
from __future__ import annotations

from collections import OrderedDict
from threading import Lock
from typing import Protocol

from app.config import Settings, get_settings


class Embedder(Protocol):
    model: str
    dim: int

    def embed_documents(self, texts: list[str]) -> list[list[float]]: ...
    def embed_query(self, text: str, timeout: float | None = None, max_retries: int | None = None) -> list[float]: ...


class OpenAIEmbedder:
    def __init__(self, settings: Settings | None = None, cache_size: int = 2048):
        from openai import OpenAI

        s = settings or get_settings()
        if not s.openai_api_key:
            raise RuntimeError("OPENAI_API_KEY is not configured")
        self.model = s.embedding_model
        self.dim = s.embedding_dim
        self._client = OpenAI(
            api_key=s.openai_api_key.get_secret_value(),
            timeout=s.openai_timeout_s,
            max_retries=s.openai_max_retries,
        )
        self._cache: OrderedDict[str, list[float]] = OrderedDict()
        self._cache_size = cache_size
        self._lock = Lock()

    def _embed(self, texts: list[str], timeout: float | None = None, max_retries: int | None = None) -> list[list[float]]:
        kwargs = {"model": self.model, "input": texts}
        if self.model.startswith("text-embedding-3"):
            kwargs["dimensions"] = self.dim
        client = self._client
        if timeout is not None or max_retries is not None:
            client = client.with_options(
                **({"timeout": timeout} if timeout is not None else {}),
                **({"max_retries": max_retries} if max_retries is not None else {}),
            )
        resp = client.embeddings.create(**kwargs)
        vectors = [d.embedding for d in sorted(resp.data, key=lambda d: d.index)]
        if any(len(v) != self.dim for v in vectors):
            raise RuntimeError(f"embedding dimension mismatch: expected {self.dim}")
        return vectors

    def embed_documents(self, texts: list[str], batch_size: int = 64) -> list[list[float]]:
        out: list[list[float]] = []
        for i in range(0, len(texts), batch_size):
            out.extend(self._embed(texts[i : i + batch_size]))
        return out

    def embed_query(self, text: str, timeout: float | None = None, max_retries: int | None = None) -> list[float]:
        with self._lock:
            if text in self._cache:
                self._cache.move_to_end(text)
                return self._cache[text]
        vec = self._embed([text], timeout, max_retries)[0]
        with self._lock:
            self._cache[text] = vec
            if len(self._cache) > self._cache_size:
                self._cache.popitem(last=False)
        return vec
