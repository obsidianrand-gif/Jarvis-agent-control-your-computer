"""Bounded Perceive → Plan → Select → Policy → Execute → Observe → Respond loop."""

from __future__ import annotations

import asyncio
import inspect
import json
import random
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from jarvis.config import Settings
from jarvis.core.audit import AuditLog, arguments_digest, redact
from jarvis.core.events import EventBroker
from jarvis.core.kill_switch import KillSwitch
from jarvis.core.models import (
    ActionPlan,
    ActionStep,
    AgentOutcome,
    AgentPhase,
    AuthMethod,
    Decision,
    RiskLevel,
    ToolResult,
)
from jarvis.core.planner import PlannerUnavailable, call_planner
from jarvis.core.policy import (
    ConfirmationGrant,
    PolicyGate,
    effective_risk,
)


@dataclass
class AgentConfig:
    max_steps: int = 8
    tool_timeout_seconds: float = 10.0
    max_retries: int = 2
    retry_backoff_seconds: float = 0.25
    retry_jitter_seconds: float = 0.0
    confirmation_timeout_seconds: float = 120.0

    def __post_init__(self) -> None:
        if self.max_steps < 1:
            raise ValueError("max_steps must be at least 1")
        if self.tool_timeout_seconds <= 0:
            raise ValueError("tool_timeout_seconds must be positive")
        if self.max_retries < 0:
            raise ValueError("max_retries cannot be negative")
        if self.retry_backoff_seconds < 0 or self.retry_jitter_seconds < 0:
            raise ValueError("retry delays cannot be negative")
        if self.confirmation_timeout_seconds <= 0:
            raise ValueError("confirmation_timeout_seconds must be positive")

    @classmethod
    def from_settings(cls, settings: Settings) -> AgentConfig:
        return cls(
            max_steps=settings.agent_max_steps,
            tool_timeout_seconds=settings.agent_tool_timeout_seconds,
            max_retries=settings.agent_max_retries,
            retry_backoff_seconds=settings.agent_retry_backoff_seconds,
            retry_jitter_seconds=settings.agent_retry_jitter_seconds,
            confirmation_timeout_seconds=float(settings.confirmation_timeout_seconds),
        )


@dataclass
class _PendingConfirmation:
    plan: ActionPlan
    index: int
    prior_results: list[ToolResult]
    request: Any


class AgentLoop:
    """Execute typed plans through MCP with policy, timeout, retry, and audit controls.

    ``bus`` is intentionally a small protocol (``call_tool``) so tests can use mocked
    tools. The production implementation is :class:`jarvis.core.mcp_bus.MCPBus`.
    """

    def __init__(
        self,
        *,
        bus: Any = None,
        planner: Any = None,
        gate: PolicyGate | None = None,
        audit: AuditLog | None = None,
        kill_switch: KillSwitch | None = None,
        events: EventBroker | None = None,
        config: AgentConfig | None = None,
        settings: Settings | None = None,
        authenticator: Any = None,
        tools: Any = None,
        tool_executor: Any = None,
        policy_gate: PolicyGate | None = None,
        event_broker: EventBroker | None = None,
        max_steps: int | None = None,
        tool_timeout_seconds: float | None = None,
        max_retries: int | None = None,
        retry_backoff_seconds: float | None = None,
    ) -> None:
        self.bus = next(
            (candidate for candidate in (bus, tools, tool_executor) if candidate is not None),
            None,
        )
        if self.bus is None:
            raise ValueError("AgentLoop requires an MCP tool bus or mocked tools")
        self.planner = planner
        self.settings = settings or Settings()
        self.config = config or AgentConfig.from_settings(self.settings)
        overrides = {
            key: value
            for key, value in {
                "max_steps": max_steps,
                "tool_timeout_seconds": tool_timeout_seconds,
                "max_retries": max_retries,
                "retry_backoff_seconds": retry_backoff_seconds,
            }.items()
            if value is not None
        }
        if overrides:
            self.config = replace(self.config, **overrides)
        self.audit = audit if audit is not None else AuditLog(Path(":memory:"))
        self.kill_switch = kill_switch if kill_switch is not None else KillSwitch(Path(":memory:"))
        self.events = (
            events
            if events is not None
            else event_broker
            if event_broker is not None
            else EventBroker()
        )
        selected_gate = gate if gate is not None else policy_gate
        self.gate = (
            selected_gate
            if selected_gate is not None
            else PolicyGate(
                kill_switch_engaged=self.kill_switch.is_engaged(),
                authenticator=authenticator,
            )
        )
        if authenticator is not None:
            self.gate.authenticator = authenticator
        self.gate.kill_switch_engaged = self.kill_switch.is_engaged()
        self._pending: dict[str, _PendingConfirmation] = {}
        self._active_calls: set[asyncio.Task[Any]] = set()
        self._run_status: dict[str, str] = {}
        self._closed = False
        self.kill_switch.subscribe(self._on_kill_switch)

    @property
    def pending_confirmations(self) -> list[dict[str, Any]]:
        return [entry.request.to_dict() for entry in self._pending.values()]

    @property
    def run_status(self) -> dict[str, str]:
        return dict(self._run_status)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        for task in tuple(self._active_calls):
            task.cancel()
        self._active_calls.clear()

    def _on_kill_switch(self, engaged: bool) -> None:
        self.gate.kill_switch_engaged = engaged
        self.events.publish(
            session_id="system",
            phase=AgentPhase.EXECUTE,
            event_type="KILL_SWITCH_ENGAGED" if engaged else "KILL_SWITCH_DISARMED",
            data={"engaged": engaged},
        )
        if engaged:
            for task in tuple(self._active_calls):
                task.cancel()

    @staticmethod
    def _safe_data(value: Any) -> Any:
        """Convert event data to JSON-safe values without retaining credentials."""
        value = redact(value)
        if isinstance(value, Mapping):
            return {str(key): AgentLoop._safe_data(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [AgentLoop._safe_data(item) for item in value]
        if isinstance(value, (str, int, float, bool)) or value is None:
            return value
        if hasattr(value, "value"):
            return str(value.value)
        if isinstance(value, Path):
            return str(value)
        return str(value)

    def _emit(
        self,
        event_log: list[dict[str, Any]] | None,
        *,
        session_id: str,
        phase: AgentPhase | str,
        event_type: str,
        data: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        safe = self._safe_data(data or {})
        event = self.events.publish(
            session_id=session_id,
            phase=phase.value if isinstance(phase, AgentPhase) else str(phase),
            event_type=event_type,
            data=safe,
        )
        if event_log is not None:
            event_log.append(event)
        return event

    def _audit(
        self, *, session_id: str, event_type: str, data: dict[str, Any] | None = None, **kwargs: Any
    ) -> None:
        safe = self._safe_data(data or {})
        extra_detail = kwargs.pop("detail", None)
        detail_parts = []
        if data is not None:
            detail_parts.append(json.dumps(safe, sort_keys=True, default=str))
        if extra_detail is not None:
            detail_parts.append(str(extra_detail))
        self.audit.append(
            event_type=event_type,
            session_id=session_id,
            detail="; ".join(detail_parts) or None,
            **kwargs,
        )

    async def run(
        self,
        observation: Mapping[str, Any] | str,
        *,
        session_id: str | None = None,
        plan: ActionPlan | None = None,
    ) -> AgentOutcome:
        """Run the complete agent loop for an observation or transcript."""
        if isinstance(observation, str):
            observation = {"text": observation}
        sid = session_id or uuid.uuid4().hex
        event_log: list[dict[str, Any]] = []
        self._run_status[sid] = AgentPhase.PERCEIVE.value
        text = str(observation.get("text") or observation.get("utterance") or "")
        self._emit(
            event_log,
            session_id=sid,
            phase=AgentPhase.PERCEIVE,
            event_type="OBSERVATION_RECEIVED",
            data={"text_digest": arguments_digest({"text": text})},
        )
        self._audit(
            session_id=sid,
            event_type="PERCEIVE",
            data={"text_digest": arguments_digest({"text": text})},
        )
        try:
            if plan is None:
                if self.planner is None:
                    raise PlannerUnavailable("No planner is configured for this agent loop")
                self._run_status[sid] = AgentPhase.PLAN.value
                self._emit(
                    event_log,
                    session_id=sid,
                    phase=AgentPhase.PLAN,
                    event_type="PLANNING",
                )
                plan = await call_planner(self.planner, observation, session_id=sid)
            else:
                plan = replace(plan, session_id=sid)
            self._run_status[sid] = AgentPhase.SELECT_TOOLS.value
            self._emit(
                event_log,
                session_id=sid,
                phase=AgentPhase.PLAN,
                event_type="PLAN_CREATED",
                data={"step_count": len(plan.steps)},
            )
            self._audit(
                session_id=sid,
                event_type="PLAN_CREATED",
                data={"step_count": len(plan.steps)},
            )
            return await self._execute_plan(plan, session_id=sid, event_log=event_log)
        except Exception as exc:
            self._run_status[sid] = "ERROR"
            self._emit(
                event_log,
                session_id=sid,
                phase=AgentPhase.RESPOND,
                event_type="AGENT_ERROR",
                data={"error_type": type(exc).__name__},
            )
            self._audit(
                session_id=sid,
                event_type="AGENT_ERROR",
                data={"error_type": type(exc).__name__},
            )
            raise

    async def execute(
        self,
        observation: Mapping[str, Any] | str,
        *,
        session_id: str | None = None,
        plan: ActionPlan | None = None,
    ) -> AgentOutcome:
        """Alias for :meth:`run` used by device adapters."""
        return await self.run(observation, session_id=session_id, plan=plan)

    def select_tools(self, plan: ActionPlan) -> list[ActionStep]:
        """Select canonical MCP steps, bounded by the configured step budget.

        Unknown references are retained so the PolicyGate can explicitly deny them;
        they are never silently discarded or executed.
        """
        return list(plan.steps[: self.config.max_steps])

    # Descriptive alias for registry integrations.
    select_mcp_tools = select_tools

    async def execute_plan(
        self,
        plan: ActionPlan,
        *,
        start_index: int = 0,
        prior_results: list[ToolResult] | None = None,
        confirmation_id: str | None = None,
    ) -> AgentOutcome:
        """Execute an already constructed plan (useful for operator plans and tests)."""
        event_log: list[dict[str, Any]] = []
        if start_index == 0 and not prior_results:
            self._emit(
                event_log,
                session_id=plan.session_id,
                phase=AgentPhase.PERCEIVE,
                event_type="OBSERVATION_RECEIVED",
                data={"text_digest": arguments_digest({"text": plan.utterance})},
            )
            self._emit(
                event_log,
                session_id=plan.session_id,
                phase=AgentPhase.PLAN,
                event_type="PLAN_CREATED",
                data={"step_count": len(plan.steps)},
            )
        return await self._execute_plan(
            plan,
            session_id=plan.session_id,
            event_log=event_log,
            start_index=start_index,
            prior_results=prior_results,
            confirmation_id=confirmation_id,
        )

    async def _execute_plan(
        self,
        plan: ActionPlan,
        *,
        session_id: str,
        event_log: list[dict[str, Any]],
        start_index: int = 0,
        prior_results: list[ToolResult] | None = None,
        confirmation_id: str | None = None,
    ) -> AgentOutcome:
        if start_index < 0 or start_index > len(plan.steps):
            raise ValueError("start_index is outside the plan")
        plan = replace(plan, session_id=session_id)
        sid = session_id
        self._run_status[sid] = AgentPhase.SELECT_TOOLS.value
        results = list(prior_results or [])
        completed: dict[int, ToolResult] = {index: result for index, result in enumerate(results)}
        limit = min(len(plan.steps), self.config.max_steps)
        selected = self.select_tools(plan)
        await self._prepare_tool_policies(selected)
        unknown = [step.tool_ref for step in selected if not self.gate.is_declared(step.tool_ref)]
        self._emit(
            event_log,
            session_id=sid,
            phase=AgentPhase.SELECT_TOOLS,
            event_type="TOOLS_SELECTED",
            data={
                "tool_refs": [step.tool_ref for step in selected],
                "unknown_tool_refs": unknown,
                "max_steps": self.config.max_steps,
            },
        )
        self._audit(
            session_id=sid,
            event_type="TOOLS_SELECTED",
            data={"tool_refs": [step.tool_ref for step in selected]},
        )
        if len(plan.steps) > self.config.max_steps:
            self._emit(
                event_log,
                session_id=sid,
                phase=AgentPhase.SELECT_TOOLS,
                event_type="MAX_STEPS_EXCEEDED",
                data={"max_steps": self.config.max_steps, "planned_steps": len(plan.steps)},
            )

        pending_confirmation: str | None = None
        pending_prompt = ""
        steps_executed = 0
        terminal_status = "COMPLETED"

        for index in range(start_index, limit):
            step = plan.steps[index]
            dependency_error = self._dependency_error(step, index, completed)
            if dependency_error:
                result = ToolResult(
                    tool_ref=step.tool_ref,
                    ok=False,
                    status="DENIED",
                    payload={"reason": dependency_error},
                )
                results.append(result)
                completed[index] = result
                self._emit(
                    event_log,
                    session_id=sid,
                    phase=AgentPhase.OBSERVE,
                    event_type="STEP_SKIPPED",
                    data={"tool_ref": step.tool_ref, "reason": dependency_error},
                )
                self._audit(
                    session_id=sid,
                    event_type="STEP_SKIPPED",
                    tool_ref=step.tool_ref,
                    result_status="DENIED",
                    detail=dependency_error,
                )
                continue

            digest = arguments_digest(step.arguments)
            self._run_status[sid] = AgentPhase.POLICY_CHECK.value
            decision = self.gate.evaluate(
                step,
                arguments_digest=digest,
                confirmation_id=confirmation_id if index == start_index else None,
            )
            self._emit(
                event_log,
                session_id=sid,
                phase=AgentPhase.POLICY_CHECK,
                event_type="POLICY_DECISION",
                data={
                    "tool_ref": step.tool_ref,
                    "risk": decision.risk.value,
                    "decision": decision.decision.value,
                    "required_auth": decision.required_auth.value,
                    "confirmation_id": decision.confirmation_id,
                },
            )
            self._audit(
                session_id=sid,
                event_type="POLICY_DECISION",
                tool_ref=step.tool_ref,
                arguments_digest=digest,
                risk=decision.risk.value,
                decision=decision.decision.value,
                confirmation_id=decision.confirmation_id,
                detail=decision.reason,
            )

            if decision.decision == Decision.CONFIRM_REQUIRED:
                request = self.gate.request_confirmation(
                    step,
                    arguments_digest=digest,
                    timeout_seconds=self.config.confirmation_timeout_seconds,
                )
                self._pending[request.confirmation_id] = _PendingConfirmation(
                    plan=plan,
                    index=index,
                    prior_results=list(results),
                    request=request,
                )
                pending_confirmation = request.confirmation_id
                pending_prompt = request.prompt
                terminal_status = "AWAITING_CONFIRMATION"
                self._emit(
                    event_log,
                    session_id=sid,
                    phase=AgentPhase.POLICY_CHECK,
                    event_type="CONFIRMATION_REQUESTED",
                    data=request.to_dict(),
                )
                self._audit(
                    session_id=sid,
                    event_type="CONFIRMATION_REQUESTED",
                    tool_ref=step.tool_ref,
                    arguments_digest=digest,
                    risk=decision.risk.value,
                    decision=decision.decision.value,
                    confirmation_id=request.confirmation_id,
                    detail=request.prompt,
                )
                break

            if decision.decision == Decision.DENY:
                result = ToolResult(tool_ref=step.tool_ref, ok=False, status="DENIED")
                results.append(result)
                completed[index] = result
                terminal_status = "DENIED"
                self._emit(
                    event_log,
                    session_id=sid,
                    phase=AgentPhase.OBSERVE,
                    event_type="TOOL_DENIED",
                    data={"tool_ref": step.tool_ref, "status": "DENIED"},
                )
                self._audit(
                    session_id=sid,
                    event_type="TOOL_RESULT",
                    tool_ref=step.tool_ref,
                    result_status="DENIED",
                )
                break

            # ALLOW_WITH_NOTICE is accepted for third-party policy extensions; the
            # built-in MEDIUM declaration takes the CONFIRM_REQUIRED branch above.
            if decision.decision == Decision.ALLOW_WITH_NOTICE:
                self._emit(
                    event_log,
                    session_id=sid,
                    phase=AgentPhase.POLICY_CHECK,
                    event_type="USER_NOTICE",
                    data={"tool_ref": step.tool_ref, "risk": decision.risk.value},
                )

            steps_executed += 1
            self._run_status[sid] = AgentPhase.EXECUTE.value
            result = await self._execute_with_retries(
                step,
                session_id=sid,
                event_log=event_log,
                risk=decision.risk,
                confirmation_id=decision.confirmation_id,
            )
            results.append(result)
            completed[index] = result
            self._run_status[sid] = AgentPhase.OBSERVE.value
            self._emit(
                event_log,
                session_id=sid,
                phase=AgentPhase.OBSERVE,
                event_type="TOOL_OBSERVED",
                data={
                    "tool_ref": step.tool_ref,
                    "ok": result.ok,
                    "status": result.status,
                    "attempt": result.attempt,
                    "retryable": result.retryable,
                },
            )
            self._audit(
                session_id=sid,
                event_type="TOOL_RESULT",
                tool_ref=step.tool_ref,
                result_status=result.status,
                detail=f"attempt={result.attempt}",
            )
            if not result.ok:
                terminal_status = "ERROR" if result.status != "DENIED" else "DENIED"
                break

        if pending_confirmation:
            response = pending_prompt
        elif not results and start_index == 0:
            response = "No actions were planned."
            terminal_status = "NO_ACTIONS"
        elif results and all(result.ok for result in results):
            response = "Actions completed."
        else:
            response = "Action was not completed."
            if terminal_status == "COMPLETED":
                terminal_status = "ERROR"
        if len(plan.steps) > self.config.max_steps:
            response += f" Only the first {self.config.max_steps} steps were allowed."

        self._run_status[sid] = terminal_status
        self._emit(
            event_log,
            session_id=sid,
            phase=AgentPhase.RESPOND,
            event_type="AGENT_RESPONSE",
            data={
                "status": terminal_status,
                "response": response,
                "steps_executed": steps_executed,
            },
        )
        self._audit(
            session_id=sid,
            event_type="RESPONSE",
            result_status=terminal_status,
            detail=response,
        )
        return AgentOutcome(
            plan=plan,
            results=results,
            pending_confirmation=pending_confirmation,
            spoken_response=response,
            status=terminal_status,
            events=event_log,
            steps_executed=steps_executed,
        )

    async def _prepare_tool_policies(self, steps: list[ActionStep]) -> None:
        """Declare dynamic registry tools before the deny-by-default check.

        Discovery is read-only and restricted to enabled MCP servers.  If discovery
        fails, the tool remains unknown and is denied; it is never executed to work
        around a policy lookup failure.
        """
        tool_risk = getattr(self.bus, "tool_risk", None)
        if not callable(tool_risk):
            return
        has_registry = getattr(self.bus, "registry", None) is not None
        risk_rank = {RiskLevel.LOW: 0, RiskLevel.MEDIUM: 1, RiskLevel.HIGH: 2}
        for step in steps:
            declared = self.gate.is_declared(step.tool_ref)
            if declared and not has_registry:
                continue
            try:
                risk = await tool_risk(step.tool_ref)
            except asyncio.CancelledError:
                raise
            except Exception:
                # Discovery failure leaves the tool unknown; the gate will deny it.
                risk = None
            if not isinstance(risk, RiskLevel):
                continue
            if not declared:
                self.gate.declare_tool(step.tool_ref, risk)
                continue
            current = self.gate.tool_risks.get(step.tool_ref)
            # Registry policy can escalate a built-in declaration, but a planner or
            # a lower-priority registry default cannot silently downgrade it.
            if current is None or risk_rank[risk] > risk_rank[current]:
                self.gate.declare_tool(step.tool_ref, risk)

    @staticmethod
    def _dependency_error(
        step: ActionStep, index: int, completed: dict[int, ToolResult]
    ) -> str | None:
        for dependency in step.depends_on:
            if dependency < 1 or dependency > index:
                return f"invalid dependency index: {dependency}"
            dependency_result = completed.get(dependency - 1)
            if dependency_result is None or not dependency_result.ok:
                return f"dependency {dependency} did not succeed"
        return None

    async def _execute_with_retries(
        self,
        step: ActionStep,
        *,
        session_id: str,
        event_log: list[dict[str, Any]],
        risk: RiskLevel,
        confirmation_id: str | None,
    ) -> ToolResult:
        max_retries = step.max_retries if step.max_retries is not None else self.config.max_retries
        if max_retries < 0:
            raise ValueError("max_retries cannot be negative")
        timeout = step.timeout_seconds or self.config.tool_timeout_seconds
        timeout_provider = getattr(self.bus, "tool_timeout_seconds", None)
        if callable(timeout_provider):
            # A bus may require a longer bound for a backend that cannot be cancelled
            # safely after a caller timeout (for example, a fixed shell command).
            timeout = timeout_provider(step.tool_ref, timeout)
        if timeout <= 0:
            raise ValueError("tool timeout must be positive")
        retry_policy = getattr(self.bus, "retry_timeouts_for", None)
        if callable(retry_policy):
            retry_transport_errors = (
                True if retry_policy(step.tool_ref) else bool(step.idempotency_key)
            )
        else:
            retry_transport_errors = (
                bool(step.idempotency_key)
                if getattr(self.bus, "retry_timeouts", True) is False
                else True
            )

        for attempt in range(1, max_retries + 2):
            if self.kill_switch.is_engaged():
                return ToolResult(tool_ref=step.tool_ref, ok=False, status="DENIED")
            self._emit(
                event_log,
                session_id=session_id,
                phase=AgentPhase.EXECUTE,
                event_type="TOOL_INVOCATION",
                data={
                    "tool_ref": step.tool_ref,
                    "attempt": attempt,
                    "timeout_seconds": timeout,
                    "risk": risk.value,
                },
            )
            self._audit(
                session_id=session_id,
                event_type="TOOL_INVOCATION",
                tool_ref=step.tool_ref,
                arguments_digest=arguments_digest(step.arguments),
                risk=risk.value,
                confirmation_id=confirmation_id,
                detail=f"attempt={attempt}",
            )
            try:
                result = await self._call_with_timeout(step, timeout)
            except asyncio.CancelledError:
                if self.kill_switch.is_engaged():
                    return ToolResult(tool_ref=step.tool_ref, ok=False, status="DENIED")
                raise
            except TimeoutError:
                result = ToolResult(
                    tool_ref=step.tool_ref,
                    ok=False,
                    status="TIMEOUT",
                    payload={"error": "tool timed out"},
                    retryable=retry_transport_errors,
                    attempt=attempt,
                )
            except (ConnectionError, OSError) as exc:
                result = ToolResult(
                    tool_ref=step.tool_ref,
                    ok=False,
                    status="ERROR",
                    payload={"error_type": type(exc).__name__},
                    retryable=retry_transport_errors,
                    attempt=attempt,
                )
            except Exception as exc:
                result = ToolResult(
                    tool_ref=step.tool_ref,
                    ok=False,
                    status="ERROR",
                    payload={"error_type": type(exc).__name__},
                    # Arbitrary failures are not blindly retried. An explicit
                    # idempotency key is the operator's opt-in for safe replay.
                    retryable=bool(step.idempotency_key),
                    attempt=attempt,
                )
            else:
                result = self._normalize_result(step.tool_ref, result, attempt)

            if result.ok or not result.retryable or attempt > max_retries:
                return result
            delay = self.config.retry_backoff_seconds * (2 ** (attempt - 1))
            if self.config.retry_jitter_seconds:
                # Jitter is for load spreading, not a security decision.
                delay += random.uniform(0, self.config.retry_jitter_seconds)  # noqa: S311
            self._emit(
                event_log,
                session_id=session_id,
                phase=AgentPhase.EXECUTE,
                event_type="TOOL_RETRY",
                data={
                    "tool_ref": step.tool_ref,
                    "attempt": attempt,
                    "next_attempt": attempt + 1,
                    "backoff_seconds": delay,
                },
            )
            self._audit(
                session_id=session_id,
                event_type="TOOL_RETRY",
                tool_ref=step.tool_ref,
                result_status=result.status,
                detail=f"attempt={attempt};backoff_seconds={delay}",
            )
            await asyncio.sleep(delay)
        raise AssertionError("retry loop exited unexpectedly")

    async def _call_with_timeout(self, step: ActionStep, timeout: float) -> Any:
        if hasattr(self.bus, "call_tool"):
            method = self.bus.call_tool
        elif isinstance(self.bus, Mapping):
            tool = self.bus[step.tool_ref]

            def method(_tool_ref: str, arguments: dict[str, Any]) -> Any:
                return tool(arguments)

        elif callable(self.bus):
            method = self.bus
        else:
            raise TypeError("tool bus must expose call_tool(), be callable, or be a mapping")

        async def invoke() -> Any:
            if inspect.iscoroutinefunction(method):
                return await method(step.tool_ref, step.arguments)
            # Sync test/operator adapters run off the event loop. The outer wait_for
            # still bounds the caller; production MCP calls are asynchronous and can
            # be cancelled directly.
            value = await asyncio.to_thread(method, step.tool_ref, step.arguments)
            if inspect.isawaitable(value):
                return await value
            return value

        task = asyncio.create_task(invoke())
        self._active_calls.add(task)
        try:
            return await asyncio.wait_for(task, timeout=timeout)
        finally:
            self._active_calls.discard(task)

    @staticmethod
    def _normalize_result(tool_ref: str, value: Any, attempt: int) -> ToolResult:
        if isinstance(value, ToolResult):
            return replace(value, attempt=attempt)
        if isinstance(value, Mapping):
            status = str(value.get("status", "OK" if value.get("ok", False) else "ERROR"))
            payload = value.get("payload", value)
            if not isinstance(payload, dict):
                payload = {"result": payload}
            return ToolResult(
                tool_ref=tool_ref,
                ok=bool(value.get("ok", status == "OK")),
                status=status,
                payload=payload,
                retryable=bool(value.get("retryable", False)),
                attempt=attempt,
            )
        return ToolResult(
            tool_ref=tool_ref, ok=True, status="OK", payload={"result": value}, attempt=attempt
        )

    async def approve_confirmation(
        self,
        confirmation_id: str,
        *,
        confirmed: bool = True,
        auth_method: AuthMethod | str | None = None,
        credential: str | None = None,
    ) -> bool:
        """Approve a pending request after explicit consent and required verification."""
        entry = self._pending.get(confirmation_id)
        if entry is None:
            return False
        if entry.request.expires_at < time.time():
            self._pending.pop(confirmation_id, None)
            self.gate.revoke_confirmation(confirmation_id)
            self._audit(
                session_id=entry.plan.session_id,
                event_type="CONFIRMATION_EXPIRED",
                tool_ref=entry.plan.steps[entry.index].tool_ref,
                confirmation_id=confirmation_id,
            )
            return False
        if not confirmed:
            self._pending.pop(confirmation_id, None)
            self.gate.revoke_confirmation(confirmation_id)
            self._audit(
                session_id=entry.plan.session_id,
                event_type="CONFIRMATION_DENIED",
                tool_ref=entry.plan.steps[entry.index].tool_ref,
                confirmation_id=confirmation_id,
            )
            raise PermissionError("Confirmation was denied")

        step = entry.plan.steps[entry.index]
        risk = effective_risk(step, self.gate.tool_risks)
        method: AuthMethod | None = None
        verified = False
        if risk == RiskLevel.HIGH:
            try:
                method = AuthMethod(str(auth_method).lower()) if auth_method is not None else None
            except ValueError as exc:
                raise PermissionError("HIGH risk requires PIN or biometric verification") from exc
            if method not in (AuthMethod.PIN, AuthMethod.BIOMETRIC) or not credential:
                self._audit(
                    session_id=entry.plan.session_id,
                    event_type="AUTH_REQUIRED",
                    tool_ref=step.tool_ref,
                    confirmation_id=confirmation_id,
                    detail="PIN or biometric proof required",
                )
                raise PermissionError("HIGH risk requires PIN or biometric verification")
            verified = await self.gate.verify_credential(method, credential)
            if not verified:
                self._audit(
                    session_id=entry.plan.session_id,
                    event_type="AUTH_FAILED",
                    tool_ref=step.tool_ref,
                    confirmation_id=confirmation_id,
                )
                raise PermissionError("PIN or biometric verification failed")

        self.gate.register_confirmation(
            ConfirmationGrant(
                confirmation_id=confirmation_id,
                tool_ref=step.tool_ref,
                arguments_digest=arguments_digest(step.arguments),
                expires_at=time.time() + self.config.confirmation_timeout_seconds,
                risk=risk,
                explicit_confirmation=True,
                auth_method=method if risk == RiskLevel.HIGH else None,
                auth_verified=verified if risk == RiskLevel.HIGH else False,
            )
        )
        self._pending.pop(confirmation_id, None)
        self._audit(
            session_id=entry.plan.session_id,
            event_type="CONFIRMATION_GRANTED",
            tool_ref=step.tool_ref,
            confirmation_id=confirmation_id,
            risk=risk.value,
            detail=f"auth_method={method.value if method else AuthMethod.CONFIRM.value}",
        )
        return True

    async def resume_confirmation(
        self,
        confirmation_id: str,
        *,
        confirmed: bool = True,
        auth_method: AuthMethod | str | None = None,
        credential: str | None = None,
    ) -> AgentOutcome | None:
        entry = self._pending.get(confirmation_id)
        if entry is None:
            return None
        approved = await self.approve_confirmation(
            confirmation_id,
            confirmed=confirmed,
            auth_method=auth_method,
            credential=credential,
        )
        if not approved:
            return None
        return await self._execute_plan(
            entry.plan,
            session_id=entry.plan.session_id,
            event_log=[],
            start_index=entry.index,
            prior_results=entry.prior_results,
            confirmation_id=confirmation_id,
        )
