from __future__ import annotations

import time

from jarvis.core.audit import arguments_digest
from jarvis.core.models import ActionStep, AuthMethod, Decision, RiskLevel
from jarvis.core.policy import ConfirmationGrant, PolicyGate, classify_risk


def _grant(gate: PolicyGate, step: ActionStep, request_id: str, **kwargs) -> None:
    gate.register_confirmation(
        ConfirmationGrant(
            confirmation_id=request_id,
            tool_ref=step.tool_ref,
            arguments_digest=arguments_digest(step.arguments),
            expires_at=time.time() + 60,
            risk=gate._risk(step),
            **kwargs,
        )
    )


def test_low_risk_allows_and_unknown_tool_is_denied() -> None:
    gate = PolicyGate()
    low = ActionStep(tool_ref="system.ping")
    assert gate.evaluate(low, arguments_digest=arguments_digest({})).decision == Decision.ALLOW

    unknown = ActionStep(tool_ref="unknown.tool", risk_override=RiskLevel.LOW)
    decision = gate.evaluate(unknown, arguments_digest=arguments_digest({}))
    assert decision.decision == Decision.DENY
    assert decision.risk == RiskLevel.HIGH


def test_notification_body_view_escalates_without_downgrading_high_risk() -> None:
    tool = "jarvis.notification_hub.notify_inbox"
    assert classify_risk(tool, {"include_body": False}) == RiskLevel.LOW
    assert classify_risk(tool, {"include_body": True}) == RiskLevel.MEDIUM
    assert classify_risk(tool, {"include_body": True, "irreversible": True}) == RiskLevel.HIGH


def test_medium_risk_requires_explicit_single_use_confirmation() -> None:
    gate = PolicyGate()
    step = ActionStep(tool_ref="home_assistant.scene_apply", arguments={"scene": "scene.test"})
    digest = arguments_digest(step.arguments)
    assert gate.evaluate(step, arguments_digest=digest).decision == Decision.CONFIRM_REQUIRED

    request = gate.request_confirmation(step, arguments_digest=digest)
    assert request.required_auth == AuthMethod.CONFIRM
    assert (
        gate.evaluate(
            step, arguments_digest=digest, confirmation_id=request.confirmation_id
        ).decision
        == Decision.CONFIRM_REQUIRED
    )

    _grant(gate, step, request.confirmation_id, explicit_confirmation=True)
    allowed = gate.evaluate(step, arguments_digest=digest, confirmation_id=request.confirmation_id)
    assert allowed.decision == Decision.ALLOW
    assert (
        gate.evaluate(
            step, arguments_digest=digest, confirmation_id=request.confirmation_id
        ).decision
        == Decision.CONFIRM_REQUIRED
    )


def test_high_risk_requires_confirmation_and_pin_or_biometric_proof() -> None:
    gate = PolicyGate()
    step = ActionStep(tool_ref="files.read_text", arguments={"path": "notes.txt"})
    digest = arguments_digest(step.arguments)
    request = gate.request_confirmation(step, arguments_digest=digest)
    assert request.required_auth == AuthMethod.PIN_OR_BIOMETRIC

    _grant(gate, step, request.confirmation_id, explicit_confirmation=True)
    assert (
        gate.evaluate(
            step, arguments_digest=digest, confirmation_id=request.confirmation_id
        ).decision
        == Decision.CONFIRM_REQUIRED
    )

    _grant(
        gate,
        step,
        request.confirmation_id,
        explicit_confirmation=True,
        auth_method=AuthMethod.PIN,
        auth_verified=True,
    )
    allowed = gate.evaluate(step, arguments_digest=digest, confirmation_id=request.confirmation_id)
    assert allowed.decision == Decision.ALLOW
    assert (
        gate.evaluate(
            step, arguments_digest=digest, confirmation_id=request.confirmation_id
        ).decision
        == Decision.CONFIRM_REQUIRED
    )


def test_risk_override_cannot_downgrade_baseline() -> None:
    gate = PolicyGate()
    step = ActionStep(
        tool_ref="files.read_text",
        arguments={"path": "notes.txt"},
        risk_override=RiskLevel.LOW,
    )
    assert (
        gate.evaluate(step, arguments_digest=arguments_digest(step.arguments)).decision
        == Decision.CONFIRM_REQUIRED
    )


def test_kill_switch_denies_even_low_risk() -> None:
    gate = PolicyGate(kill_switch_engaged=True)
    step = ActionStep(tool_ref="system.ping")
    decision = gate.evaluate(step, arguments_digest=arguments_digest({}))
    assert decision.decision == Decision.DENY
