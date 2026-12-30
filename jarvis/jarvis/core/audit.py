"""Append-only, hash-chained audit log backed by SQLite WAL.

UPDATE and DELETE are blocked by SQLite triggers; every row chains to the previous hash.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_SECRET_KEY = re.compile(r"(token|password|secret|api[_-]?key|authorization|credential)", re.I)
_REDACTED_VALUE = "[REDACTED]"


def redact(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            k: (_REDACTED_VALUE if _SECRET_KEY.search(str(k)) else redact(v))
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [redact(v) for v in value]
    return value


def arguments_digest(arguments: dict[str, Any]) -> str:
    canonical = json.dumps(redact(arguments), sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode()).hexdigest()


def _row_hash(row: dict[str, Any]) -> str:
    payload = {k: v for k, v in row.items() if k != "hash"}
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode()).hexdigest()


class AuditLog:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        self._conn.executescript(
            """
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS audit_events (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                prev_hash TEXT NOT NULL,
                hash TEXT NOT NULL,
                ts TEXT NOT NULL,
                session_id TEXT NOT NULL,
                actor TEXT NOT NULL,
                event_type TEXT NOT NULL,
                tool_ref TEXT,
                arguments_digest TEXT,
                risk TEXT,
                decision TEXT,
                result_status TEXT,
                confirmation_id TEXT,
                detail TEXT
            );
            CREATE TRIGGER IF NOT EXISTS audit_no_update
            BEFORE UPDATE ON audit_events
            BEGIN SELECT RAISE(ABORT, 'append-only audit log'); END;
            CREATE TRIGGER IF NOT EXISTS audit_no_delete
            BEFORE DELETE ON audit_events
            BEGIN SELECT RAISE(ABORT, 'append-only audit log'); END;
            """
        )
        self._conn.commit()

    def append(
        self,
        *,
        event_type: str,
        session_id: str = "",
        actor: str = "jarvis",
        tool_ref: str | None = None,
        arguments_digest: str | None = None,
        risk: str | None = None,
        decision: str | None = None,
        result_status: str | None = None,
        confirmation_id: str | None = None,
        detail: str | None = None,
    ) -> int:
        try:
            # Serialize sequence allocation and hash chaining across writer threads.
            self._conn.execute("BEGIN IMMEDIATE")
            last = self._conn.execute(
                "SELECT seq, hash FROM audit_events ORDER BY seq DESC LIMIT 1"
            ).fetchone()
            seq = int(last["seq"]) + 1 if last else 1
            prev_hash = last["hash"] if last else "0" * 64
            row = {
                "seq": seq,
                "prev_hash": prev_hash,
                "ts": datetime.now(UTC).isoformat(),
                "session_id": session_id,
                "actor": actor,
                "event_type": event_type,
                "tool_ref": tool_ref,
                "arguments_digest": arguments_digest,
                "risk": risk,
                "decision": decision,
                "result_status": result_status,
                "confirmation_id": confirmation_id,
                "detail": detail,
            }
            row["hash"] = _row_hash(row)
            self._conn.execute(
                """
                INSERT INTO audit_events (
                    seq, prev_hash, hash, ts, session_id, actor, event_type, tool_ref,
                    arguments_digest, risk, decision, result_status, confirmation_id, detail
                ) VALUES (
                    :seq, :prev_hash, :hash, :ts, :session_id, :actor, :event_type, :tool_ref,
                    :arguments_digest, :risk, :decision, :result_status, :confirmation_id, :detail
                )
                """,
                row,
            )
            self._conn.commit()
            return seq
        except Exception:
            self._conn.rollback()
            raise

    def list_events(self, *, limit: int = 100) -> list[dict[str, Any]]:
        """Return a bounded page in chronological order without altering the chain."""
        rows = self._conn.execute(
            "SELECT * FROM audit_events ORDER BY seq DESC LIMIT ?",
            (max(1, min(int(limit), 1000)),),
        ).fetchall()
        return [dict(row) for row in reversed(rows)]

    def verify(self) -> tuple[bool, int, str | None]:
        rows = self._conn.execute("SELECT * FROM audit_events ORDER BY seq").fetchall()
        prev_hash = "0" * 64
        for expected_seq, row in enumerate(rows, start=1):
            data = dict(row)
            if data["seq"] != expected_seq:
                return False, len(rows), f"non-contiguous seq at row={expected_seq}"
            if data["prev_hash"] != prev_hash:
                return False, len(rows), f"broken prev_hash at seq={data['seq']}"
            expected = _row_hash(data)
            if data["hash"] != expected:
                return False, len(rows), f"hash mismatch at seq={data['seq']}"
            prev_hash = data["hash"]
        return True, len(rows), None

    def close(self) -> None:
        self._conn.close()
