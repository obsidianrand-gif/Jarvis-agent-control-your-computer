from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from jarvis.core.audit import AuditLog
from jarvis.core.auth import CallbackAuthenticator
from jarvis.core.devices import DeviceConnectionManager, RemoteDeviceBus
from jarvis.core.kill_switch import KillSwitch
from jarvis.core.models import ActionPlan, ActionStep, AuthMethod, ToolResult
from jarvis.core.orchestrator import Orchestrator
from jarvis.core.scheduler import Scheduler


class UnusedFallbackBus:
    async def call_tool(self, tool_ref: str, arguments: dict[str, Any]) -> ToolResult:
        raise AssertionError("Windows actions must not use the fallback MCP bus")


class FakeSocket:
    def __init__(self) -> None:
        self.messages: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.manager: DeviceConnectionManager | None = None
        self.session: Any = None
        self.auto_respond = True

    async def send_json(self, message: dict[str, Any]) -> None:
        await self.messages.put(message)
        if message.get("type") == "execute" and self.auto_respond:
            asyncio.create_task(self._respond(message))

    async def _respond(self, message: dict[str, Any]) -> None:
        await asyncio.sleep(0)
        assert self.manager is not None and self.session is not None
        self.manager._receive_result(
            self.session,
            {
                "type": "action_result",
                "execution_id": message["execution_id"],
                "request_id": message["request_id"],
                "ok": True,
                "status": "OK",
                "payload": {"device": "fake"},
            },
        )


async def _next(socket: FakeSocket) -> dict[str, Any]:
    return await asyncio.wait_for(socket.messages.get(), timeout=2)


async def _manager(tmp_path: Path) -> tuple[Any, ...]:
    audit = AuditLog(tmp_path / "audit.sqlite")
    kill_switch = KillSwitch(tmp_path / "kill.sqlite")
    bus = RemoteDeviceBus(fallback=UnusedFallbackBus())
    orchestrator = Orchestrator(
        audit=audit,
        kill_switch=kill_switch,
        bus=bus,
        planner=None,
        authenticator=CallbackAuthenticator(
            lambda method, credential: method == AuthMethod.PIN and credential == "1234"
        ),
    )
    scheduler = Scheduler(tmp_path / "scheduler.sqlite")
    manager = DeviceConnectionManager(
        orchestrator=orchestrator,
        bus=bus,
        scheduler=scheduler,
        api_token="test-token",  # noqa: S106 - deterministic test credential
        allowed_device_ids=["windows-test"],
    )
    socket = FakeSocket()
    socket.manager = manager
    session = SimpleNamespace(device_id="windows-test", websocket=socket)
    socket.session = session
    manager._sessions[session.device_id] = session
    return manager, orchestrator, audit, kill_switch, scheduler, socket, session


async def _close(manager: Any, orchestrator: Any, audit: Any, kill: Any, scheduler: Any) -> None:
    await manager.close()
    orchestrator.close()
    audit.close()
    kill.close()
    scheduler.close()


@pytest.mark.asyncio
async def test_medium_device_action_waits_for_core_confirmation(tmp_path: Path) -> None:
    manager, orchestrator, audit, kill, scheduler, socket, session = await _manager(tmp_path)
    try:
        await manager.handle_message(
            session,
            {
                "type": "action_request",
                "request_id": "request-medium",
                "tool_ref": "windows_agent.screenshot",
                "arguments": {},
            },
        )
        request = await _next(socket)
        assert request["type"] == "confirmation_request"
        assert request["risk"] == "MEDIUM"
        await manager.handle_message(
            session,
            {
                "type": "confirmation_response",
                "confirmation_id": request["confirmation_id"],
                "confirmed": True,
            },
        )
        execute = await _next(socket)
        assert execute["type"] == "execute"
        result = await _next(socket)
        assert result["type"] == "result"
        assert result["outcome"]["status"] == "COMPLETED"
        assert socket.messages.empty()
    finally:
        await _close(manager, orchestrator, audit, kill, scheduler)


@pytest.mark.asyncio
async def test_remote_result_payload_is_redacted(tmp_path: Path) -> None:
    manager, orchestrator, audit, kill, scheduler, socket, session = await _manager(tmp_path)
    socket.auto_respond = False
    try:
        pending = asyncio.create_task(manager.execute_tool("windows_agent.screenshot", {}))
        execute = await _next(socket)
        manager._receive_result(
            session,
            {
                "type": "action_result",
                "execution_id": execute["execution_id"],
                "request_id": execute["request_id"],
                "ok": True,
                "status": "OK",
                "payload": {
                    "device": "fake",
                    "api_token": "device-secret",
                    "nested": {"password": "nested-secret"},
                },
            },
        )
        result = await pending
        assert result.payload == {
            "device": "fake",
            "api_token": "[REDACTED]",
            "nested": {"password": "[REDACTED]"},
        }
    finally:
        await _close(manager, orchestrator, audit, kill, scheduler)


@pytest.mark.asyncio
async def test_high_device_action_rejects_asserted_verification_and_requires_pin(
    tmp_path: Path,
) -> None:
    manager, orchestrator, audit, kill, scheduler, socket, session = await _manager(tmp_path)
    try:
        await manager.handle_message(
            session,
            {
                "type": "action_request",
                "request_id": "request-high",
                "tool_ref": "windows_agent.run_command",
                "arguments": {"command_id": "fixed"},
            },
        )
        request = await _next(socket)
        assert request["type"] == "confirmation_request"
        await manager.handle_message(
            session,
            {
                "type": "confirmation_response",
                "confirmation_id": request["confirmation_id"],
                "confirmed": True,
                "auth_verified": True,
            },
        )
        assert (await _next(socket))["type"] == "error"
        await manager.handle_message(
            session,
            {
                "type": "confirmation_response",
                "confirmation_id": request["confirmation_id"],
                "confirmed": True,
                "auth_method": "pin",
                "credential": "wrong",
            },
        )
        assert (await _next(socket))["type"] == "error"
        await manager.handle_message(
            session,
            {
                "type": "confirmation_response",
                "confirmation_id": request["confirmation_id"],
                "confirmed": True,
                "auth_method": "pin",
                "credential": "1234",
            },
        )
        assert (await _next(socket))["type"] == "execute"
        assert (await _next(socket))["outcome"]["status"] == "COMPLETED"
    finally:
        await _close(manager, orchestrator, audit, kill, scheduler)


@pytest.mark.asyncio
async def test_planner_originated_action_uses_http_confirmation_and_device_execution(
    tmp_path: Path,
) -> None:
    manager, orchestrator, audit, kill, scheduler, socket, session = await _manager(tmp_path)
    try:
        plan = ActionPlan(
            utterance="planner request",
            session_id="planner-session",
            steps=(ActionStep("windows_agent.screenshot", {}),),
        )
        paused = await orchestrator.execute_plan(plan)
        assert paused.pending_confirmation
        assert socket.messages.empty()
        resumed = await orchestrator.resume_confirmation(paused.pending_confirmation)
        assert resumed is not None
        execute = await _next(socket)
        assert execute["type"] == "execute"
        assert resumed.status == "COMPLETED"
        assert socket.messages.empty()
    finally:
        await _close(manager, orchestrator, audit, kill, scheduler)


@pytest.mark.asyncio
async def test_confirmation_resume_does_not_block_the_socket_receive_loop(
    tmp_path: Path,
) -> None:
    manager, orchestrator, audit, kill, scheduler, socket, session = await _manager(tmp_path)
    socket.auto_respond = False
    try:
        await manager.handle_message(
            session,
            {
                "type": "action_request",
                "request_id": "request-loop",
                "tool_ref": "windows_agent.screenshot",
                "arguments": {},
            },
        )
        request = await _next(socket)
        # This used to deadlock: resume_confirmation waited for action_result while
        # the same receive loop was unable to read that result.
        await asyncio.wait_for(
            manager.handle_message(
                session,
                {
                    "type": "confirmation_response",
                    "confirmation_id": request["confirmation_id"],
                    "confirmed": True,
                },
            ),
            timeout=0.2,
        )
        execute = await _next(socket)
        await asyncio.wait_for(
            manager.handle_message(
                session,
                {
                    "type": "action_result",
                    "execution_id": execute["execution_id"],
                    "request_id": execute["request_id"],
                    "ok": True,
                    "status": "OK",
                    "payload": {},
                },
            ),
            timeout=0.2,
        )
        assert (await _next(socket))["outcome"]["status"] == "COMPLETED"
    finally:
        await _close(manager, orchestrator, audit, kill, scheduler)


@pytest.mark.asyncio
async def test_remote_timeout_is_not_retried_automatically(tmp_path: Path) -> None:
    manager, orchestrator, audit, kill, scheduler, socket, session = await _manager(tmp_path)
    socket.auto_respond = False
    orchestrator.agent.config.tool_timeout_seconds = 0.05
    orchestrator.agent.config.max_retries = 2
    orchestrator.agent.config.retry_backoff_seconds = 0
    try:
        await manager.handle_message(
            session,
            {
                "type": "action_request",
                "request_id": "request-timeout",
                "tool_ref": "windows_agent.screenshot",
                "arguments": {},
            },
        )
        request = await _next(socket)
        await manager.handle_message(
            session,
            {
                "type": "confirmation_response",
                "confirmation_id": request["confirmation_id"],
                "confirmed": True,
            },
        )
        assert (await _next(socket))["type"] == "execute"
        result = await _next(socket)
        assert result["type"] == "result"
        assert result["outcome"]["results"][0]["status"] == "TIMEOUT"
        assert socket.messages.empty()
    finally:
        await _close(manager, orchestrator, audit, kill, scheduler)


@pytest.mark.asyncio
async def test_telemetry_is_history_not_a_scheduled_action(tmp_path: Path) -> None:
    manager, orchestrator, audit, kill, scheduler, socket, session = await _manager(tmp_path)
    try:
        await manager.handle_message(
            session,
            {
                "type": "telemetry",
                "sequence": 4,
                "metrics": {
                    "battery_percent": 88,
                    "cpu_percent": None,
                    "disk_percent": 41.5,
                    "disk_free_bytes": None,
                    "online": True,
                },
            },
        )
        assert (await _next(socket))["type"] == "telemetry_ack"
        history = scheduler.list_telemetry(device_id="windows-test")
        assert history[0]["metrics"]["battery_percent"] == 88
        assert scheduler.list_jobs() == []
        await manager.disconnect(session)
        assert scheduler.list_telemetry(device_id="windows-test")[0]["online"] is False
    finally:
        await _close(manager, orchestrator, audit, kill, scheduler)


def test_remote_timeout_provider_covers_backend_limits() -> None:
    bus = RemoteDeviceBus()
    assert bus.tool_timeout_seconds("windows_agent.set_sleep_state", 10) == 305
    assert bus.tool_timeout_seconds("windows_agent.run_command", 10) == 65
    assert bus.tool_timeout_seconds("windows_agent.run_powershell", 10) == 65
    assert bus.tool_timeout_seconds("windows_agent.screenshot", 10) == 10
    assert bus.tool_timeout_seconds("system.ping", 10) == 10


def test_device_authentication_fails_closed(tmp_path: Path) -> None:
    manager = DeviceConnectionManager(
        orchestrator=None,
        bus=RemoteDeviceBus(),
        api_token="expected",  # noqa: S106 - deterministic test credential
        allowed_device_ids=["windows-test"],
    )
    assert manager.authenticate("windows-test", "Bearer expected")
    assert not manager.authenticate("windows-test", "Bearer wrong")
    assert not manager.authenticate("other", "Bearer expected")
    assert not manager.authenticate("windows-test", None)
    manager.api_token = None
    assert not manager.authenticate("windows-test", "Bearer expected")
