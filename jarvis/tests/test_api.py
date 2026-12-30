from __future__ import annotations

import base64
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from jarvis.core.api import create_app
from jarvis.core.auth import CallbackAuthenticator
from jarvis.core.models import ActionPlan, ActionStep, AuthMethod, ToolResult
from jarvis.core.planner import StaticPlanner


class MockBus:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call_tool(self, tool_ref: str, arguments: dict[str, Any]) -> ToolResult:
        self.calls.append((tool_ref, arguments))
        return ToolResult(tool_ref, True, "OK")


class MockVoice:
    async def transcribe(self, audio: bytes) -> dict[str, Any]:
        assert audio
        return {"text": "ping", "language": "en", "duration_seconds": 1.0}


def _plan(tool_ref: str = "system.ping") -> ActionPlan:
    return ActionPlan(
        utterance="ping",
        session_id="api-test",
        steps=(
            ActionStep(tool_ref, {"path": "notes.txt"} if tool_ref == "files.read_text" else {}),
        ),
    )


def test_control_plane_health_kill_switch_audit_and_dashboard(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("JARVIS_DATA_DIR", str(tmp_path / "data"))
    app = create_app(planner=None, bus=MockBus())
    with TestClient(app) as client:
        assert client.get("/health").json()["status"] == "ok"
        assert client.post("/v1/kill-switch", json={"engaged": True}).json() == {"engaged": True}
        assert client.get("/v1/kill-switch").json() == {"engaged": True}
        assert client.get("/v1/audit/verify").json()["ok"] is True
        assert "JARVIS" in client.get("/ui/").text
        assert client.post("/v1/utterance", json={"text": "ping"}).status_code == 501


def test_command_voice_events_and_status_endpoints(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("JARVIS_DATA_DIR", str(tmp_path / "data"))
    app = create_app(planner=StaticPlanner(_plan()), bus=MockBus(), voice_pipeline=MockVoice())
    with TestClient(app) as client:
        command = client.post("/command", json={"command": "ping"})
        assert command.status_code == 200
        assert command.json()["status"] == "COMPLETED"

        text_voice = client.post("/voice", json={"text": "ping"})
        assert text_voice.status_code == 200
        assert text_voice.json()["transcript"] == "ping"

        encoded = base64.b64encode(b"local-audio").decode()
        audio_voice = client.post("/voice", json={"audio": encoded})
        assert audio_voice.status_code == 200
        assert audio_voice.json()["transcript"] == "ping"

        events = client.get("/events")
        assert events.status_code == 200
        assert events.json()["count"] >= 1
        status = client.get("/status")
        assert status.status_code == 200
        assert status.json()["max_steps"] >= 1
        assert client.get("/health").status_code == 200


def test_websocket_streams_device_events(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("JARVIS_DATA_DIR", str(tmp_path / "data"))
    app = create_app(planner=StaticPlanner(_plan()), bus=MockBus())
    with TestClient(app) as client:
        with client.websocket_connect("/ws") as websocket:
            connected = websocket.receive_json()
            assert connected["type"] == "connected"
            assert client.post("/command", json={"command": "ping"}).status_code == 200
            event = websocket.receive_json()
            assert event["phase"] == "PERCEIVE"
            assert event["type"] == "OBSERVATION_RECEIVED"


def test_medium_confirmation_endpoint(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("JARVIS_DATA_DIR", str(tmp_path / "data"))
    app = create_app(planner=StaticPlanner(_plan("home_assistant.scene_apply")), bus=MockBus())
    with TestClient(app) as client:
        paused = client.post("/command", json={"command": "scene"}).json()
        confirmation_id = paused["pending_confirmation"]
        assert confirmation_id
        resumed = client.post(f"/confirmations/{confirmation_id}", json={"confirmed": True})
        assert resumed.status_code == 200
        assert resumed.json()["status"] == "COMPLETED"


def test_high_confirmation_endpoint_requires_pin(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("JARVIS_DATA_DIR", str(tmp_path / "data"))
    authenticator = CallbackAuthenticator(
        lambda method, credential: method == AuthMethod.PIN and credential == "1234"
    )
    app = create_app(
        planner=StaticPlanner(_plan("files.read_text")),
        bus=MockBus(),
        authenticator=authenticator,
    )
    with TestClient(app) as client:
        paused = client.post("/command", json={"command": "read"}).json()
        confirmation_id = paused["pending_confirmation"]
        assert client.post(f"/confirmations/{confirmation_id}").status_code == 403
        approved = client.post(
            f"/confirmations/{confirmation_id}",
            json={"auth_method": "pin", "pin": "1234"},
        )
        assert approved.status_code == 200
        assert approved.json()["status"] == "COMPLETED"
