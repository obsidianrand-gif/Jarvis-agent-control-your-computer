"""Planner contract and local Ollama structured-output implementation."""

from __future__ import annotations

import inspect
import json
import os
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any, Protocol
from urllib.parse import urlsplit

from jsonschema import validate

from jarvis.config import Settings
from jarvis.core.audit import redact
from jarvis.core.models import ActionPlan, ActionStep
from jarvis.core.net import tls_verify
from jarvis.core.policy import DEFAULT_TOOL_RISK
from jarvis.core.privacy import contains_private_data
from jarvis.core.vault import default_vault, vault_value


class PlannerUnavailable(RuntimeError):
    """The local planner could not produce a validated plan."""


class Planner(Protocol):
    async def plan(self, observation: Mapping[str, Any], *, session_id: str) -> ActionPlan:
        """Return a typed plan; never return executable code or credentials."""


ACTION_PLAN_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["steps"],
    "properties": {
        "steps": {
            "type": "array",
            "maxItems": 32,
            "items": {
                "type": "object",
                "required": ["tool_ref"],
                "properties": {
                    "tool_ref": {"type": "string", "minLength": 1},
                    "arguments": {"type": "object"},
                    "rationale": {"type": "string"},
                    "depends_on": {
                        "type": "array",
                        "items": {"type": "integer", "minimum": 1},
                        "uniqueItems": True,
                    },
                    "idempotency_key": {"type": "string"},
                },
                "additionalProperties": False,
            },
        }
    },
    "additionalProperties": False,
}


def action_plan_from_dict(
    value: Mapping[str, Any], *, utterance: str, session_id: str
) -> ActionPlan:
    """Validate planner JSON into typed steps without accepting risk overrides."""
    validate(instance=value, schema=ACTION_PLAN_SCHEMA)
    steps: list[ActionStep] = []
    for index, raw_step in enumerate(value["steps"], start=1):
        tool_ref = raw_step["tool_ref"]
        if not tool_ref.strip() or any(char.isspace() for char in tool_ref):
            raise ValueError(f"invalid tool_ref at step {index}")
        depends_on = tuple(raw_step.get("depends_on", ()))
        if any(dependency >= index for dependency in depends_on):
            raise ValueError(f"step {index} has a forward or self dependency")
        steps.append(
            ActionStep(
                tool_ref=tool_ref,
                arguments=dict(raw_step.get("arguments", {})),
                rationale=str(raw_step.get("rationale", "")),
                depends_on=depends_on,
                idempotency_key=raw_step.get("idempotency_key"),
            )
        )
    return ActionPlan(utterance=utterance, session_id=session_id, steps=tuple(steps))


class StaticPlanner:
    """Deterministic planner useful for tests and explicit operator-supplied plans."""

    def __init__(self, plan: ActionPlan | Mapping[str, Any] | Sequence[ActionStep]) -> None:
        self._plan = plan

    async def plan(self, observation: Mapping[str, Any], *, session_id: str) -> ActionPlan:
        del observation
        if isinstance(self._plan, ActionPlan):
            return replace(self._plan, session_id=session_id)
        if isinstance(self._plan, Mapping):
            raw = dict(self._plan)
            utterance = str(raw.pop("utterance", ""))
            return action_plan_from_dict(raw, utterance=utterance, session_id=session_id)
        raw_steps = list(self._plan)
        if raw_steps and all(isinstance(step, Mapping) for step in raw_steps):
            return action_plan_from_dict({"steps": raw_steps}, utterance="", session_id=session_id)
        return ActionPlan(utterance="", session_id=session_id, steps=tuple(raw_steps))


def _planner_prompt(
    observation: Mapping[str, Any], tool_catalog: Mapping[str, str]
) -> dict[str, Any]:
    utterance = str(observation.get("text") or observation.get("utterance") or "")
    context = redact(dict(observation.get("context") or {}))
    return {
        "task": "Create a typed JARVIS action plan. Return JSON only.",
        "utterance": utterance,
        "context": context,
        "declared_tools": dict(tool_catalog),
        "rules": [
            "Use only declared MCP tool references.",
            "Do not emit executable code or credentials.",
            "Use depends_on for ordered steps; never request risk overrides.",
        ],
    }


class OllamaPlanner:
    """Call the configured local Ollama model with a strict JSON schema.

    The model receives only redacted observation context and declared tool names. Its
    output is validated before it becomes an ActionPlan; unknown tools are still
    denied again by the PolicyGate at execution time.
    """

    def __init__(
        self,
        settings: Settings,
        *,
        client: Any = None,
        tool_catalog: Mapping[str, str] | None = None,
        model: str | None = None,
    ) -> None:
        self.settings = settings
        self.model = model
        self._client = client
        self._tool_catalog = dict(
            {ref: risk.value for ref, risk in DEFAULT_TOOL_RISK.items()}
            if tool_catalog is None
            else tool_catalog
        )

    def _client_instance(self) -> Any:
        if self._client is None:
            try:
                from ollama import AsyncClient
            except ImportError as exc:
                raise PlannerUnavailable("Ollama Python client is not installed") from exc
            self._client = AsyncClient(host=self.settings.ollama_base_url)
        return self._client

    @staticmethod
    def _response_text(response: Any) -> str:
        if isinstance(response, Mapping):
            message = response.get("message", {})
            if isinstance(message, Mapping):
                return str(message.get("content", ""))
            return str(response.get("content", ""))
        message = getattr(response, "message", None)
        if message is not None:
            return str(getattr(message, "content", ""))
        return str(getattr(response, "content", ""))

    async def plan(
        self,
        observation: Mapping[str, Any],
        *,
        session_id: str,
        model: str | None = None,
    ) -> ActionPlan:
        utterance = str(observation.get("text") or observation.get("utterance") or "")
        prompt = _planner_prompt(observation, self._tool_catalog)
        try:
            response = await self._client_instance().chat(
                model=model or self.model or self.settings.ollama_model,
                messages=[
                    {
                        "role": "system",
                        "content": (
                            "You are JARVIS's local structured planner. "
                            "Return only JSON matching the supplied schema."
                        ),
                    },
                    {"role": "user", "content": json.dumps(prompt, default=str)},
                ],
                format=ACTION_PLAN_SCHEMA,
            )
            raw = self._response_text(response)
            value = json.loads(raw)
            if not isinstance(value, Mapping):
                raise ValueError("planner response is not an object")
            return action_plan_from_dict(value, utterance=utterance, session_id=session_id)
        except PlannerUnavailable:
            raise
        except Exception as exc:
            raise PlannerUnavailable(f"local Ollama planning failed: {type(exc).__name__}") from exc


class CloudPlanner:
    """Optional OpenAI-compatible or Anthropic structured planner.

    Cloud is an explicit opt-in.  Private observations and calls without consent
    are rejected before any HTTP client is created.  Network failures are reported
    as ``PlannerUnavailable`` so ``ModelRouter`` can use its local fallback.
    """

    def __init__(
        self,
        settings: Settings,
        *,
        client: Any = None,
        vault: Any = None,
        tool_catalog: Mapping[str, str] | None = None,
    ) -> None:
        self.settings = settings
        self._client = client
        self._vault = vault
        self._tool_catalog = dict(
            {ref: risk.value for ref, risk in DEFAULT_TOOL_RISK.items()}
            if tool_catalog is None
            else tool_catalog
        )

    def _api_key(self) -> str:
        if self.settings.cloud_api_key:
            return self.settings.cloud_api_key
        if self.settings.cloud_api_key_vault_key:
            vault = self._vault or default_vault(
                self.settings.vault_path, self.settings.vault_encryption_key
            )
            return vault_value(vault, self.settings.cloud_api_key_vault_key)
        # EnvironmentVault is an explicit local-development fallback.  No key is
        # accepted from observation text or planner output.
        key = os.getenv("JARVIS_CLOUD_API_KEY", "")
        if key:
            return key
        raise PlannerUnavailable("cloud API key is not configured")

    def _endpoint(self) -> tuple[str, str]:
        provider = (self.settings.cloud_provider or "").lower()
        if provider in {"openai", "openai_compatible", "openai-compatible"}:
            endpoint = self.settings.cloud_base_url or "https://api.openai.com/v1/chat/completions"
            kind = "openai"
        elif provider == "anthropic":
            endpoint = self.settings.cloud_base_url or "https://api.anthropic.com/v1/messages"
            kind = "anthropic"
        else:
            raise PlannerUnavailable("cloud_provider must be openai or anthropic")
        parsed = urlsplit(endpoint)
        domains = self.settings.cloud_allowed_domains or ((parsed.hostname or "").lower(),)
        # DomainPolicy is imported lazily to keep the planner usable on its own.
        from jarvis.core.mcp_client import DomainPolicy

        DomainPolicy.validate(
            endpoint,
            domains,
            allow_insecure_local=self.settings.allow_insecure_local,
        )
        return endpoint, kind

    @staticmethod
    def _response_text(payload: Any) -> str:
        if isinstance(payload, str):
            return payload
        if not isinstance(payload, Mapping) and hasattr(payload, "choices"):
            payload = {"choices": payload.choices, "content": getattr(payload, "content", "")}
        if isinstance(payload, Mapping):
            choices = payload.get("choices")
            if isinstance(choices, list) and choices and isinstance(choices[0], Mapping):
                message = choices[0].get("message", {})
                if isinstance(message, Mapping):
                    return str(message.get("content", ""))
                return str(choices[0].get("text", ""))
            if isinstance(choices, list) and choices:
                choice = choices[0]
                if not isinstance(choice, Mapping):
                    message = getattr(choice, "message", None)
                    if message is not None:
                        return str(getattr(message, "content", ""))
                    return str(getattr(choice, "text", ""))
            content = payload.get("content")
            if isinstance(content, str):
                return content
            if isinstance(content, list):
                return "".join(
                    str(item.get("text", "")) if isinstance(item, Mapping) else str(item)
                    for item in content
                )
            message = payload.get("message")
            if isinstance(message, Mapping):
                return str(message.get("content", ""))
        return str(getattr(payload, "content", ""))

    async def _post(self, endpoint: str, kind: str, body: dict[str, Any]) -> Any:
        api_key = self._api_key()
        if kind == "anthropic":
            headers = {
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            }
        else:
            headers = {"Authorization": f"Bearer {api_key}", "content-type": "application/json"}
        if self._client is not None:
            response = self._client.post(endpoint, json=body, headers=headers)
            if inspect.isawaitable(response):
                response = await response
            if hasattr(response, "raise_for_status"):
                status_result = response.raise_for_status()
                if inspect.isawaitable(status_result):
                    await status_result
                response = response.json()
                if inspect.isawaitable(response):
                    response = await response
            return response
        import httpx

        async with httpx.AsyncClient(
            timeout=self.settings.cloud_timeout_seconds,
            trust_env=False,
            follow_redirects=False,
            verify=tls_verify(),
        ) as client:
            response = await client.post(endpoint, json=body, headers=headers)
            response.raise_for_status()
            return response.json()

    async def plan(
        self,
        observation: Mapping[str, Any],
        *,
        session_id: str,
        consent: bool = False,
        model: str | None = None,
    ) -> ActionPlan:
        if consent is not True:
            raise PlannerUnavailable("cloud planning requires explicit user consent")
        if contains_private_data(observation):
            raise PlannerUnavailable("private data must remain on the local model")
        if not self.settings.cloud_enabled:
            raise PlannerUnavailable("cloud planning is disabled")
        model_name = model or self.settings.cloud_model
        if not model_name:
            raise PlannerUnavailable("cloud_model is not configured")
        endpoint, kind = self._endpoint()
        prompt = _planner_prompt(observation, self._tool_catalog)
        user_content = json.dumps(prompt, default=str)
        if kind == "anthropic":
            body = {
                "model": model_name,
                "max_tokens": 2000,
                "temperature": 0,
                "system": "Return only JSON matching the supplied action-plan schema.",
                "messages": [{"role": "user", "content": user_content}],
            }
        else:
            body = {
                "model": model_name,
                "temperature": 0,
                "messages": [
                    {
                        "role": "system",
                        "content": "Return only JSON matching the supplied action-plan schema.",
                    },
                    {"role": "user", "content": user_content},
                ],
                "response_format": {
                    "type": "json_schema",
                    "json_schema": {
                        "name": "action_plan",
                        "schema": ACTION_PLAN_SCHEMA,
                        "strict": True,
                    },
                },
            }
        try:
            payload = await self._post(endpoint, kind, body)
            value = json.loads(self._response_text(payload))
            if not isinstance(value, Mapping):
                raise ValueError("cloud planner response is not an object")
            return action_plan_from_dict(
                value, utterance=str(observation.get("text", "")), session_id=session_id
            )
        except PlannerUnavailable:
            raise
        except Exception as exc:
            raise PlannerUnavailable(f"cloud planning failed: {type(exc).__name__}") from exc


async def call_planner(
    planner: Any, observation: Mapping[str, Any], *, session_id: str
) -> ActionPlan:
    """Invoke object or callable planners while supporting sync test doubles."""
    # Mock objects fabricate arbitrary attributes. Prefer an explicitly defined
    # plan() method on the class, otherwise use the callable itself.
    if callable(getattr(type(planner), "plan", None)):
        target = planner.plan
    elif callable(planner):
        target = planner
    elif callable(getattr(planner, "plan", None)):
        target = planner.plan
    else:
        raise PlannerUnavailable("planner must be callable or expose plan()")
    try:
        # Inspect the signature instead of catching a planner's internal TypeError
        # and accidentally invoking it a second time.
        try:
            parameters = inspect.signature(target).parameters
            accepts_session = "session_id" in parameters or any(
                parameter.kind == inspect.Parameter.VAR_KEYWORD for parameter in parameters.values()
            )
        except (TypeError, ValueError):
            accepts_session = True
        result = (
            target(observation, session_id=session_id) if accepts_session else target(observation)
        )
        if inspect.isawaitable(result):
            result = await result
        utterance = str(observation.get("text") or observation.get("utterance") or "")
        if isinstance(result, ActionPlan):
            return replace(result, session_id=session_id)
        if isinstance(result, Mapping):
            raw = dict(result)
            raw_utterance = str(raw.pop("utterance", utterance))
            return action_plan_from_dict(raw, utterance=raw_utterance, session_id=session_id)
        if isinstance(result, Sequence) and not isinstance(result, (str, bytes)):
            raw_steps = list(result)
            if raw_steps and all(isinstance(step, Mapping) for step in raw_steps):
                return action_plan_from_dict(
                    {"steps": raw_steps}, utterance=utterance, session_id=session_id
                )
            return ActionPlan(utterance=utterance, session_id=session_id, steps=tuple(raw_steps))
        raise TypeError("planner returned an unsupported plan value")
    except PlannerUnavailable:
        raise
    except Exception as exc:
        raise PlannerUnavailable(f"planner failed: {type(exc).__name__}") from exc
