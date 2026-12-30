"""Session and persistent semantic/episodic memory with local embeddings.

SQLite is the MVP default.  Setting a Postgres DSN selects a pgvector-backed
long-term store; no cloud embedding provider is used implicitly.  Text and
metadata are redacted before they are embedded or persisted.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import math
import re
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


# These are deliberately conservative, pattern-based redactions.  They are not a
# substitute for a operator-reviewed PII policy, but common identifiers never reach
# an embedding provider or the memory database in their original form.
_PII_PATTERNS = (
    re.compile(
        r"(?i)\b(?:api[_ -]?key|access[_ -]?token|auth[_ -]?token|refresh[_ -]?token|"
        r"secret|password|passwd|authorization|credential|token|pin|ssn)"
        r"\b\s*[:=]\s*\S+"
    ),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/-]+=*"),
    re.compile(r"[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}", re.I),
    re.compile(r"\b\d{3}-\d{2}-\d{4}\b"),
    re.compile(r"(?<!\d)(?:\d[ -]*?){13,19}(?!\d)"),
    re.compile(r"(?<!\d)(?:\+?\d{1,3}[-.\s]?)?\(?\d{3}\)?[-.\s]?\d{3}[-.\s]?\d{4}(?!\d)"),
)
_SENSITIVE_KEYS = {
    "api_key",
    "apikey",
    "authorization",
    "cookie",
    "credential",
    "credentials",
    "email",
    "password",
    "passwd",
    "phone",
    "phone_number",
    "pin",
    "secret",
    "ssn",
    "token",
}


def redact_pii(value: Any) -> Any:
    """Recursively redact common PII/credentials before storage or embedding."""
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        for key, item in value.items():
            normalized = str(key).strip().lower().replace("-", "_")
            result[str(key)] = "[REDACTED]" if normalized in _SENSITIVE_KEYS else redact_pii(item)
        return result
    if isinstance(value, (list, tuple)):
        return [redact_pii(item) for item in value]
    if isinstance(value, str):
        for pattern in _PII_PATTERNS:
            value = pattern.sub("[REDACTED]", value)
        return value
    return value


# Descriptive alias for callers that prefer an explicit memory-oriented name.
redact_memory_text = redact_pii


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
    # A synchronous method cannot block a running event loop. Callers in that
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
    """Local sentence-transformers embeddings without implicit model downloads."""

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


def _identifier(value: Any, label: str, *, maximum: int = 128) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        raise ValueError(f"{label} must be a non-empty string of at most {maximum} characters")
    if any(ord(char) < 32 for char in value):
        raise ValueError(f"{label} contains control characters")
    return value.strip()


def _limit(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 100:
        raise ValueError("limit must be between 1 and 100")
    return value


def _threshold(value: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("threshold must be numeric")
    if not math.isfinite(float(value)) or not 0.0 <= float(value) <= 1.0:
        raise ValueError("threshold must be between 0 and 1")
    return float(value)


class SessionMemory:
    """Bounded, expiring short-term memory keyed by session ID."""

    def __init__(
        self, *, max_entries: int = 100, ttl_seconds: float = 3600.0, clock: Any = time.time
    ) -> None:
        if max_entries < 1 or not math.isfinite(float(ttl_seconds)) or ttl_seconds <= 0:
            raise ValueError("session memory bounds must be positive")
        self.max_entries = int(max_entries)
        self.ttl_seconds = float(ttl_seconds)
        self.clock = clock
        self._sessions: dict[str, list[dict[str, Any]]] = {}
        self._lock = threading.RLock()

    def _expire(self, session_id: str, now: float) -> None:
        entries = self._sessions.get(session_id, [])
        self._sessions[session_id] = [
            entry for entry in entries if float(entry["expires_at"]) > now
        ]
        if not self._sessions[session_id]:
            self._sessions.pop(session_id, None)

    def add(
        self,
        session_id: str,
        text: str,
        metadata: Mapping[str, Any] | None = None,
        *,
        ttl_seconds: float | None = None,
    ) -> str:
        session_id = _identifier(session_id, "session_id")
        if not isinstance(text, str) or not text.strip() or len(text.encode("utf-8")) > 100_000:
            raise ValueError("memory text must be a non-empty string of at most 100 KiB")
        if not isinstance(metadata, (Mapping, type(None))):
            raise TypeError("metadata must be a mapping")
        ttl = self.ttl_seconds if ttl_seconds is None else float(ttl_seconds)
        if not math.isfinite(ttl) or ttl <= 0:
            raise ValueError("ttl_seconds must be positive")
        now = float(self.clock())
        item = {
            "id": uuid.uuid4().hex,
            "text": redact_pii(text),
            "metadata": redact_pii(dict(metadata or {})),
            "created_at": now,
            "expires_at": now + ttl,
        }
        with self._lock:
            self._expire(session_id, now)
            entries = self._sessions.setdefault(session_id, [])
            entries.append(item)
            del entries[: max(0, len(entries) - self.max_entries)]
        return item["id"]

    write = add

    def read(
        self, session_id: str, query: str | None = None, *, limit: int = 50
    ) -> list[dict[str, Any]]:
        session_id = _identifier(session_id, "session_id")
        limit = _limit(limit)
        if query is not None and (not isinstance(query, str) or not query.strip()):
            raise ValueError("query must be a non-empty string")
        with self._lock:
            self._expire(session_id, float(self.clock()))
            entries = list(self._sessions.get(session_id, ()))
        if query is not None:
            needle = redact_pii(query).casefold()
            entries = [entry for entry in entries if needle in entry["text"].casefold()]
        return [dict(entry) for entry in entries[-limit:]]

    def get(self, session_id: str, item_id: str) -> dict[str, Any] | None:
        session_id = _identifier(session_id, "session_id")
        with self._lock:
            self._expire(session_id, float(self.clock()))
            entry = next(
                (item for item in self._sessions.get(session_id, ()) if item["id"] == item_id),
                None,
            )
            return dict(entry) if entry is not None else None

    def forget(self, session_id: str, item_id: str | None = None) -> bool:
        session_id = _identifier(session_id, "session_id")
        with self._lock:
            if item_id is None:
                return self._sessions.pop(session_id, None) is not None
            entries = self._sessions.get(session_id, [])
            remaining = [entry for entry in entries if entry["id"] != item_id]
            if len(remaining) == len(entries):
                return False
            if remaining:
                self._sessions[session_id] = remaining
            else:
                self._sessions.pop(session_id, None)
            return True

    delete = forget

    def clear(self, session_id: str | None = None) -> int:
        with self._lock:
            if session_id is not None:
                return int(
                    self._sessions.pop(_identifier(session_id, "session_id"), None) is not None
                )
            count = sum(len(entries) for entries in self._sessions.values())
            self._sessions.clear()
            return count

    def close(self) -> None:
        # Session memory is intentionally short-lived; closing does not persist it.
        return None


class LocalMemory:
    """SQLite-backed semantic/episodic vector memory.

    The original ``add``/``search`` API remains available.  Metadata can carry
    ``kind`` (semantic, episodic, or session), ``user_id``, and ``session_id``;
    dedicated helpers make those fields explicit.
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
        self._closed = False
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
        columns = {row[1] for row in self._connection.execute("PRAGMA table_info(memories)")}
        additions = {
            "kind": "TEXT NOT NULL DEFAULT 'semantic'",
            "session_id": "TEXT",
            "user_id": "TEXT",
            "expires_at": "REAL",
        }
        for name, declaration in additions.items():
            if name not in columns:
                self._connection.execute(f"ALTER TABLE memories ADD COLUMN {name} {declaration}")
        self._connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_memories_user_kind ON memories(user_id, kind)"
        )
        self._connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_memories_session ON memories(session_id)"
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

    def _prepare(
        self,
        text: str,
        metadata: Mapping[str, Any] | None,
        *,
        kind: str | None,
        session_id: str | None,
        user_id: str | None,
        ttl_seconds: float | None,
    ) -> tuple[str, dict[str, Any], str | None, str | None, str | None, float | None]:
        self._validate_text(text)
        if metadata is not None and not isinstance(metadata, Mapping):
            raise TypeError("metadata must be a mapping")
        clean = redact_pii(text)
        values = redact_pii(dict(metadata or {}))
        selected_kind = kind or values.get("kind") or "semantic"
        selected_session = session_id or values.get("session_id")
        selected_user = user_id or values.get("user_id") or "local"
        if not isinstance(selected_kind, str) or not selected_kind.strip():
            raise ValueError("kind must be a non-empty string")
        selected_kind = selected_kind.strip()
        if selected_session is not None:
            selected_session = _identifier(selected_session, "session_id")
        selected_user = _identifier(selected_user, "user_id")
        values.update(
            {"kind": selected_kind, "session_id": selected_session, "user_id": selected_user}
        )
        expires_at = values.get("expires_at")
        if ttl_seconds is not None:
            ttl = float(ttl_seconds)
            if not math.isfinite(ttl) or ttl <= 0:
                raise ValueError("ttl_seconds must be positive")
            expires_at = time.time() + ttl
        if expires_at is not None:
            expires_at = float(expires_at)
            if not math.isfinite(expires_at):
                raise ValueError("expires_at must be finite")
            values["expires_at"] = expires_at
        return clean, values, selected_kind, selected_session, selected_user, expires_at

    def _add_vector(
        self,
        text: str,
        vector: list[float],
        metadata: Mapping[str, Any],
        *,
        kind: str | None = None,
        session_id: str | None = None,
        user_id: str | None = None,
        expires_at: float | None = None,
    ) -> str:
        clean, values, selected_kind, selected_session, selected_user, expires_at = self._prepare(
            text,
            metadata,
            kind=kind,
            session_id=session_id,
            user_id=user_id,
            ttl_seconds=None,
        )
        if expires_at is not None:
            values["expires_at"] = expires_at
        item_id = uuid.uuid4().hex
        encoded_metadata = json.dumps(values, sort_keys=True, default=str)
        with self._lock:
            self._connection.execute(
                """
                INSERT INTO memories(
                    id, text, embedding, metadata, created_at, kind, session_id, user_id, expires_at
                ) VALUES(?,?,?,?,?,?,?,?,?)
                """,
                (
                    item_id,
                    clean,
                    json.dumps(vector),
                    encoded_metadata,
                    time.time(),
                    selected_kind,
                    selected_session,
                    selected_user,
                    expires_at,
                ),
            )
        return item_id

    def add(
        self,
        text: str,
        metadata: Mapping[str, Any] | None = None,
        *,
        kind: str | None = None,
        session_id: str | None = None,
        user_id: str | None = None,
        ttl_seconds: float | None = None,
    ) -> str:
        clean, values, selected_kind, selected_session, selected_user, expires_at = self._prepare(
            text,
            metadata,
            kind=kind,
            session_id=session_id,
            user_id=user_id,
            ttl_seconds=ttl_seconds,
        )
        return self._add_vector(
            clean,
            self._embed_sync(clean),
            values,
            kind=selected_kind,
            session_id=selected_session,
            user_id=selected_user,
            expires_at=expires_at,
        )

    async def aadd(
        self,
        text: str,
        metadata: Mapping[str, Any] | None = None,
        *,
        kind: str | None = None,
        session_id: str | None = None,
        user_id: str | None = None,
        ttl_seconds: float | None = None,
    ) -> str:
        clean, values, selected_kind, selected_session, selected_user, expires_at = self._prepare(
            text,
            metadata,
            kind=kind,
            session_id=session_id,
            user_id=user_id,
            ttl_seconds=ttl_seconds,
        )
        return self._add_vector(
            clean,
            await self._embed_async(clean),
            values,
            kind=selected_kind,
            session_id=selected_session,
            user_id=selected_user,
            expires_at=expires_at,
        )

    add_async = aadd

    def add_long_term(
        self,
        text: str,
        metadata: Mapping[str, Any] | None = None,
        *,
        kind: str = "semantic",
        user_id: str | None = None,
        session_id: str | None = None,
    ) -> str:
        if kind == "session":
            raise ValueError("use add_session for short-term session memory")
        return self.add(text, metadata, kind=kind, user_id=user_id, session_id=session_id)

    def add_episodic(
        self,
        text: str,
        metadata: Mapping[str, Any] | None = None,
        *,
        user_id: str | None = None,
        session_id: str | None = None,
    ) -> str:
        return self.add_long_term(
            text, metadata, kind="episodic", user_id=user_id, session_id=session_id
        )

    def add_session(
        self,
        session_id: str,
        text: str,
        metadata: Mapping[str, Any] | None = None,
        *,
        ttl_seconds: float = 3600.0,
    ) -> str:
        return self.add(
            text, metadata, kind="session", session_id=session_id, ttl_seconds=ttl_seconds
        )

    @staticmethod
    def _normalize_row(row: Any) -> dict[str, Any] | None:
        if isinstance(row, Mapping):
            values = dict(row)
        else:
            if len(row) < 5:
                return None
            values = {
                "id": row[0],
                "text": row[1],
                "embedding": row[2],
                "metadata": row[3],
                "created_at": row[4] if len(row) == 5 else row[8],
                "kind": row[5] if len(row) > 5 else None,
                "session_id": row[6] if len(row) > 6 else None,
                "user_id": row[7] if len(row) > 7 else None,
                "expires_at": row[8] if len(row) > 8 and len(row) != 5 else None,
            }
            # SQLite's explicit column order is id,text,embedding,metadata,created_at,
            # kind,session_id,user_id,expires_at.  Normalize that order separately.
            if len(row) >= 9:
                values.update(
                    {
                        "created_at": row[4],
                        "kind": row[5],
                        "session_id": row[6],
                        "user_id": row[7],
                        "expires_at": row[8],
                    }
                )
        try:
            metadata = values.get("metadata") or {}
            if isinstance(metadata, str):
                metadata = json.loads(metadata)
            if not isinstance(metadata, Mapping):
                metadata = {}
            vector = _vector(
                json.loads(values["embedding"])
                if isinstance(values["embedding"], str)
                else values["embedding"]
            )
        except (KeyError, TypeError, ValueError, EmbeddingError, json.JSONDecodeError):
            return None
        return {
            "id": values["id"],
            "text": values["text"],
            "vector": vector,
            "metadata": dict(metadata),
            "kind": metadata.get("kind") or values.get("kind") or "semantic",
            "session_id": values.get("session_id") or metadata.get("session_id"),
            "user_id": values.get("user_id") or metadata.get("user_id") or "local",
            "expires_at": values.get("expires_at") or metadata.get("expires_at"),
            "created_at": values.get("created_at", 0.0),
        }

    def _rows(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._connection.execute(
                """
                SELECT id, text, embedding, metadata, created_at, kind,
                       session_id, user_id, expires_at
                FROM memories
                """
            ).fetchall()
        result = []
        for row in rows:
            normalized = self._normalize_row(row)
            if normalized is not None:
                result.append(normalized)
        return result

    @staticmethod
    def _matches(
        row: Mapping[str, Any],
        *,
        user_id: str | None,
        session_id: str | None,
        kind: str | None,
        kinds: set[str] | None,
        include_expired: bool,
        now: float,
    ) -> bool:
        if user_id is not None and row.get("user_id") != user_id:
            return False
        if session_id is not None and row.get("session_id") != session_id:
            return False
        if kind is not None and row.get("kind") != kind:
            return False
        if kinds is not None and row.get("kind") not in kinds:
            return False
        expires_at = row.get("expires_at")
        return include_expired or expires_at is None or float(expires_at) > now

    @staticmethod
    def _public_row(row: Mapping[str, Any], score: float | None = None) -> dict[str, Any]:
        result = {
            key: row.get(key)
            for key in (
                "id",
                "text",
                "metadata",
                "kind",
                "session_id",
                "user_id",
                "created_at",
                "expires_at",
            )
        }
        if score is not None:
            result["score"] = score
        return result

    def _search_vector(
        self,
        query: list[float],
        limit: int,
        threshold: float,
        *,
        user_id: str | None = None,
        session_id: str | None = None,
        kind: str | None = None,
        kinds: set[str] | None = None,
        include_expired: bool = False,
    ) -> list[dict[str, Any]]:
        limit = _limit(limit)
        threshold = _threshold(threshold)
        now = time.time()
        matches = []
        for row in self._rows():
            if not self._matches(
                row,
                user_id=user_id,
                session_id=session_id,
                kind=kind,
                kinds=kinds,
                include_expired=include_expired,
                now=now,
            ):
                continue
            score = _cosine(query, row["vector"])
            if score >= threshold:
                matches.append(self._public_row(row, score))
        matches.sort(key=lambda item: (item["score"], float(item["created_at"] or 0)), reverse=True)
        return matches[:limit]

    def search(
        self,
        query: str,
        *,
        limit: int = 5,
        threshold: float = 0.0,
        user_id: str | None = None,
        session_id: str | None = None,
        kind: str | None = None,
        kinds: set[str] | None = None,
        include_expired: bool = False,
    ) -> list[dict[str, Any]]:
        self._validate_text(query)
        clean = redact_pii(query)
        return self._search_vector(
            self._embed_sync(clean),
            limit,
            threshold,
            user_id=user_id,
            session_id=session_id,
            kind=kind,
            kinds=kinds,
            include_expired=include_expired,
        )

    async def asearch(
        self,
        query: str,
        *,
        limit: int = 5,
        threshold: float = 0.0,
        user_id: str | None = None,
        session_id: str | None = None,
        kind: str | None = None,
        kinds: set[str] | None = None,
        include_expired: bool = False,
    ) -> list[dict[str, Any]]:
        self._validate_text(query)
        clean = redact_pii(query)
        return self._search_vector(
            await self._embed_async(clean),
            limit,
            threshold,
            user_id=user_id,
            session_id=session_id,
            kind=kind,
            kinds=kinds,
            include_expired=include_expired,
        )

    search_async = asearch

    def read(self, item_id: str) -> dict[str, Any] | None:
        _identifier(item_id, "item_id")
        return next((self._public_row(row) for row in self._rows() if row["id"] == item_id), None)

    get = read

    def read_all(
        self,
        *,
        user_id: str | None = None,
        session_id: str | None = None,
        kind: str | None = None,
        kinds: set[str] | None = None,
        include_expired: bool = False,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        limit = _limit(limit)
        now = time.time()
        rows = [
            row
            for row in self._rows()
            if self._matches(
                row,
                user_id=user_id,
                session_id=session_id,
                kind=kind,
                kinds=kinds,
                include_expired=include_expired,
                now=now,
            )
        ]
        rows.sort(key=lambda row: float(row["created_at"] or 0), reverse=True)
        return [self._public_row(row) for row in rows[:limit]]

    list = read_all

    def read_session(self, session_id: str, *, limit: int = 100) -> list[dict[str, Any]]:
        return self.read_all(session_id=session_id, kind="session", limit=limit)

    def delete(self, item_id: str) -> bool:
        _identifier(item_id, "item_id")
        with self._lock:
            cursor = self._connection.execute("DELETE FROM memories WHERE id = ?", (item_id,))
            return cursor.rowcount > 0

    def forget(self, item_id: str) -> bool:
        return self.delete(item_id)

    def forget_session(self, session_id: str) -> bool:
        _identifier(session_id, "session_id")
        with self._lock:
            cursor = self._connection.execute(
                "DELETE FROM memories WHERE session_id=? AND kind='session'", (session_id,)
            )
            return cursor.rowcount > 0

    def clear(
        self,
        *,
        user_id: str | None = None,
        session_id: str | None = None,
        kind: str | None = None,
    ) -> int:
        count = 0
        with self._lock:
            rows = self._rows()
            for row in rows:
                if not self._matches(
                    row,
                    user_id=user_id,
                    session_id=session_id,
                    kind=kind,
                    kinds=None,
                    include_expired=True,
                    now=time.time(),
                ):
                    continue
                cursor = self._connection.execute("DELETE FROM memories WHERE id=?", (row["id"],))
                count += cursor.rowcount
            return count

    def close(self) -> None:
        with self._lock:
            if not self._closed:
                self._connection.close()
                self._closed = True

    def __enter__(self) -> LocalMemory:
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()


class PostgresMemory(LocalMemory):
    """Postgres/pgvector long-term memory selected by an explicit DSN."""

    def __init__(
        self,
        dsn: str,
        *,
        embeddings: Any = None,
        settings: Settings | None = None,
        connection: Any = None,
    ) -> None:
        if not isinstance(dsn, str) or not dsn.strip():
            raise ValueError("a Postgres DSN is required")
        self.settings = settings or Settings()
        self.db_path = dsn
        self._lock = threading.RLock()
        self._closed = False
        if connection is None:
            try:
                import psycopg
            except ImportError as exc:
                raise EmbeddingError("psycopg is required for Postgres memory") from exc
            try:
                connection = psycopg.connect(dsn, autocommit=True)
            except Exception as exc:
                raise EmbeddingError("could not connect to Postgres memory") from exc
        self._connection = connection
        if hasattr(self._connection, "autocommit"):
            self._connection.autocommit = True
        self.embeddings = embeddings or self._default_embeddings()
        self._ensure_schema()

    def _ensure_schema(self) -> None:
        try:
            self._connection.execute("CREATE EXTENSION IF NOT EXISTS vector")
            self._connection.execute(
                """
                CREATE TABLE IF NOT EXISTS memories (
                    id TEXT PRIMARY KEY,
                    text TEXT NOT NULL,
                    embedding vector NOT NULL,
                    metadata JSONB NOT NULL,
                    created_at DOUBLE PRECISION NOT NULL,
                    kind TEXT NOT NULL DEFAULT 'semantic',
                    session_id TEXT,
                    user_id TEXT,
                    expires_at DOUBLE PRECISION
                )
                """
            )
            self._connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_memories_user_kind ON memories(user_id, kind)"
            )
        except Exception as exc:
            raise EmbeddingError("Postgres memory requires a working pgvector extension") from exc

    def _add_vector(
        self,
        text: str,
        vector: list[float],
        metadata: Mapping[str, Any],
        *,
        kind: str | None = None,
        session_id: str | None = None,
        user_id: str | None = None,
        expires_at: float | None = None,
    ) -> str:
        clean, values, selected_kind, selected_session, selected_user, expires_at = self._prepare(
            text,
            metadata,
            kind=kind,
            session_id=session_id,
            user_id=user_id,
            ttl_seconds=None,
        )
        if expires_at is not None:
            values["expires_at"] = expires_at
        item_id = uuid.uuid4().hex
        self._connection.execute(
            """
            INSERT INTO memories(
                id, text, embedding, metadata, created_at, kind, session_id, user_id, expires_at
            ) VALUES(%s,%s,%s::vector,%s::jsonb,%s,%s,%s,%s,%s)
            """,
            (
                item_id,
                clean,
                json.dumps(vector),
                json.dumps(values, sort_keys=True, default=str),
                time.time(),
                selected_kind,
                selected_session,
                selected_user,
                expires_at,
            ),
        )
        return item_id

    def _rows(self) -> list[dict[str, Any]]:
        rows = self._connection.execute(
            """
            SELECT id, text, embedding, metadata, created_at, kind, session_id, user_id, expires_at
            FROM memories
            """
        ).fetchall()
        result = []
        for row in rows:
            normalized = self._normalize_row(row)
            if normalized is not None:
                result.append(normalized)
        return result

    def _search_vector(
        self,
        query: list[float],
        limit: int,
        threshold: float,
        *,
        user_id: str | None = None,
        session_id: str | None = None,
        kind: str | None = None,
        kinds: set[str] | None = None,
        include_expired: bool = False,
    ) -> list[dict[str, Any]]:
        limit = _limit(limit)
        threshold = _threshold(threshold)
        # pgvector performs the cosine-distance calculation in Postgres.  Filtering
        # and result shaping stay in Python so SQLite and Postgres rows agree.
        rows = self._connection.execute(
            """
            SELECT id, text, embedding, metadata, created_at, kind, session_id, user_id,
                   expires_at, embedding <=> %s::vector AS distance
            FROM memories
            """,
            (json.dumps(query),),
        ).fetchall()
        now = time.time()
        matches = []
        for row in rows:
            distance = row.get("distance") if isinstance(row, Mapping) else row[9]
            normalized = self._normalize_row(row)
            if normalized is None or distance is None:
                continue
            if not self._matches(
                normalized,
                user_id=user_id,
                session_id=session_id,
                kind=kind,
                kinds=kinds,
                include_expired=include_expired,
                now=now,
            ):
                continue
            score = 1.0 - float(distance)
            if score >= threshold:
                matches.append(self._public_row(normalized, score))
        matches.sort(key=lambda item: (item["score"], float(item["created_at"] or 0)), reverse=True)
        return matches[:limit]

    def delete(self, item_id: str) -> bool:
        _identifier(item_id, "item_id")
        cursor = self._connection.execute("DELETE FROM memories WHERE id=%s", (item_id,))
        return cursor.rowcount > 0

    def clear(
        self,
        *,
        user_id: str | None = None,
        session_id: str | None = None,
        kind: str | None = None,
    ) -> int:
        count = 0
        for row in self._rows():
            if not self._matches(
                row,
                user_id=user_id,
                session_id=session_id,
                kind=kind,
                kinds=None,
                include_expired=True,
                now=time.time(),
            ):
                continue
            count += int(self.delete(row["id"]))
        return count

    def close(self) -> None:
        if not self._closed:
            self._connection.close()
            self._closed = True


class MemoryStore:
    """Unified session + long-term memory facade.

    ``postgres_dsn`` (or ``Settings.postgres_dsn``) selects pgvector; otherwise the
    SQLite ``LocalMemory`` implementation is used.  Session memory is bounded and
    expiring, while long-term memories survive restarts in the selected backend.
    """

    def __init__(
        self,
        db_path: str | Path | None = None,
        *,
        embeddings: Any = None,
        settings: Settings | None = None,
        postgres_dsn: str | None = None,
        session_memory: Any = None,
        long_term: Any = None,
        connection: Any = None,
        fallback_to_sqlite: bool = True,
    ) -> None:
        self.settings = settings or Settings()
        selected_dsn = postgres_dsn or self.settings.postgres_dsn
        if (
            selected_dsn is None
            and isinstance(db_path, str)
            and db_path.startswith(("postgres://", "postgresql://"))
        ):
            selected_dsn = db_path
        sqlite_path = db_path or self.settings.memory_db_path
        self.db_path = str(selected_dsn or sqlite_path)
        self.backend = "postgres"
        self.fallback_reason: str | None = None
        if long_term is not None:
            self.long_term = long_term
            self.backend = "custom"
        elif selected_dsn:
            try:
                self.long_term = PostgresMemory(
                    selected_dsn,
                    embeddings=embeddings,
                    settings=self.settings,
                    connection=connection,
                )
            except Exception as exc:
                if not fallback_to_sqlite:
                    raise
                # Postgres is optional for the MVP.  Keep the local persistent store
                # usable when psycopg, the server, or the pgvector extension is absent.
                self.backend = "sqlite"
                self.fallback_reason = type(exc).__name__
                self.long_term = LocalMemory(
                    sqlite_path, embeddings=embeddings, settings=self.settings
                )
        else:
            self.backend = "sqlite"
            self.long_term = LocalMemory(sqlite_path, embeddings=embeddings, settings=self.settings)
        self.session = session_memory or SessionMemory()
        self.embeddings = getattr(self.long_term, "embeddings", embeddings)

    def add(
        self,
        text: str,
        metadata: Mapping[str, Any] | None = None,
        *,
        session_id: str | None = None,
        user_id: str | None = None,
        kind: str | None = None,
        ttl_seconds: float | None = None,
        short_term: bool = False,
    ) -> str:
        if metadata is not None and not isinstance(metadata, Mapping):
            raise TypeError("metadata must be a mapping")
        values = dict(metadata or {})
        if kind is not None:
            values["kind"] = kind
        if session_id is not None:
            values["session_id"] = session_id
        if user_id is not None:
            values["user_id"] = user_id
        if short_term or values.get("kind") == "session":
            if session_id is None:
                raise ValueError("session_id is required for short-term memory")
            return self.session.add(session_id, text, values, ttl_seconds=ttl_seconds)
        return self.long_term.add(text, values, ttl_seconds=ttl_seconds)

    remember = add
    write = add

    def write_session(
        self, session_id: str, text: str, metadata: Mapping[str, Any] | None = None, **kwargs: Any
    ) -> str:
        options = dict(kwargs)
        options.pop("short_term", None)
        return self.add(text, metadata, session_id=session_id, short_term=True, **options)

    def write_long_term(
        self,
        text: str,
        metadata: Mapping[str, Any] | None = None,
        *,
        kind: str = "semantic",
        user_id: str | None = None,
        session_id: str | None = None,
        **kwargs: Any,
    ) -> str:
        options = dict(kwargs)
        options.pop("short_term", None)
        return self.add(
            text,
            metadata,
            kind=kind,
            user_id=user_id,
            session_id=session_id,
            short_term=False,
            **options,
        )

    def read_session(self, session_id: str, *, limit: int = 100) -> list[dict[str, Any]]:
        return self.read(session_id=session_id, limit=limit)

    def search_long_term(self, query: str, **kwargs: Any) -> Any:
        return self.long_term.search(query, **kwargs)

    def forget_session(self, session_id: str) -> bool:
        return self.forget(session_id=session_id)

    async def aadd(self, *args: Any, **kwargs: Any) -> str:
        options = dict(kwargs)
        short_term = options.pop("short_term", False)
        if short_term or options.get("kind") == "session":
            return self.add(*args, **kwargs)
        method = getattr(self.long_term, "aadd", None)
        if not callable(method):
            return self.add(*args, **options)
        return await _await(method(*args, **options))

    add_async = aadd
    aremember = aadd

    def read(
        self,
        item_id: str | None = None,
        *,
        session_id: str | None = None,
        user_id: str | None = None,
        kind: str | None = None,
        limit: int = 100,
    ) -> Any:
        if item_id is not None:
            row = self.long_term.read(item_id)
            if row is None and session_id is not None:
                row = self.session.get(session_id, item_id)
            return row
        if session_id is not None:
            rows = list(self.session.read(session_id, limit=limit))
            read_all = getattr(self.long_term, "read_all", None)
            if callable(read_all):
                rows.extend(read_all(session_id=session_id, kind="session", limit=limit))
            unique = {row["id"]: row for row in rows}
            return list(unique.values())[-limit:]
        return self.long_term.read_all(user_id=user_id, kind=kind, limit=limit)

    get = read

    def search(self, query: str, **kwargs: Any) -> Any:
        return self.long_term.search(query, **kwargs)

    async def asearch(self, *args: Any, **kwargs: Any) -> Any:
        method = getattr(self.long_term, "asearch", None)
        if not callable(method):
            return self.long_term.search(*args, **kwargs)
        return await _await(method(*args, **kwargs))

    search_async = asearch

    def forget(self, item_id: str | None = None, *, session_id: str | None = None) -> bool:
        if session_id is not None and item_id is None:
            removed = self.session.forget(session_id)
            forget_session = getattr(self.long_term, "forget_session", None)
            if callable(forget_session):
                removed = bool(forget_session(session_id)) or removed
            return removed
        if item_id is None:
            raise ValueError("item_id or session_id is required")
        removed = self.long_term.forget(item_id)
        if session_id is not None:
            removed = self.session.forget(session_id, item_id) or removed
        return removed

    delete = forget

    def clear(self, *, session_id: str | None = None, **kwargs: Any) -> int:
        if session_id is not None:
            count = self.session.clear(session_id)
            count += self.long_term.clear(session_id=session_id, kind="session")
            return count
        return self.long_term.clear(**kwargs)

    @staticmethod
    def _recall_query(query: str) -> str:
        if not isinstance(query, str):
            raise ValueError("memory query must be a string")
        clean = redact_pii(query).strip()
        if not clean:
            return ""
        # A generic “what do you remember about me?” is a request for recent
        # memories, not an embedding query containing only stop words.
        stop_words = {
            "a",
            "about",
            "an",
            "and",
            "are",
            "can",
            "could",
            "do",
            "does",
            "for",
            "how",
            "i",
            "is",
            "it",
            "me",
            "my",
            "please",
            "remember",
            "tell",
            "that",
            "the",
            "what",
            "whats",
            "when",
            "where",
            "which",
            "you",
            "your",
        }
        tokens = re.findall(r"[a-z0-9]+", clean.casefold())
        if tokens and all(token in stop_words for token in tokens):
            return ""
        return clean

    def recall(
        self,
        query: str = "",
        *,
        user_id: str | None = None,
        session_id: str | None = None,
        kind: str | None = None,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        limit = _limit(limit)
        query = self._recall_query(query)
        selected_user = user_id or "local"
        rows: list[dict[str, Any]] = []
        if session_id is not None:
            rows.extend(self.session.read(session_id, limit=limit))
        if query.strip():
            long_rows = self.long_term.search(query, limit=limit, user_id=selected_user, kind=kind)
        else:
            long_rows = self.long_term.read_all(user_id=selected_user, kind=kind, limit=limit)
        rows.extend(long_rows)
        # ``search`` already performs semantic matching.  Do not apply a literal
        # substring filter afterwards: natural-language questions such as
        # “what do you remember about me?” would otherwise erase every result.
        unique: dict[str, dict[str, Any]] = {}
        seen_text: set[str] = set()
        for row in rows:
            if row["id"] in unique:
                continue
            text_key = str(row.get("text", "")).strip().casefold()
            if text_key and text_key in seen_text:
                continue
            unique[row["id"]] = row
            if text_key:
                seen_text.add(text_key)
        return list(unique.values())[:limit]

    def recall_about_me(
        self,
        query: str = "",
        *,
        user_id: str = "local",
        session_id: str | None = None,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        return self.recall(query, user_id=user_id, session_id=session_id, limit=limit)

    @staticmethod
    def format_recall(rows: list[Mapping[str, Any]]) -> str:
        if not rows:
            return "I don't have any saved memories about you yet."
        facts = [redact_pii(str(row.get("text", "")))[:500] for row in rows]
        return "I remember: " + " | ".join(fact for fact in facts if fact)

    async def arecall(self, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        result = self.recall(*args, **kwargs)
        return await _await(result)

    async def aforget(self, *args: Any, **kwargs: Any) -> bool:
        return await _await(self.forget(*args, **kwargs))

    def close(self) -> None:
        self.long_term.close()
        self.session.close()

    def __enter__(self) -> MemoryStore:
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()


MemoryManager = MemoryStore
LocalMemoryStore = LocalMemory
LongTermMemory = LocalMemory
PostgresMemoryStore = PostgresMemory
SessionMemoryStore = SessionMemory


__all__ = [
    "BGEEmbeddings",
    "EmbeddingError",
    "LocalMemory",
    "LocalMemoryStore",
    "LongTermMemory",
    "MemoryManager",
    "MemoryStore",
    "OllamaEmbeddings",
    "PostgresMemory",
    "PostgresMemoryStore",
    "SentenceTransformerEmbeddings",
    "SessionMemory",
    "SessionMemoryStore",
    "redact_memory_text",
    "redact_pii",
]
