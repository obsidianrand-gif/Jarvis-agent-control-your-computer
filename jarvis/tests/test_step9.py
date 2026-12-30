from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from jarvis.config import Settings
from jarvis.core.api import create_app
from jarvis.core.audit import AuditLog
from jarvis.core.kill_switch import KillSwitch
from jarvis.core.memory import (
    EmbeddingError,
    LocalMemory,
    MemoryStore,
    SessionMemory,
    redact_pii,
)
from jarvis.core.models import ActionPlan, ActionStep, ToolResult
from jarvis.core.orchestrator import Orchestrator
from jarvis.core.planner import StaticPlanner
from jarvis.core.scheduler import Scheduler
from jarvis.notify.channels.base import BaseChannel
from jarvis.notify.hub import NotificationHub
from jarvis.notify.models import Notification
from jarvis.notify.service import NotificationService


class FakeEmbeddings:
    def __init__(self) -> None:
        self.inputs: list[str] = []

    def embed(self, text: str) -> list[float]:
        self.inputs.append(text)
        return [1.0, 0.0] if "tea" in text.casefold() else [0.0, 1.0]


class FakeVault:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}

    def set(self, key: str, value: str) -> None:
        self.values[key] = value

    def get(self, key: str) -> str | None:
        return self.values.get(key)


class FakeNotifier:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str | None, Any]] = []

    async def notify(
        self,
        text: str,
        priority: Any = "normal",
        channels: Any = None,
        escalate_after_sec: float = 300,
        dedupe_key: str | None = None,
    ) -> dict[str, Any]:
        self.calls.append((text, dedupe_key, channels))
        return {"ok": True, "status": "COMPLETED"}

    async def process_escalations(self, *, now: float | None = None) -> list[Any]:
        return []


class FakeBus:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call_tool(self, tool_ref: str, arguments: dict[str, Any]) -> ToolResult:
        self.calls.append((tool_ref, arguments))
        return ToolResult(tool_ref, True, "OK")


class FakeChannel(BaseChannel):
    def __init__(self, name: str) -> None:
        self.name = name
        self.calls: list[Notification] = []

    async def send(self, notification: Notification) -> str:
        self.calls.append(notification)
        return f"{self.name}-sent"


class DummyScheduler:
    def attach_orchestrator(self, orchestrator: Any) -> None:
        self.orchestrator = orchestrator

    def attach_notifier(self, notifier: Any) -> None:
        self.notifier = notifier


def test_memory_redacts_before_embedding_and_persists(tmp_path: Path) -> None:
    path = tmp_path / "memory.sqlite"
    embeddings = FakeEmbeddings()
    memory = LocalMemory(path, embeddings=embeddings)
    item_id = memory.add(
        "I like tea; email person@example.com; password=secret",
        {"kind": "episodic", "token": "do-not-store"},
    )
    stored = memory.read(item_id)
    assert stored is not None
    assert "person@example.com" not in stored["text"]
    assert "secret" not in stored["text"]
    assert stored["metadata"]["token"] == "[REDACTED]"  # noqa: S105
    assert all("person@example.com" not in value for value in embeddings.inputs)
    memory.close()

    reopened = LocalMemory(path, embeddings=FakeEmbeddings())
    assert reopened.read(item_id)["text"] == stored["text"]
    assert reopened.forget(item_id) is True
    assert reopened.read(item_id) is None
    reopened.close()


def test_session_memory_expiry_and_recall_question() -> None:
    clock = [100.0]
    session = SessionMemory(clock=lambda: clock[0], ttl_seconds=10)
    session.add("session", "I like tea")
    assert len(session.read("session")) == 1
    clock[0] = 111.0
    assert session.read("session") == []

    store = MemoryStore(":memory:", embeddings=FakeEmbeddings())
    store.write_long_term("I like tea", kind="episodic")
    rows = store.recall_about_me("what do you remember about me?")
    assert [row["text"] for row in rows] == ["I like tea"]
    assert "remember" in store.format_recall(rows).casefold()
    store.close()


def test_memory_postgres_failure_falls_back_to_sqlite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import jarvis.core.memory as memory_module

    class BrokenPostgres:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            raise EmbeddingError("postgres unavailable")

    monkeypatch.setattr(memory_module, "PostgresMemory", BrokenPostgres)
    settings = Settings(
        postgres_dsn="postgresql://localhost/jarvis",
        memory_path=tmp_path / "fallback.sqlite",
    )
    store = MemoryStore(settings=settings, embeddings=FakeEmbeddings())
    assert store.backend == "sqlite"
    assert store.fallback_reason == "EmbeddingError"
    store.write_long_term("I like tea")
    store.close()

    reopened = MemoryStore(settings=settings, embeddings=FakeEmbeddings())
    assert reopened.read()[0]["text"] == "I like tea"
    reopened.close()


def test_memory_api_crud_and_natural_language_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JARVIS_DATA_DIR", str(tmp_path / "data"))
    store = MemoryStore(tmp_path / "api-memory.sqlite", embeddings=FakeEmbeddings())
    app = create_app(planner=None, bus=FakeBus(), memory=store, scheduler=DummyScheduler())

    from fastapi.testclient import TestClient

    with TestClient(app) as client:
        written = client.post(
            "/v1/memory/write",
            json={"text": "I like tea; email person@example.com", "kind": "episodic"},
        )
        assert written.status_code == 200
        item_id = written.json()["id"]
        read = client.get("/v1/memory/read", params={"item_id": item_id})
        assert read.status_code == 200
        assert "person@example.com" not in read.text
        recalled = client.post("/v1/command", json={"text": "what do you remember about me?"})
        assert recalled.status_code == 200
        assert "I like tea" in recalled.json()["response"]
        forgotten = client.post("/v1/memory/forget", json={"item_id": item_id})
        assert forgotten.json()["forgotten"] is True
        assert client.get("/v1/memory/read", params={"item_id": item_id}).status_code == 404
    store.close()


def test_personal_statement_becomes_episodic_memory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JARVIS_DATA_DIR", str(tmp_path / "data"))
    store = MemoryStore(tmp_path / "conversation-memory.sqlite", embeddings=FakeEmbeddings())
    plan = ActionPlan(
        utterance="ping",
        session_id="test",
        steps=(ActionStep("system.ping", {}),),
    )
    app = create_app(
        planner=StaticPlanner(plan),
        bus=FakeBus(),
        memory=store,
        scheduler=DummyScheduler(),
    )
    from fastapi.testclient import TestClient

    with TestClient(app) as client:
        assert client.post("/v1/command", json={"text": "I like tea"}).status_code == 200
        recalled = client.post("/v1/command", json={"text": "what do you remember about me?"})
        assert recalled.status_code == 200
        assert recalled.json()["memory_count"] == 1
        assert "I like tea" in recalled.json()["response"]
    store.close()


@pytest.mark.asyncio
async def test_encrypted_jobs_survive_restart_and_catch_up(tmp_path: Path) -> None:
    path = tmp_path / "scheduler.sqlite"
    vault = FakeVault()
    notifier = FakeNotifier()
    scheduler = Scheduler(path, vault=vault, notifier=notifier, notification_service=notifier)
    scheduler.schedule_reminder(
        "reminder-1",
        datetime(2026, 1, 1, 0, 0, tzinfo=UTC),
        "secret reminder body",
    )
    raw = scheduler._conn.execute("SELECT arguments FROM jobs WHERE id='reminder-1'").fetchone()[0]
    assert "secret reminder body" not in raw
    scheduler.close()

    restarted = Scheduler(path, vault=vault, notifier=notifier, notification_service=notifier)
    result = await restarted.run_once(datetime(2026, 1, 1, 0, 1, tzinfo=UTC))
    assert result["dispatched"] == 1
    assert notifier.calls[0][0] == "secret reminder body"
    assert restarted.list_jobs()[0]["status"] == "COMPLETED"
    restarted.close()


@pytest.mark.asyncio
async def test_cron_catch_up_uses_distinct_occurrence_dedupe_keys(tmp_path: Path) -> None:
    notifier = FakeNotifier()
    scheduler = Scheduler(
        tmp_path / "cron.sqlite",
        vault=FakeVault(),
        notifier=notifier,
        notification_service=notifier,
    )
    scheduler.schedule_cron(
        "cron-1",
        "* * * * *",
        "jarvis.notification_hub.notify",
        {"text": "tick"},
        fire_at=datetime(2026, 1, 1, 0, 0, tzinfo=UTC),
    )
    await scheduler.run_once(datetime(2026, 1, 1, 0, 3, tzinfo=UTC))
    assert len(notifier.calls) == 4
    assert len({call[1] for call in notifier.calls}) == 4
    assert scheduler.list_jobs()[0]["status"] == "PENDING"
    scheduler.close()


@pytest.mark.asyncio
async def test_event_rules_and_calendar_reminder(tmp_path: Path) -> None:
    notifier = FakeNotifier()
    scheduler = Scheduler(
        tmp_path / "rules.sqlite",
        vault=FakeVault(),
        notifier=notifier,
        notification_service=notifier,
    )
    now = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    scheduler.add_rule("battery", "battery_low", {"threshold": 15}, {"text": "battery low"})
    scheduler.add_rule(
        "offline", "phone_offline", {"offline_after_seconds": 600}, {"text": "phone offline"}
    )
    scheduler.add_rule("file", "file_appeared", {"glob": "*.txt"}, {"text": "file appeared"})
    scheduler.add_rule("zone", "geofence", {"zone": "home"}, {"text": "entered home"})
    scheduler.add_rule(
        "sensor", "sensor_state_change", {"sensor": "door"}, {"text": "door changed"}
    )

    await scheduler.handle_event(
        "telemetry", {"battery_percent": 10, "observed_at": now.isoformat()}, now=now
    )
    await scheduler.handle_event("file_appeared", {"path": "note.txt", "id": "file-1"}, now=now)
    await scheduler.handle_event(
        "geofence", {"zone": "home", "inside": True, "id": "zone-1"}, now=now
    )
    assert (
        await scheduler.handle_event(
            "sensor_state_change", {"sensor": "door", "state": "closed"}, now=now
        )
        == []
    )
    await scheduler.handle_event(
        "sensor_state_change", {"sensor": "door", "state": "open"}, now=now
    )
    await scheduler.handle_event(
        "telemetry", {"online": False, "observed_at": now.isoformat()}, now=now
    )
    assert "phone offline" not in [call[0] for call in notifier.calls]
    await scheduler.run_once(now + timedelta(seconds=601))

    scheduler.schedule_calendar(
        {
            "id": "calendar-1",
            "start": (now + timedelta(hours=1)).isoformat(),
            "summary": "calendar reminder",
        }
    )
    await scheduler.run_once(now + timedelta(hours=1))
    texts = [call[0] for call in notifier.calls]
    assert {
        "battery low",
        "file appeared",
        "entered home",
        "door changed",
        "phone offline",
        "calendar reminder",
    } <= set(texts)
    raw_rules = scheduler._conn.execute("SELECT config, notification, state FROM rules").fetchall()
    assert all(
        "battery low" not in str(value) and "note.txt" not in str(value)
        for row in raw_rules
        for value in row
    )
    scheduler.close()


@pytest.mark.asyncio
async def test_scheduled_notify_uses_policy_gate_and_single_use_confirmation(
    tmp_path: Path,
) -> None:
    bus = FakeBus()
    audit = AuditLog(tmp_path / "audit.sqlite")
    kill_switch = KillSwitch(tmp_path / "kill.sqlite")
    orchestrator = Orchestrator(audit=audit, kill_switch=kill_switch, bus=bus, planner=None)
    scheduler = Scheduler(tmp_path / "policy.sqlite", vault=FakeVault(), orchestrator=orchestrator)
    scheduler.remind(
        "policy reminder",
        datetime.now(UTC),
        job_id="policy-job",
        channels=["telegram"],
    )
    result = await scheduler.run_once()
    assert result["results"][0]["status"] == "AWAITING_CONFIRMATION"
    assert bus.calls == []
    confirmation_id = orchestrator.pending_confirmations[0]["id"]
    await scheduler.resume_confirmation(confirmation_id, confirmed=True)
    assert len(bus.calls) == 1
    assert bus.calls[0][0] == "jarvis.notification_hub.notify"
    assert bus.calls[0][1]["dedupe_key"] == "reminder:policy-job"
    assert scheduler.list_jobs()[0]["status"] == "COMPLETED"
    scheduler.close()
    orchestrator.close()
    audit.close()
    kill_switch.close()


@pytest.mark.asyncio
async def test_reminder_escalates_and_acknowledgment_stops_fallback(tmp_path: Path) -> None:
    clock = [1_000.0]
    hub = NotificationHub(tmp_path / "outbox.sqlite")
    telegram = FakeChannel("telegram")
    sms = FakeChannel("sms")
    email = FakeChannel("email")
    service = NotificationService(
        hub=hub,
        channels={"telegram": telegram, "sms": sms, "email": email},
        clock=lambda: clock[0],
    )
    scheduler = Scheduler(
        tmp_path / "escalation.sqlite",
        vault=FakeVault(),
        notifier=service,
        notification_service=service,
        clock=lambda: datetime.fromtimestamp(clock[0], UTC),
    )
    scheduler.remind(
        "escalation reminder",
        datetime.fromtimestamp(clock[0], UTC),
        job_id="escalation-job",
        channels=["telegram", "sms", "email"],
        escalate_after_sec=30,
        dedupe_key="reminder-escalation",
    )
    await scheduler.run_once(datetime.fromtimestamp(clock[0], UTC))
    assert len(telegram.calls) == 1
    assert sms.calls == []
    clock[0] = 1_030.0
    await scheduler.run_once(datetime.fromtimestamp(clock[0], UTC))
    assert len(sms.calls) == 1
    assert email.calls == []
    service.acknowledge(dedupe_key="reminder-escalation")
    clock[0] = 1_060.0
    await scheduler.run_once(datetime.fromtimestamp(clock[0], UTC))
    assert email.calls == []
    scheduler.close()
    service.close()
    hub.close()


def test_pii_redaction_recursive() -> None:
    value = redact_pii({"email": "a@example.com", "nested": ["token=abc", "ok"]})
    assert value["email"] == "[REDACTED]"
    assert value["nested"][0] == "[REDACTED]"
    assert value["nested"][1] == "ok"
