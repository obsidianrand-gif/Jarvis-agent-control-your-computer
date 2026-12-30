from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from jarvis.core.audit import AuditLog, redact


def test_audit_hash_chain_and_redaction(tmp_path: Path) -> None:
    log = AuditLog(tmp_path / "audit.sqlite")
    log.append(event_type="TEST", detail="one")
    log.append(event_type="TEST", detail="two", tool_ref="system.ping")
    assert log.verify() == (True, 2, None)
    assert redact({"api_key": "secret", "nested": {"password": "secret"}, "safe": "ok"}) == {
        "api_key": "[REDACTED]",
        "nested": {"password": "[REDACTED]"},
        "safe": "ok",
    }
    with pytest.raises(sqlite3.IntegrityError):
        log._conn.execute("UPDATE audit_events SET detail='tampered' WHERE seq=1")
    log.close()


def test_kill_switch_is_persisted_and_fail_closed(tmp_path: Path) -> None:
    from jarvis.core.kill_switch import KillSwitch

    path = tmp_path / "kill.sqlite"
    switch = KillSwitch(path)
    switch.set(True)
    switch.close()
    reopened = KillSwitch(path)
    assert reopened.is_engaged() is True
    reopened.set(False)
    assert reopened.is_engaged() is False
    reopened.close()
