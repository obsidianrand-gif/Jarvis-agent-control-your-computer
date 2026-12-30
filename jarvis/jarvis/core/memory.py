"""Persistent local memory search using local embedding models only."""

from __future__ import annotations

import asyncio
import inspect
import json
import math
import sqlite3
import threading
import time
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from jarvis.config import Settings


class EmbeddingError(RuntimeError):
    """A local embedding model could not produce a usable vector."""


def _vector(value: Any) -> list[float]:
    if isinstance(value, Mapping):
        value = value.get("embedding", value.get("embeddings", value.get("vector")))
    if hasattr(value, "tolist"):
        value = value.tolist()
    if isinstance(value, (list, tuple)) and value and isinstance(value[0], (list, tuple)):
        value = value[0]
    if not isinstance(value, (list, tuple)) or not value:
        raise EmbeddingError("embedding provider returned no vector")
    try:
        result = [float(item) for item in value]
    except (TypeError, ValueError) as exc:
        raise EmbeddingError("embedding provider returned a non-numeric vector") from exc
    if not all(math.isfinite(item) for item in result):
        raise EmbeddingError("embedding provider returned a non-finite vector")
    return result


async def _await(value: Any) -> Any:
    return await value if inspect.isawaitable(value) else value


def _sync_await(value: Any) -> Any:
    if not inspect.isawaitable(value):
        return value
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(value)
    # A synchronous method cannot block a running event loop.  Callers in that
    # context should use aadd/asearch instead.
    if inspect.iscoroutine(value):
        value.close()
    raise EmbeddingError("async embedding provider requires aadd/asearch")


class OllamaEmbeddings:
    """Local Ollama embeddings, defaulting to ``nomic-embed-text``."""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        model: str | None = None,
        client: Any = None,
        async_client: Any = None,
    ) -> None:
        self.settings = settings or Settings()
        self.model = model or self.settings.embedding_model or "nomic-embed-text"
        self._client = client
        self._async_client = async_client

    def _client_instance(self) -> Any:
        if self._client is None:
            try:
                from ollama import Client
            except ImportError as exc:
                raise EmbeddingError("Ollama client is required for local embeddings") from exc
            self._client = Client(host=self.settings.ollama_base_url)
        return self._client

    def _async_client_instance(self) -> Any:
        if self._async_client is None:
            try:
                from ollama import AsyncClient
            except ImportError as exc:
                raise EmbeddingError("Ollama client is required for local embeddings") from exc
            self._async_client = AsyncClient(host=self.settings.ollama_base_url)
        return self._async_client

    @staticmethod
    def _response_vector(response: Any) -> list[float]:
        if isinstance(response, Mapping):
            embeddings = response.get("embeddings")
            if embeddings is not None:
                return _vector(embeddings)
            return _vector(response)
        embeddings = getattr(response, "embeddings", None)
        if embeddings is not None:
            return _vector(embeddings)
        return _vector(response)

    def embed(self, text: str) -> list[float]:
        client = self._client_instance()
        if hasattr(client, "embed"):
            response = client.embed(model=self.model, input=text)
        else:
            response = client.embeddings(model=self.model, prompt=text)
        return self._response_vector(_sync_await(response))

    async def aembed(self, text: str) -> list[float]:
        client = self._async_client_instance()
        if hasattr(client, "embed"):
            response = client.embed(model=self.model, input=text)
        else:
            response = client.embeddings(model=self.model, prompt=text)
        return self._response_vector(await _await(response))


class SentenceTransformerEmbeddings:
    """Local sentence-transformers embeddings for bge-small or another model.

    ``local_files_only=True`` prevents an implicit download.  Pre-populate the
    model cache or provide a local model path before using this adapter.
    """

    def __init__(
        self,
        model_path: str | None = None,
        *,
        model_name: str = "bge-small-en-v1.5",
        device: str = "cpu",
        model: Any = None,
    ) -> None:
        self.model_path = model_path
        self.model_name = model_name
        self.device = device
        self._model = model

    def _load(self) -> Any:
        if self._model is not None:
            return self._model
        try:
            from sentence_transformers import SentenceTransformer
        except ImportError as exc:
            raise EmbeddingError(
                "sentence-transformers is required for bge embeddings; install jarvis[memory]"
            ) from exc
        source = self.model_path or self.model_name
        self._model = SentenceTransformer(source, device=self.device, local_files_only=True)
        return self._model

    def embed(self, text: str) -> list[float]:
        return _vector(self._load().encode(text, normalize_embeddings=True))

    async def aembed(self, text: str) -> list[float]:
        return await asyncio.to_thread(self.embed, text)


# Short alias useful in configuration/examples.
BGEEmbeddings = SentenceTransformerEmbeddings


def _cosine(left: list[float], right: list[float]) -> float:
    if len(left) != len(right) or not left:
        return 0.0
    dot = sum(a * b for a, b in zip(left, right, strict=True))
    left_norm = sum(item * item for item in left) ** 0.5
    right_norm = sum(item * item for item in right) ** 0.5
    if left_norm == 0 or right_norm == 0:
        return 0.0
    return dot / (left_norm * right_norm)


class LocalMemory:
    """SQLite-backed vector memory with synchronous and async convenience APIs.

    ``add``/``search`` work with synchronous embedding providers.  Use
    ``aadd``/``asearch`` with Ollama's async client or inside an event loop.
    Returned search rows are JSON-friendly dictionaries.
    """

    def __init__(
        self,
        db_path: str | Path | None = None,
        *,
        embeddings: Any = None,
        settings: Settings | None = None,
    ) -> None:
        self.settings = settings or Settings()
        self.db_path = str(db_path or self.settings.memory_db_path)
        if self.db_path != ":memory:":
            Path(self.db_path).expanduser().parent.mkdir(parents=True, exist_ok=True)
        self._connection = sqlite3.connect(
            self.db_path, check_same_thread=False, isolation_level=None
        )
        self._lock = threading.RLock()
        self._connection.execute(
            """
            CREATE TABLE IF NOT EXISTS memories (
                id TEXT PRIMARY KEY,
                text TEXT NOT NULL,
                embedding TEXT NOT NULL,
                metadata TEXT NOT NULL,
                created_at REAL NOT NULL
            )
            """
        )
        self.embeddings = embeddings or self._default_embeddings()

    def _default_embeddings(self) -> Any:
        provider = self.settings.embedding_provider.lower().replace("-", "_")
        if provider == "ollama":
            return OllamaEmbeddings(self.settings)
        if provider in {"sentence_transformers", "sentencetransformers", "bge", "bge_small"}:
            return SentenceTransformerEmbeddings(
                self.settings.embedding_model_path,
                model_name=self.settings.embedding_model,
            )
        raise EmbeddingError(f"unsupported local embedding provider: {provider}")

    def _embed_sync(self, text: str) -> list[float]:
        target = getattr(self.embeddings, "embed", None) or getattr(self.embeddings, "encode", None)
        if not callable(target):
            raise EmbeddingError("embedding provider must expose embed() or encode()")
        return _vector(_sync_await(target(text)))

    async def _embed_async(self, text: str) -> list[float]:
        target = (
            getattr(self.embeddings, "aembed", None)
            or getattr(self.embeddings, "embed", None)
            or getattr(self.embeddings, "encode", None)
        )
        if not callable(target):
            raise EmbeddingError("embedding provider must expose embed() or encode()")
        return _vector(await _await(target(text)))

    @staticmethod
    def _validate_text(text: str) -> None:
        if not isinstance(text, str) or not text.strip():
            raise ValueError("memory text must be a non-empty string")
        if len(text.encode("utf-8")) > 100_000:
            raise ValueError("memory text exceeds 100 KiB")

    def _add_vector(self, text: str, vector: list[float], metadata: Mapping[str, Any]) -> str:
        self._validate_text(text)
        if not isinstance(metadata, Mapping):
            raise TypeError("metadata must be a mapping")
        item_id = uuid.uuid4().hex
        try:
            encoded_metadata = json.dumps(dict(metadata), sort_keys=True, default=str)
        except (TypeError, ValueError) as exc:
            raise ValueError("metadata must be JSON serializable") from exc
        with self._lock:
            self._connection.execute(
                "INSERT INTO memories(id, text, embedding, metadata, created_at) VALUES(?,?,?,?,?)",
                (item_id, text, json.dumps(vector), encoded_metadata, time.time()),
            )
        return item_id

    def add(self, text: str, metadata: Mapping[str, Any] | None = None) -> str:
        values = {} if metadata is None else metadata
        return self._add_vector(text, self._embed_sync(text), values)

    async def aadd(self, text: str, metadata: Mapping[str, Any] | None = None) -> str:
        values = {} if metadata is None else metadata
        return self._add_vector(text, await self._embed_async(text), values)

    add_async = aadd

    def _rows(self) -> list[tuple[str, str, list[float], dict[str, Any]]]:
        with self._lock:
            rows = self._connection.execute(
                "SELECT id, text, embedding, metadata FROM memories"
            ).fetchall()
        result = []
        for item_id, text, embedding, metadata in rows:
            try:
                result.append((item_id, text, _vector(json.loads(embedding)), json.loads(metadata)))
            except (ValueError, TypeError, EmbeddingError):
                # A corrupt row must not make the whole memory unreadable.
                continue
        return result

    def _search_vector(
        self, query: list[float], limit: int, threshold: float
    ) -> list[dict[str, Any]]:
        if not 1 <= limit <= 100:
            raise ValueError("limit must be between 1 and 100")
        if not 0.0 <= threshold <= 1.0:
            raise ValueError("threshold must be between 0 and 1")
        matches = []
        for item_id, text, vector, metadata in self._rows():
            score = _cosine(query, vector)
            if score >= threshold:
                matches.append({"id": item_id, "text": text, "score": score, "metadata": metadata})
        matches.sort(key=lambda item: item["score"], reverse=True)
        return matches[:limit]

    def search(self, query: str, *, limit: int = 5, threshold: float = 0.0) -> list[dict[str, Any]]:
        self._validate_text(query)
        return self._search_vector(self._embed_sync(query), limit, threshold)

    async def asearch(
        self, query: str, *, limit: int = 5, threshold: float = 0.0
    ) -> list[dict[str, Any]]:
        self._validate_text(query)
        return self._search_vector(await self._embed_async(query), limit, threshold)

    search_async = asearch

    def delete(self, item_id: str) -> bool:
        with self._lock:
            cursor = self._connection.execute("DELETE FROM memories WHERE id = ?", (item_id,))
            return cursor.rowcount > 0

    def clear(self) -> None:
        with self._lock:
            self._connection.execute("DELETE FROM memories")

    def close(self) -> None:
        with self._lock:
            self._connection.close()

    def __enter__(self) -> LocalMemory:
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()


MemoryStore = LocalMemory
LocalMemoryStore = LocalMemory


__all__ = [
    "BGEEmbeddings",
    "EmbeddingError",
    "LocalMemory",
    "LocalMemoryStore",
    "MemoryStore",
    "OllamaEmbeddings",
    "SentenceTransformerEmbeddings",
]
