"""Privacy-first model routing with deterministic local fallback.

Routing is a policy decision, not a model's suggestion.  Private observations
never leave the host, simple commands use the fast local model, and complex
requests use a cloud model only when both consent and connectivity are present.
"""

from __future__ import annotations

import inspect
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from typing import Any

from jarvis.config import Settings
from jarvis.core.planner import CloudPlanner, OllamaPlanner, PlannerUnavailable, call_planner
from jarvis.core.privacy import contains_private_data, explicit_cloud_consent


@dataclass(frozen=True)
class ModelRoute:
    """The selected provider/model and the reason for that decision."""

    provider: str
    model: str
    reason: str
    local_only: bool = True
    consent_required: bool = False

    @property
    def is_cloud(self) -> bool:
        return self.provider == "cloud"

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "model": self.model,
            "reason": self.reason,
            "local_only": self.local_only,
            "consent_required": self.consent_required,
        }


_SIMPLE_COMMAND = re.compile(
    r"^(?:ping|status|time|date|battery|volume|set|get|read|list|turn|switch|scene|"
    r"light|climate|play|pause|stop|notify|remind|open|close|what time|what's the time)\b",
    re.I,
)
_COMPLEX_REASONING = re.compile(
    r"\b(?:explain|analyze|analyse|compare|derive|prove|design|architect|strategize|"
    r"summarize|summarise|draft|rewrite|why|how does|calculate|debug|plan a)\b",
    re.I,
)


def is_simple_command(text: str) -> bool:
    """Conservative heuristic for short, tool-oriented commands."""
    value = text.strip()
    if not value or len(value) > 180:
        return False
    words = value.split()
    if len(words) > 18:
        return False
    # Natural-language reasoning requests stay complex even when short.
    if _COMPLEX_REASONING.search(value) and not _SIMPLE_COMMAND.match(value):
        return False
    if _SIMPLE_COMMAND.match(value):
        return True
    # Short greetings and unambiguous commands are cheap local requests.  Longer
    # or uncertain text uses the reasoning path instead.
    return len(words) <= 8 and not _COMPLEX_REASONING.search(value)


class ModelRouter:
    """Select and invoke local or explicitly consented cloud planners.

    ``online`` may be a boolean or a synchronous/asynchronous callable.  A
    connectivity probe failure is treated as offline.  The default is no probe;
    cloud request failures still trigger the local fallback in ``plan``.
    """

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        local_planner: Any = None,
        cloud_planner: Any = None,
        fast_model: str | None = None,
        reasoning_model: str | None = None,
        cloud_model: str | None = None,
        online: bool | Callable[[], Any] | None = None,
    ) -> None:
        self.settings = settings or Settings()
        self.local_planner = local_planner
        self.cloud_planner = cloud_planner
        self.fast_model = fast_model or self.settings.ollama_fast_model
        self.reasoning_model = reasoning_model or self.settings.ollama_reasoning_model
        self.cloud_model = cloud_model or self.settings.cloud_model
        self.online = True if online is None else online
        self.last_route: ModelRoute | None = None
        self.last_fallback: str | None = None

    @staticmethod
    def _observation_text(observation: Mapping[str, Any] | str) -> str:
        if isinstance(observation, str):
            return observation
        return str(observation.get("text") or observation.get("utterance") or "")

    def route(
        self,
        observation: Mapping[str, Any] | str,
        *,
        private: bool | None = None,
        complexity: str | None = None,
        consent: bool | None = None,
        online: bool | None = None,
        force_local: bool = False,
    ) -> ModelRoute:
        """Return a route without performing any network request.

        ``private=True``, ``force_local=True``, or a private-data classifier hit
        always wins over cloud consent.  ``complexity`` may be ``simple`` or
        ``complex`` for callers that have a more accurate classifier.
        """
        if isinstance(observation, Mapping):
            text = self._observation_text(observation)
            detected_private = contains_private_data(observation)
            inferred_consent = explicit_cloud_consent(observation, consent)
        else:
            text = observation
            detected_private = contains_private_data(observation)
            inferred_consent = consent
        is_private = detected_private if private is None else private or detected_private
        normalized_complexity = (complexity or "").strip().lower()
        simple = normalized_complexity == "simple" or (
            not normalized_complexity and is_simple_command(text)
        )
        connected = self._sync_online(online)
        cloud_configured = bool(
            self.settings.cloud_enabled
            and self.settings.cloud_provider
            and (self.cloud_model or self.settings.cloud_model)
        )
        privacy_mode = bool(getattr(self.settings, "privacy_mode", False))
        if is_private or force_local:
            model = self.fast_model if simple else self.reasoning_model
            return ModelRoute("ollama", model, "private_data_local_only")
        if privacy_mode:
            model = self.fast_model if simple else self.reasoning_model
            return ModelRoute("ollama", model, "privacy_mode_local_only")
        if simple:
            return ModelRoute("ollama", self.fast_model, "simple_command_local_fast")
        if not connected:
            return ModelRoute("ollama", self.reasoning_model, "offline_local_fallback")
        if cloud_configured and inferred_consent is True:
            return ModelRoute(
                "cloud",
                self.cloud_model or self.settings.cloud_model or "",
                "complex_reasoning_explicit_consent",
                local_only=False,
                consent_required=True,
            )
        reason = "cloud_consent_required" if cloud_configured else "cloud_not_configured"
        return ModelRoute("ollama", self.reasoning_model, reason)

    async def route_async(self, observation: Mapping[str, Any] | str, **kwargs: Any) -> ModelRoute:
        """Async variant that awaits an injected connectivity probe."""
        online = kwargs.pop("online", None)
        connected = await self._async_online(online)
        return self.route(observation, online=connected, **kwargs)

    def route_text(self, text: str, **kwargs: Any) -> ModelRoute:
        return self.route(text, **kwargs)

    # A descriptive alias for callers that prefer select_model terminology.
    select_model = route

    def _sync_online(self, supplied: bool | Callable[[], Any] | None) -> bool:
        value = self.online if supplied is None else supplied
        if isinstance(value, bool):
            return value
        if callable(value):
            if inspect.iscoroutinefunction(value):
                return False
            try:
                result = value()
            except Exception:
                return False
            # An asynchronous probe cannot be awaited by this synchronous method;
            # fail closed to local routing.  ``plan`` resolves it asynchronously.
            if inspect.isawaitable(result):
                if inspect.iscoroutine(result):
                    result.close()
                return False
            return bool(result)
        return bool(value)

    async def _async_online(self, supplied: bool | Callable[[], Any] | None) -> bool:
        value = self.online if supplied is None else supplied
        if callable(value):
            try:
                result = value()
                if inspect.isawaitable(result):
                    result = await result
                return bool(result)
            except Exception:
                return False
        return bool(value)

    @staticmethod
    async def _invoke_planner(
        planner: Any,
        observation: Mapping[str, Any],
        *,
        session_id: str,
        model: str | None = None,
        consent: bool = False,
    ) -> Any:
        """Invoke sync/async planners while passing only supported options."""
        if callable(getattr(type(planner), "plan", None)):
            target = planner.plan
        elif callable(planner):
            target = planner
        elif callable(getattr(planner, "plan", None)):
            target = planner.plan
        else:
            raise PlannerUnavailable("planner must be callable or expose plan()")
        try:
            parameters = inspect.signature(target).parameters

            def accepts(name: str) -> bool:
                return name in parameters or any(
                    parameter.kind == inspect.Parameter.VAR_KEYWORD
                    for parameter in parameters.values()
                )

        except (TypeError, ValueError):

            def accepts(name: str) -> bool:
                del name
                return True

        kwargs: dict[str, Any] = {}
        if accepts("session_id"):
            kwargs["session_id"] = session_id
        if model is not None and accepts("model"):
            kwargs["model"] = model
        if accepts("consent"):
            kwargs["consent"] = consent

        async def invoke(obs: Mapping[str, Any], *, session_id: str) -> Any:
            del session_id
            result = target(obs, **kwargs)
            if inspect.isawaitable(result):
                result = await result
            return result

        return await call_planner(invoke, observation, session_id=session_id)

    async def plan(
        self,
        observation: Mapping[str, Any],
        *,
        session_id: str,
        consent: bool | None = None,
        online: bool | Callable[[], Any] | None = None,
    ) -> Any:
        """Route and execute a plan, falling back locally on cloud failure."""
        connected = await self._async_online(online)
        supplied_consent = explicit_cloud_consent(observation, consent)
        decision = self.route(observation, consent=supplied_consent, online=connected)
        self.last_route = decision
        self.last_fallback = None
        if decision.is_cloud:
            try:
                cloud = self.cloud_planner
                if cloud is None:
                    cloud = CloudPlanner(self.settings)
                result = await self._invoke_planner(
                    cloud,
                    observation,
                    session_id=session_id,
                    model=decision.model,
                    consent=True,
                )
                return result
            except Exception as exc:
                # Never retry private data in cloud.  This branch is only reached
                # after route() has established that the observation is public.
                self.last_fallback = type(exc).__name__
                decision = replace(
                    decision,
                    provider="ollama",
                    model=self.reasoning_model,
                    reason="cloud_failure_local_fallback",
                    local_only=True,
                    consent_required=False,
                )
                self.last_route = decision
        local = self.local_planner
        if local is None:
            local = OllamaPlanner(self.settings)
        return await self._invoke_planner(
            local,
            observation,
            session_id=session_id,
            model=decision.model,
        )

    async def plan_text(
        self,
        text: str,
        *,
        session_id: str,
        consent: bool | None = None,
        online: bool | Callable[[], Any] | None = None,
    ) -> Any:
        return await self.plan(
            {"text": text},
            session_id=session_id,
            consent=consent,
            online=online,
        )


__all__ = ["ModelRoute", "ModelRouter", "is_simple_command"]
