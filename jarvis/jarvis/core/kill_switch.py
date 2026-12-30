"""Global kill switch — persisted, fail-closed on read errors."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from pathlib import Path


class KillSwitch:
    def __init__(self, db_path: Path, *, default_engaged: bool = False) -> None:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS state ("
            "id INTEGER PRIMARY KEY CHECK(id=1), engaged INTEGER NOT NULL)"
        )
        self._conn.commit()
        if self._conn.execute("SELECT COUNT(*) FROM state").fetchone()[0] == 0:
            self._conn.execute(
                "INSERT INTO state (id, engaged) VALUES (1, ?)", (int(default_engaged),)
            )
            self._conn.commit()
        self._listeners: list[Callable[[bool], None]] = []

    def is_engaged(self) -> bool:
        try:
            row = self._conn.execute("SELECT engaged FROM state WHERE id=1").fetchone()
        except sqlite3.Error:
            return True  # fail closed
        return bool(row[0]) if row else True

    def set(self, engaged: bool) -> None:
        self._conn.execute("UPDATE state SET engaged=? WHERE id=1", (int(engaged),))
        self._conn.commit()
        for listener in self._listeners:
            listener(engaged)

    def subscribe(self, listener: Callable[[bool], None]) -> None:
        self._listeners.append(listener)

    def close(self) -> None:
        self._conn.close()
