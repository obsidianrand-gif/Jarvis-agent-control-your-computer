from __future__ import annotations

from pathlib import Path

import pytest

from jarvis.notify.channels.base import BaseChannel
from jarvis.notify.hub import NotificationHub
from jarvis.notify.models import Notification


class FakeChannel(BaseChannel):
    name = "telegram"

    def __init__(self, fail: bool = False) -> None:
        self.fail = fail

    async def send(self, notification: Notification) -> str:
        if self.fail:
            raise RuntimeError("provider offline")
        return "provider-message-1"


@pytest.mark.asyncio
async def test_outbox_is_idempotent_and_survives_offline(tmp_path: Path) -> None:
    path = tmp_path / "outbox.sqlite"
    hub = NotificationHub(path)
    notification = Notification(
        channel="telegram", recipient="self", body="hello", idempotency_key="fixed-key"
    )
    first_id = hub.enqueue(notification)
    assert hub.enqueue(notification) == first_id
    assert len(hub.pending()) == 1
    hub.close()

    reopened = NotificationHub(path)
    assert len(reopened.pending()) == 1  # host offline: durable queue remains
    delivered, failed = await reopened.drain(FakeChannel(), now=1_000_000)
    assert (delivered, failed) == (1, 0)
    assert reopened.pending(now=1_000_001) == []
    assert reopened.list_status()[0]["status"] == "DELIVERED"
    reopened.close()


@pytest.mark.asyncio
async def test_failed_delivery_backs_off_without_losing_row(tmp_path: Path) -> None:
    hub = NotificationHub(tmp_path / "outbox.sqlite")
    hub.enqueue(Notification(channel="telegram", recipient="self", body="hello"))
    delivered, failed = await hub.drain(FakeChannel(fail=True), now=100)
    assert (delivered, failed) == (0, 1)
    assert hub.pending(now=100) == []
    assert hub.list_status()[0]["attempts"] == 1
    hub.close()
