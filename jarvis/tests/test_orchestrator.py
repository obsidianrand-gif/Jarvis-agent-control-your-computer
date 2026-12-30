from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from jarvis.core.audit import AuditLog
from jarvis.core.auth import CallbackAuthenticator
from jarvis.core.kill_switch import KillSwitch
from jarvis.core.models import ActionPlan, ActionStep, ToolResult
from jarvis.core.orchestrator import Orchestrator


class FakeBus:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call_tool(self, tool_ref: str, arguments: dict[str, Any]) -> ToolResult:
        self.calls.append((tool_ref, arguments))
        return ToolResult(tool_ref=tool_ref, ok=True, status="OK", payload={"fake": True})


@pytest.fixture
def orchestrator(tmp_path: Path) -> tuple[Orchestrator, FakeBus, AuditLog, KillSwitch]:
    audit = AuditLog(tmp_path / "audit.sqlite")
    switch = KillSwitch(tmp_path / "kill.sqlite")
    bus = FakeBus()
    authenticator = CallbackAuthenticator(lambda method, credential: credential == "valid-proof")
    orchestrator = Orchestrator(
        audit=audit,
        kill_switch=switch,
        bus=bus,  # type: ignore[arg-type]
        authenticator=authenticator,
    )
    yield orchestrator, bus, audit, switch
    orchestrator.close()
    audit.close()
    switch.close()


@pytest.mark.asyncio
async def test_low_risk_plan_executes_in_order(orchestrator: tuple) -> None:
    orch, bus, _, _ = orchestrator
    plan = ActionPlan(
        utterance="ping",
        session_id="session-1",
        steps=(
            ActionStep(tool_ref="system.ping", arguments={"message": "hello"}),
            ActionStep(tool_ref="system.policy_status", depends_on=(1,)),
        ),
    )
    outcome = await orch.execute_plan(plan)
    assert [result.ok for result in outcome.results] == [True, True]
    assert [call[0] for call in bus.calls] == ["system.ping", "system.policy_status"]


@pytest.mark.asyncio
async def test_high_risk_plan_requires_proof_and_resumes_once(orchestrator: tuple) -> None:
    orch, bus, _, _ = orchestrator
    plan = ActionPlan(
        utterance="read",
        session_id="session-2",
        steps=(ActionStep(tool_ref="files.read_text", arguments={"path": "notes.txt"}),),
    )
    paused = await orch.execute_plan(plan)
    assert paused.pending_confirmation is not None
    assert bus.calls == []

    with pytest.raises(PermissionError, match="PIN or biometric"):
        await orch.resume_confirmation(paused.pending_confirmation)
    with pytest.raises(PermissionError, match="verification failed"):
        await orch.resume_confirmation(
            paused.pending_confirmation, auth_method="pin", credential="wrong"
        )

    resumed = await orch.resume_confirmation(
        paused.pending_confirmation, auth_method="pin", credential="valid-proof"
    )
    assert resumed is not None
    assert resumed.results[-1].ok is True
    assert len(bus.calls) == 1
    assert await orch.resume_confirmation(paused.pending_confirmation) is None


@pytest.mark.asyncio
async def test_medium_risk_requires_confirmation(orchestrator: tuple) -> None:
    orch, bus, _, _ = orchestrator
    plan = ActionPlan(
        utterance="scene",
        session_id="session-medium",
        steps=(
            ActionStep(tool_ref="home_assistant.scene_apply", arguments={"scene": "scene.test"}),
        ),
    )
    paused = await orch.execute_plan(plan)
    assert paused.pending_confirmation is not None
    assert bus.calls == []
    resumed = await orch.resume_confirmation(paused.pending_confirmation)
    assert resumed is not None
    assert resumed.results[-1].ok is True
    assert len(bus.calls) == 1


@pytest.mark.asyncio
async def test_kill_switch_prevents_dispatch(orchestrator: tuple) -> None:
    orch, bus, _, switch = orchestrator
    switch.set(True)
    plan = ActionPlan(
        utterance="ping",
        session_id="session-3",
        steps=(ActionStep(tool_ref="system.ping"),),
    )
    outcome = await orch.execute_plan(plan)
    assert outcome.results[0].status == "DENIED"
    assert bus.calls == []
