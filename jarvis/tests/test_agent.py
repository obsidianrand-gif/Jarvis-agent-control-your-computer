from __future__ import annotations

import asyncio
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from jarvis.core.agent import AgentConfig, AgentLoop
from jarvis.core.audit import AuditLog
from jarvis.core.auth import BiometricAuthenticator, CallbackAuthenticator
from jarvis.core.kill_switch import KillSwitch
from jarvis.core.models import ActionPlan, ActionStep, AuthMethod, RiskLevel, ToolResult
from jarvis.core.planner import StaticPlanner


class MockBus:
    def __init__(self, outcomes: list[Any] | None = None) -> None:
        self.outcomes = list(outcomes or [])
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call_tool(self, tool_ref: str, arguments: dict[str, Any]) -> Any:
        self.calls.append((tool_ref, arguments))
        outcome = self.outcomes.pop(0) if self.outcomes else ToolResult(tool_ref, True, "OK")
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class SlowFirstBus(MockBus):
    async def call_tool(self, tool_ref: str, arguments: dict[str, Any]) -> Any:
        self.calls.append((tool_ref, arguments))
        if len(self.calls) == 1:
            await asyncio.sleep(1)
        return ToolResult(tool_ref, True, "OK")


class TimeoutProviderBus(MockBus):
    def tool_timeout_seconds(self, tool_ref: str, default: float) -> float:
        return 0.2


def _plan(*steps: ActionStep, session_id: str = "agent-test") -> ActionPlan:
    return ActionPlan(utterance="test", session_id=session_id, steps=tuple(steps))


@contextmanager
def _agent(
    tmp_path: Path,
    bus: Any,
    plan: ActionPlan,
    *,
    config: AgentConfig | None = None,
    authenticator: Any = None,
):
    audit = AuditLog(tmp_path / "audit.sqlite")
    switch = KillSwitch(tmp_path / "kill.sqlite")
    agent = AgentLoop(
        bus=bus,
        planner=StaticPlanner(plan),
        audit=audit,
        kill_switch=switch,
        authenticator=authenticator,
        config=config
        or AgentConfig(
            max_steps=8,
            tool_timeout_seconds=0.1,
            max_retries=1,
            retry_backoff_seconds=0,
            confirmation_timeout_seconds=60,
        ),
    )
    try:
        yield agent, bus
    finally:
        agent.close()
        audit.close()
        switch.close()


@pytest.mark.asyncio
async def test_agent_loop_phases_and_max_steps(tmp_path: Path) -> None:
    bus = MockBus()
    plan = _plan(
        ActionStep("system.ping"),
        ActionStep("system.policy_status", depends_on=(1,)),
        ActionStep("system.ping"),
    )
    with _agent(
        tmp_path,
        bus,
        plan,
        config=AgentConfig(max_steps=2, tool_timeout_seconds=0.1, retry_backoff_seconds=0),
    ) as (agent, _):
        outcome = await agent.run("ping")

    assert len(bus.calls) == 2
    assert outcome.steps_executed == 2
    assert "first 2 steps" in outcome.spoken_response
    phases = {event["phase"] for event in outcome.events}
    assert {
        "PERCEIVE",
        "PLAN",
        "SELECT_TOOLS",
        "POLICY_CHECK",
        "EXECUTE",
        "OBSERVE",
        "RESPOND",
    } <= phases


@pytest.mark.asyncio
async def test_tool_timeout_retries_with_backoff(tmp_path: Path) -> None:
    bus = SlowFirstBus()
    plan = _plan(ActionStep("system.ping"))
    with _agent(
        tmp_path,
        bus,
        plan,
        config=AgentConfig(
            max_steps=2,
            tool_timeout_seconds=0.01,
            max_retries=1,
            retry_backoff_seconds=0,
        ),
    ) as (agent, _):
        outcome = await agent.execute_plan(plan)

    assert len(bus.calls) == 2
    assert outcome.results[-1].ok is True
    assert outcome.results[-1].attempt == 2
    assert any(event["type"] == "TOOL_RETRY" for event in outcome.events)


@pytest.mark.asyncio
async def test_non_retryable_tool_error_is_not_retried(tmp_path: Path) -> None:
    bus = MockBus([ToolResult("system.ping", False, "ERROR", retryable=False)])
    plan = _plan(ActionStep("system.ping"))
    with _agent(tmp_path, bus, plan) as (agent, _):
        outcome = await agent.execute_plan(plan)
    assert len(bus.calls) == 1
    assert outcome.status == "ERROR"


@pytest.mark.asyncio
async def test_medium_tool_waits_for_confirmation(tmp_path: Path) -> None:
    bus = MockBus()
    plan = _plan(ActionStep("home_assistant.scene_apply", {"scene": "scene.test"}))
    with _agent(tmp_path, bus, plan) as (agent, _):
        paused = await agent.run("scene")
        assert paused.pending_confirmation is not None
        assert bus.calls == []
        resumed = await agent.resume_confirmation(paused.pending_confirmation)
        assert resumed is not None
        assert resumed.results[-1].ok is True
    assert len(bus.calls) == 1


@pytest.mark.asyncio
async def test_high_tool_requires_verified_pin(tmp_path: Path) -> None:
    bus = MockBus()
    authenticator = CallbackAuthenticator(
        lambda method, credential: method == AuthMethod.PIN and credential == "1234"
    )
    plan = _plan(ActionStep("files.read_text", {"path": "notes.txt"}))
    with _agent(tmp_path, bus, plan, authenticator=authenticator) as (agent, _):
        paused = await agent.run("read")
        assert paused.pending_confirmation is not None
        with pytest.raises(PermissionError, match="PIN or biometric"):
            await agent.resume_confirmation(paused.pending_confirmation)
        with pytest.raises(PermissionError, match="verification failed"):
            await agent.resume_confirmation(
                paused.pending_confirmation, auth_method="pin", credential="wrong"
            )
        resumed = await agent.resume_confirmation(
            paused.pending_confirmation, auth_method="pin", credential="1234"
        )
        assert resumed is not None
        assert resumed.results[-1].ok is True
    assert len(bus.calls) == 1


@pytest.mark.asyncio
async def test_unknown_tool_is_denied_without_dispatch(tmp_path: Path) -> None:
    bus = MockBus()
    plan = _plan(ActionStep("unknown.tool"))
    with _agent(tmp_path, bus, plan) as (agent, _):
        outcome = await agent.execute_plan(plan)
    assert outcome.status == "DENIED"
    assert outcome.results[0].status == "DENIED"
    assert bus.calls == []


@pytest.mark.asyncio
async def test_high_tool_accepts_verified_biometric(tmp_path: Path) -> None:
    bus = MockBus()
    authenticator = BiometricAuthenticator(
        lambda method, credential: credential == "biometric-proof"
    )
    plan = _plan(ActionStep("files.read_text", {"path": "notes.txt"}))
    with _agent(tmp_path, bus, plan, authenticator=authenticator) as (agent, _):
        paused = await agent.run("read")
        resumed = await agent.resume_confirmation(
            paused.pending_confirmation,
            auth_method="biometric",
            credential="biometric-proof",
        )
        assert resumed is not None
        assert resumed.results[-1].ok is True
    assert len(bus.calls) == 1


class DynamicBus(MockBus):
    registry = object()

    async def tool_risk(self, tool_ref: str) -> RiskLevel:
        return RiskLevel.MEDIUM


@pytest.mark.asyncio
async def test_dynamic_registry_tool_gets_consent_before_execution(tmp_path: Path) -> None:
    bus = DynamicBus()
    plan = _plan(ActionStep("demo.echo", {"message": "hello"}))
    with _agent(tmp_path, bus, plan) as (agent, _):
        paused = await agent.run("dynamic")
        assert paused.pending_confirmation is not None
        assert bus.calls == []
        resumed = await agent.resume_confirmation(paused.pending_confirmation)
        assert resumed is not None
        assert resumed.results[-1].ok is True
    assert bus.calls == [("demo.echo", {"message": "hello"})]


@pytest.mark.asyncio
async def test_bus_can_extend_timeout_for_a_known_backend(tmp_path: Path) -> None:
    bus = TimeoutProviderBus()
    plan = _plan(ActionStep("system.ping", timeout_seconds=0.001))
    with _agent(
        tmp_path,
        bus,
        plan,
        config=AgentConfig(tool_timeout_seconds=0.01, max_retries=0),
    ) as (agent, _):
        outcome = await agent.run("ping")
    invocation = next(event for event in outcome.events if event["type"] == "TOOL_INVOCATION")
    assert invocation["data"]["timeout_seconds"] == 0.2
    assert outcome.status == "COMPLETED"
