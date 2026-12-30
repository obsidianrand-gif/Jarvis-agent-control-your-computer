"""Typed contracts shared by the agent loop, policy gate, MCP bus, and API."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any


class RiskLevel(StrEnum):
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"


class Decision(StrEnum):
    ALLOW = "ALLOW"
    # Kept for compatibility with older policy extensions. The built-in gate uses
    # CONFIRM_REQUIRED for MEDIUM risk as required by the current consent policy.
    ALLOW_WITH_NOTICE = "ALLOW_WITH_NOTICE"
    CONFIRM_REQUIRED = "CONFIRM_REQUIRED"
    DENY = "DENY"


class AuthMethod(StrEnum):
    NONE = "none"
    CONFIRM = "confirm"
    PIN = "pin"
    BIOMETRIC = "biometric"
    PIN_OR_BIOMETRIC = "pin_or_biometric"


class AgentPhase(StrEnum):
    PERCEIVE = "PERCEIVE"
    PLAN = "PLAN"
    SELECT_TOOLS = "SELECT_TOOLS"
    POLICY_CHECK = "POLICY_CHECK"
    EXECUTE = "EXECUTE"
    OBSERVE = "OBSERVE"
    RESPOND = "RESPOND"


@dataclass(frozen=True)
class ToolPolicy:
    """A tool's operator-declared risk classification."""

    tool_ref: str
    risk: RiskLevel
    description: str = ""


@dataclass(frozen=True)
class ActionStep:
    """One MCP tool invocation within an ordered ActionPlan."""

    tool_ref: str  # canonical "server_id.tool_name"
    arguments: dict[str, Any] = field(default_factory=dict)
    rationale: str = ""
    depends_on: tuple[int, ...] = ()  # 1-based step indices that must succeed first
    risk_override: RiskLevel | None = None
    timeout_seconds: float | None = None
    max_retries: int | None = None
    idempotency_key: str | None = None


@dataclass(frozen=True)
class ActionPlan:
    utterance: str
    session_id: str
    steps: tuple[ActionStep, ...]
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))


@dataclass(frozen=True)
class PolicyDecision:
    decision: Decision
    risk: RiskLevel
    reason: str
    tool_ref: str
    confirmation_id: str | None = None
    required_auth: AuthMethod = AuthMethod.NONE


@dataclass(frozen=True)
class ConfirmationRequest:
    """Public, credential-free metadata for a pending consent request."""

    confirmation_id: str
    tool_ref: str
    risk: RiskLevel
    arguments_digest: str
    required_auth: AuthMethod
    expires_at: float
    prompt: str

    @property
    def id(self) -> str:
        return self.confirmation_id

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.confirmation_id,
            "tool_ref": self.tool_ref,
            "risk": self.risk.value,
            "arguments_digest": self.arguments_digest,
            "required_auth": self.required_auth.value,
            "expires_at": self.expires_at,
            "prompt": self.prompt,
        }


@dataclass(frozen=True)
class ToolResult:
    tool_ref: str
    ok: bool
    status: str  # OK | DENIED | PENDING | TIMEOUT | DEVICE_OFFLINE | UNKNOWN | ERROR
    # MCP extensions also use INVALID_ARGUMENTS, CONNECTION_ERROR, RATE_LIMITED,
    # and AUTH_ERROR; callers should treat any non-OK status as failure.
    payload: dict[str, Any] = field(default_factory=dict)
    retryable: bool = False
    attempt: int = 1


@dataclass
class AgentOutcome:
    """Result of one agent run or confirmation resumption."""

    plan: ActionPlan
    results: list[ToolResult] = field(default_factory=list)
    pending_confirmation: str | None = None
    spoken_response: str = ""
    status: str = "COMPLETED"
    events: list[dict[str, Any]] = field(default_factory=list)
    steps_executed: int = 0

    @property
    def response(self) -> str:
        return self.spoken_response
