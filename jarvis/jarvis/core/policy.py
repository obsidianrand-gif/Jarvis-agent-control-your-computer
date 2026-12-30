"""Deny-by-default Policy & Consent Gate.

Risk declarations belong to the operator/tool registry, not to the planner. A planner
can request a higher risk but can never lower a tool's declared risk. LOW tools execute
automatically, MEDIUM tools require explicit confirmation, and HIGH tools require both
explicit confirmation and server-side PIN/biometric verification.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass

from jarvis.core.auth import Authenticator
from jarvis.core.models import (
    ActionStep,
    AuthMethod,
    ConfirmationRequest,
    Decision,
    PolicyDecision,
    RiskLevel,
    ToolPolicy,
)

# Baseline operator declarations. Applications can add or replace declarations with
# PolicyGate.declare_tool(); unknown tools are always denied.
DEFAULT_TOOL_RISK: dict[str, RiskLevel] = {
    "system.ping": RiskLevel.LOW,
    "system.policy_status": RiskLevel.LOW,
    "system.get_time": RiskLevel.LOW,
    "system.time": RiskLevel.LOW,
    "system.get_battery": RiskLevel.LOW,
    "system.battery": RiskLevel.LOW,
    "system.get_volume": RiskLevel.LOW,
    "system.volume": RiskLevel.LOW,
    "system.set_volume": RiskLevel.MEDIUM,
    "files.read_text": RiskLevel.HIGH,
    "files.write_text": RiskLevel.HIGH,
    "files.list_files": RiskLevel.HIGH,
    "home_assistant.light_turn_off": RiskLevel.LOW,
    "home_assistant.light_turn_on": RiskLevel.LOW,
    "home_assistant.switch_turn_off": RiskLevel.MEDIUM,
    "home_assistant.switch_turn_on": RiskLevel.MEDIUM,
    "home_assistant.climate_set_temperature": RiskLevel.MEDIUM,
    "home_assistant.climate_set_hvac_mode": RiskLevel.MEDIUM,
    "home_assistant.get_entity_state": RiskLevel.LOW,
    "home_assistant.scene_apply": RiskLevel.MEDIUM,
    "jarvis.notification_hub.notify_send": RiskLevel.MEDIUM,
    "jarvis.notification_hub.notify": RiskLevel.MEDIUM,
    "jarvis.notification_hub.notify_inbox": RiskLevel.LOW,
    "jarvis.notification_hub.notify_acknowledge": RiskLevel.MEDIUM,
    "jarvis.notification_hub.notify_schedule": RiskLevel.MEDIUM,
    "jarvis.notification_hub.notify_cancel": RiskLevel.MEDIUM,
    "jarvis.notification_hub.notify_status": RiskLevel.LOW,
    "jarvis.notification_hub.channels_list": RiskLevel.LOW,
    "jarvis.notification_hub.templates_list": RiskLevel.LOW,
    # Windows companion tools are declared here so a remote device cannot invent a
    # lower-risk tool reference. The device transport is not a policy authority.
    "windows_agent.launch_app": RiskLevel.MEDIUM,
    "windows_agent.close_app": RiskLevel.MEDIUM,
    "windows_agent.focus_window": RiskLevel.MEDIUM,
    "windows_agent.send_hotkey": RiskLevel.MEDIUM,
    "windows_agent.type_text": RiskLevel.HIGH,
    "windows_agent.clipboard_read": RiskLevel.HIGH,
    "windows_agent.clipboard_write": RiskLevel.MEDIUM,
    "windows_agent.file_read": RiskLevel.HIGH,
    "windows_agent.file_write": RiskLevel.HIGH,
    "windows_agent.file_delete": RiskLevel.HIGH,
    "windows_agent.file_list": RiskLevel.HIGH,
    "windows_agent.screenshot": RiskLevel.MEDIUM,
    "windows_agent.ocr": RiskLevel.HIGH,
    "windows_agent.set_volume": RiskLevel.MEDIUM,
    "windows_agent.set_brightness": RiskLevel.MEDIUM,
    "windows_agent.set_sleep_state": RiskLevel.HIGH,
    "windows_agent.lock_workstation": RiskLevel.HIGH,
    "windows_agent.run_command": RiskLevel.HIGH,
    "windows_agent.run_powershell": RiskLevel.HIGH,
    "android.launch_intent": RiskLevel.MEDIUM,
    "android.tasker_dispatch": RiskLevel.MEDIUM,
    "openapi_bridge.request": RiskLevel.HIGH,
    "openapi_bridge.list_operations": RiskLevel.LOW,
}

_RISK_RANK = {RiskLevel.LOW: 0, RiskLevel.MEDIUM: 1, RiskLevel.HIGH: 2}


@dataclass
class ConfirmationGrant:
    """Internal, single-invocation grant; never serialize credentials in this object."""

    confirmation_id: str
    tool_ref: str
    arguments_digest: str
    expires_at: float
    risk: RiskLevel | None = None
    explicit_confirmation: bool = True
    auth_method: AuthMethod | None = None
    auth_verified: bool = False


def classify_risk(
    tool_ref: str,
    arguments: dict[str, object],
    tool_risks: Mapping[str, RiskLevel] | None = None,
) -> RiskLevel:
    """Classify using declared policy plus conservative argument escalation."""
    declarations = DEFAULT_TOOL_RISK if tool_risks is None else tool_risks
    baseline = declarations.get(tool_ref)
    if isinstance(baseline, ToolPolicy):
        baseline = baseline.risk
    if baseline is None:
        return RiskLevel.HIGH
    baseline = RiskLevel(baseline)

    risk = baseline
    if arguments.get("scope") == "all" or arguments.get("all") is True:
        risk = RiskLevel.HIGH
    if arguments.get("irreversible") is True:
        risk = RiskLevel.HIGH
    if tool_ref == "jarvis.notification_hub.notify_inbox" and arguments.get("include_body") is True:
        # Redacted timeline reads are LOW; revealing persisted message content is
        # private and therefore requires the same explicit confirmation as sends.
        if risk != RiskLevel.HIGH:
            risk = RiskLevel.MEDIUM
    if (
        "recipient" in arguments
        and arguments["recipient"] not in ("self", None)
        and not tool_ref.startswith("jarvis.notification_hub.")
    ):
        risk = RiskLevel.HIGH
    return risk


def effective_risk(
    step: ActionStep, tool_risks: Mapping[str, RiskLevel] | None = None
) -> RiskLevel:
    """Return the highest applicable risk; overrides can escalate, never downgrade."""
    baseline = classify_risk(step.tool_ref, step.arguments, tool_risks)
    if step.risk_override is None:
        return baseline
    override = RiskLevel(step.risk_override)
    return override if _RISK_RANK[override] > _RISK_RANK[baseline] else baseline


def required_auth_for(risk: RiskLevel) -> AuthMethod:
    if risk == RiskLevel.HIGH:
        return AuthMethod.PIN_OR_BIOMETRIC
    if risk == RiskLevel.MEDIUM:
        return AuthMethod.CONFIRM
    return AuthMethod.NONE


class PolicyGate:
    """Evaluate tools and manage short-lived, single-invocation consent grants."""

    def __init__(
        self,
        *,
        kill_switch_engaged: bool = False,
        tool_policies: Mapping[str, RiskLevel | ToolPolicy] | None = None,
        tool_risks: Mapping[str, RiskLevel | ToolPolicy] | None = None,
        authenticator: Authenticator | None = None,
    ) -> None:
        self.kill_switch_engaged = kill_switch_engaged
        self._tool_risks = dict(DEFAULT_TOOL_RISK)
        declarations = dict(tool_policies or {})
        declarations.update(tool_risks or {})
        if declarations:
            for tool_ref, declaration in declarations.items():
                self.declare_tool(
                    tool_ref,
                    declaration.risk if isinstance(declaration, ToolPolicy) else declaration,
                    declaration.description if isinstance(declaration, ToolPolicy) else "",
                )
        self.authenticator = authenticator
        self._grants: dict[str, ConfirmationGrant] = {}

    @property
    def tool_risks(self) -> dict[str, RiskLevel]:
        return dict(self._tool_risks)

    def declare_tool(
        self, tool_ref: str, risk: RiskLevel | str, description: str = ""
    ) -> ToolPolicy:
        """Register or replace an operator-declared tool risk."""
        if not tool_ref or any(char.isspace() for char in tool_ref):
            raise ValueError("tool_ref must be a non-empty canonical reference")
        declared_risk = RiskLevel(risk)
        self._tool_risks[tool_ref] = declared_risk
        return ToolPolicy(tool_ref=tool_ref, risk=declared_risk, description=description)

    # Alias useful to MCP registry integrations.
    register_tool = declare_tool

    def is_declared(self, tool_ref: str) -> bool:
        return tool_ref in self._tool_risks

    def _risk(self, step: ActionStep) -> RiskLevel:
        return effective_risk(step, self._tool_risks)

    def register_confirmation(self, grant: ConfirmationGrant) -> None:
        if grant.tool_ref not in self._tool_risks:
            raise PermissionError(f"cannot authorize undeclared tool: {grant.tool_ref}")
        self._grants[grant.confirmation_id] = grant

    def revoke_confirmation(self, confirmation_id: str) -> None:
        self._grants.pop(confirmation_id, None)

    def request_confirmation(
        self,
        step: ActionStep,
        *,
        arguments_digest: str,
        now: float | None = None,
        timeout_seconds: float = 120,
    ) -> ConfirmationRequest:
        """Create a pending request without granting execution permission."""
        risk = self._risk(step)
        if risk == RiskLevel.LOW:
            raise ValueError("LOW-risk tools do not require confirmation")
        if step.tool_ref not in self._tool_risks:
            raise PermissionError(f"unclassified tool denied: {step.tool_ref}")
        current = time.time() if now is None else now
        confirmation_id = uuid.uuid4().hex
        expires_at = current + max(1.0, timeout_seconds)
        self._grants[confirmation_id] = ConfirmationGrant(
            confirmation_id=confirmation_id,
            tool_ref=step.tool_ref,
            arguments_digest=arguments_digest,
            expires_at=expires_at,
            risk=risk,
            explicit_confirmation=False,
        )
        return ConfirmationRequest(
            confirmation_id=confirmation_id,
            tool_ref=step.tool_ref,
            risk=risk,
            arguments_digest=arguments_digest,
            required_auth=required_auth_for(risk),
            expires_at=expires_at,
            prompt=(
                f"Confirm {step.tool_ref} ({risk.value} risk)"
                + (" with a verified PIN or biometric proof." if risk == RiskLevel.HIGH else ".")
            ),
        )

    async def verify_credential(self, method: AuthMethod, credential: str) -> bool:
        """Verify through the configured server-side authenticator, fail closed."""
        if self.authenticator is None or not credential:
            return False
        try:
            return bool(await self.authenticator.verify(method, credential))
        except Exception:
            # Authentication failures must not become execution permission.
            return False

    def evaluate(
        self,
        step: ActionStep,
        *,
        arguments_digest: str | None = None,
        confirmation_id: str | None = None,
        now: float | None = None,
    ) -> PolicyDecision:
        """Evaluate one step without dispatching it.

        A grant is consumed only after all required consent and strong authentication
        checks pass. Thus a timeout/retry within one approved invocation does not need
        a second approval, while a later invocation requires a new grant.
        """
        from jarvis.core.audit import arguments_digest as make_digest

        digest = arguments_digest or make_digest(step.arguments)
        risk = self._risk(step)
        if self.kill_switch_engaged:
            return PolicyDecision(
                decision=Decision.DENY,
                risk=risk,
                reason="Global kill switch engaged",
                tool_ref=step.tool_ref,
                required_auth=required_auth_for(risk),
            )

        if step.tool_ref not in self._tool_risks:
            return PolicyDecision(
                decision=Decision.DENY,
                risk=RiskLevel.HIGH,
                reason=f"Unclassified tool denied by default: {step.tool_ref}",
                tool_ref=step.tool_ref,
                required_auth=AuthMethod.PIN_OR_BIOMETRIC,
            )

        required_auth = required_auth_for(risk)
        if risk == RiskLevel.LOW:
            return PolicyDecision(
                decision=Decision.ALLOW,
                risk=risk,
                reason="LOW risk auto-approved",
                tool_ref=step.tool_ref,
            )

        current = time.time() if now is None else now
        key = confirmation_id or ""
        grant = self._grants.get(key)
        if grant is not None and grant.expires_at < current:
            self._grants.pop(key, None)
            grant = None
        if (
            grant is None
            or grant.tool_ref != step.tool_ref
            or grant.arguments_digest != digest
            or (grant.risk is not None and grant.risk != risk)
        ):
            return PolicyDecision(
                decision=Decision.CONFIRM_REQUIRED,
                risk=risk,
                reason=f"{risk.value} risk requires explicit confirmation",
                tool_ref=step.tool_ref,
                confirmation_id=key or None,
                required_auth=required_auth,
            )

        if not grant.explicit_confirmation:
            return PolicyDecision(
                decision=Decision.CONFIRM_REQUIRED,
                risk=risk,
                reason="Explicit user confirmation is still required",
                tool_ref=step.tool_ref,
                confirmation_id=grant.confirmation_id,
                required_auth=required_auth,
            )

        if risk == RiskLevel.HIGH and (
            not grant.auth_verified
            or grant.auth_method not in (AuthMethod.PIN, AuthMethod.BIOMETRIC)
        ):
            return PolicyDecision(
                decision=Decision.CONFIRM_REQUIRED,
                risk=risk,
                reason="HIGH risk requires verified PIN or biometric proof",
                tool_ref=step.tool_ref,
                confirmation_id=grant.confirmation_id,
                required_auth=required_auth,
            )

        # Consume exactly once. MEDIUM needs explicit confirmation only; HIGH has
        # already passed both the explicit and strong-authentication checks.
        self._grants.pop(key, None)
        return PolicyDecision(
            decision=Decision.ALLOW,
            risk=risk,
            reason=(
                "Explicit confirmation and PIN/biometric verification granted"
                if risk == RiskLevel.HIGH
                else "Explicit confirmation granted"
            ),
            tool_ref=step.tool_ref,
            confirmation_id=grant.confirmation_id,
            required_auth=required_auth,
        )
