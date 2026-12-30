from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from jarvis.core.scheduler import Scheduler


def test_scheduler_requires_ciphertext_and_stores_due_metadata(tmp_path: Path) -> None:
    scheduler = Scheduler(tmp_path / "scheduler.sqlite")
    fire_at = datetime.now(UTC) - timedelta(seconds=1)
    with pytest.raises(NotImplementedError, match="vault-encrypted"):
        scheduler.schedule(
            job_id="plaintext-must-fail",
            fire_at=fire_at,
            tool_ref="jarvis.notification_hub.notify_send",
            arguments={"body": "plaintext"},
        )

    scheduler.schedule(
        job_id="job-1",
        fire_at=fire_at,
        tool_ref="jarvis.notification_hub.notify_send",
        arguments={"body": "not persisted as plaintext"},
        encrypted_payload='{"ciphertext":"test-only"}',
    )
    assert [job["id"] for job in scheduler.due_jobs()] == ["job-1"]
    assert "arguments" not in scheduler.list_jobs()[0]
    assert scheduler.cancel("job-1") is True
    assert scheduler.due_jobs() == []
    scheduler.close()
