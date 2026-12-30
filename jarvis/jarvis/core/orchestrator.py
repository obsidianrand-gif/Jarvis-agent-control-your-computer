"""Compatibility facade for the core agent loop.

New code can use :class:`jarvis.core.agent.AgentLoop` directly. This facade keeps the
original Orchestrator API used by the control plane and earlier integrations.
"""

from __future__ import annotations

import inspect
import uuid
from typing import Any

from jarvis.config import Settings, get_authenticator
from jarvis.core.agent import AgentConfig, AgentLoop
from jarvis.core.audit import AuditLog
from jarvis.core.kill_switch import KillSwitch
from jarvis.core.mcp_bus import MCPBus
from jarvis.core.model_router import ModelRouter
from jarvis.core.models import ActionPlan, AgentOutcome
from jarvis.core.planner import CloudPlanner, OllamaPlanner, PlannerUnavailable
from jarvis.core.policy import PolicyGate

ExecutionOutcome = AgentOutcome
_DEFAULT_PLANNER = object()


class Orchestrator:
    def __init__(
        self,
        *,
        audit: AuditLog,
        kill_switch: KillSwitch,
        bus: MCPBus,
        settings: Settings | None = None,
        planner: Any = _DEFAULT_PLANNER,
        authenticator: Any = None,
        events: Any = None,
        config: AgentConfig | None = None,
    ) -> None:
        self.audit = audit
        self.kill_switch = kill_switch
        self.bus = bus
        self.settings = settings or Settings()
        self.gate = PolicyGate(
            kill_switch_engaged=kill_switch.is_engaged(),
            authenticator=(
                get_authenticator(self.settings) if authenticator is None else authenticator
            ),
        )
        if planner is _DEFAULT_PLANNER:
            local_planner = OllamaPlanner(self.settings)
            cloud_planner = CloudPlanner(self.settings) if self.settings.cloud_enabled else None
            self.planner = ModelRouter(
                self.settings,
                local_planner=local_planner,
                cloud_planner=cloud_planner,
            )
        else:
            self.planner = planner
        self.agent = AgentLoop(
            bus=bus,
            planner=self.planner,
            gate=self.gate,
            audit=audit,
            kill_switch=kill_switch,
            events=events,
            config=config,
            settings=self.settings,
        )

    @property
    def pending_confirmations(self) -> list[dict[str, Any]]:
        return self.agent.pending_confirmations

    def build_plan(self, utterance: str, *, session_id: str) -> ActionPlan:
        """Build a plan with a synchronous planner adapter.

        Async planners should be awaited through ``handle_utterance``; this method
        fails explicitly rather than returning an unawaited coroutine.
        """
        if self.planner is None:
            raise PlannerUnavailable("No planner is configured")
        if hasattr(self.planner, "plan"):
            result = self.planner.plan({"text": utterance}, session_id=session_id)
        elif callable(self.planner):
            result = self.planner({"text": utterance}, session_id=session_id)
        else:
            raise TypeError("planner must be callable or expose plan()")
        if inspect.isawaitable(result):
            if inspect.iscoroutine(result):
                result.close()
            raise PlannerUnavailable("Use handle_utterance() for an async planner")
        if isinstance(result, ActionPlan):
            return result
        raise TypeError("synchronous planner returned an unsupported plan")

    async def handle_utterance(
        self,
        utterance: str,
        *,
        session_id: str | None = None,
        context: dict[str, Any] | None = None,
    ) -> AgentOutcome:
        sid = session_id or uuid.uuid4().hex
        return await self.agent.run({"text": utterance, "context": context or {}}, session_id=sid)

    async def execute_plan(
        self,
        plan: ActionPlan,
        *,
        start_index: int = 0,
        prior_results: list[Any] | None = None,
        confirmation_id: str | None = None,
    ) -> AgentOutcome:
        return await self.agent.execute_plan(
            plan,
            start_index=start_index,
            prior_results=prior_results,
            confirmation_id=confirmation_id,
        )

    async def approve_confirmation(
        self,
        confirmation_id: str,
        *,
        confirmed: bool = True,
        auth_method: Any = None,
        credential: str | None = None,
    ) -> bool:
        return await self.agent.approve_confirmation(
            confirmation_id,
            confirmed=confirmed,
            auth_method=auth_method,
            credential=credential,
        )

    async def resume_confirmation(
        self,
        confirmation_id: str,
        *,
        confirmed: bool = True,
        auth_method: Any = None,
        credential: str | None = None,
    ) -> AgentOutcome | None:
        return await self.agent.resume_confirmation(
            confirmation_id,
            confirmed=confirmed,
            auth_method=auth_method,
            credential=credential,
        )

    def close(self) -> None:
        self.agent.close()
