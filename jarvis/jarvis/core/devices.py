"""Authenticated remote-device dispatch through the normal policy/orchestrator path.

The device is a transport, not a policy authority. A device can request an action and
return a result, but it can only receive an ``execute`` message after AgentLoop has
consumed the required single-use PolicyGate grant. HIGH-risk proof is verified by the
orchestrator's authenticator; device-supplied verification booleans are never accepted.
"""

from __future__ import annotations

import asyncio
import contextvars
import hmac
import json
import logging
import math
import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from fastapi import WebSocketDisconnect

from jarvis.core.audit import redact
from jarvis.core.models import ActionPlan, ActionStep, AgentOutcome, RiskLevel, ToolResult
from jarvis.core.policy import DEFAULT_TOOL_RISK

_DEVICE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_MAX_MESSAGE_BYTES = 1_000_000
_MAX_ARGUMENTS_BYTES = 100_000
_REMOTE_TOOL_TIMEOUTS = {
    "windows_agent.set_sleep_state": 305.0,  # 300 s grace + process overhead
    "windows_agent.run_command": 65.0,  # 60 s fixed-command limit + overhead
    "windows_agent.run_powershell": 65.0,
}
_WINDOWS_TOOLS = frozenset(ref for ref in DEFAULT_TOOL_RISK if ref.startswith("windows_agent."))
_LOGGER = logging.getLogger(__name__)


def _valid_percentage(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        number = float(value)
    except (OverflowError, ValueError):
        return False
    return math.isfinite(number) and 0 <= number <= 100


@dataclass(frozen=True)
class _ActionContext:
    device_id: str
    session_id: str


@dataclass
class _DeviceSession:
    device_id: str
    websocket: Any
    capabilities: tuple[str, ...] = ()


@dataclass(frozen=True)
class _ConfirmationContext:
    device_id: str
    session_id: str
    request_id: str
    tool_ref: str
    arguments: dict[str, Any]


class RemoteDeviceBus:
    """Bus facade that routes Windows tools to a connected device and delegates the rest."""

    def __init__(self, fallback: Any = None) -> None:
        self.fallback = fallback
        self.manager: DeviceConnectionManager | None = None
        self.action_context: contextvars.ContextVar[_ActionContext | None] = contextvars.ContextVar(
            "jarvis_remote_device_action", default=None
        )

    @property
    def registry(self) -> Any:
        return getattr(self.fallback, "registry", None)

    async def tool_risk(self, tool_ref: str) -> RiskLevel | None:
        if tool_ref in _WINDOWS_TOOLS:
            risk = DEFAULT_TOOL_RISK.get(tool_ref)
            return risk if isinstance(risk, RiskLevel) else None
        if tool_ref.startswith("windows_agent."):
            return None
        method = getattr(self.fallback, "tool_risk", None)
        return await method(tool_ref) if callable(method) else None

    def retry_timeouts_for(self, tool_ref: str) -> bool:
        # A timed-out Windows action may already have run on the PC. Other MCP
        # tools retain their fallback retry policy.
        if tool_ref in _WINDOWS_TOOLS:
            return False
        provider = getattr(self.fallback, "retry_timeouts_for", None)
        if callable(provider):
            return bool(provider(tool_ref))
        return bool(getattr(self.fallback, "retry_timeouts", True))

    def tool_timeout_seconds(self, tool_ref: str, default: float) -> float:
        """Cover known backend limits without changing other MCP tool timeouts."""
        if tool_ref in _WINDOWS_TOOLS:
            return max(float(default), _REMOTE_TOOL_TIMEOUTS.get(tool_ref, float(default)))
        provider = getattr(self.fallback, "tool_timeout_seconds", None)
        if callable(provider):
            return float(provider(tool_ref, default))
        return float(default)

    async def call_tool(self, tool_ref: str, arguments: dict[str, Any]) -> ToolResult:
        if tool_ref in _WINDOWS_TOOLS:
            if self.manager is None:
                raise PermissionError("remote device manager is not configured")
            return await self.manager.execute_tool(tool_ref, arguments)
        if tool_ref.startswith("windows_agent."):
            raise PermissionError(f"remote Windows tool is not declared: {tool_ref}")
        method = getattr(self.fallback, "call_tool", None)
        if not callable(method):
            raise PermissionError(f"no MCP bus configured for {tool_ref}")
        return await method(tool_ref, arguments)


@dataclass
class _Execution:
    session: _DeviceSession
    future: asyncio.Future[ToolResult]
    tool_ref: str
    request_id: str


class DeviceConnectionManager:
    """Manage authenticated device sockets and correlate policy-gated invocations."""

    def __init__(
        self,
        *,
        orchestrator: Any,
        bus: RemoteDeviceBus,
        scheduler: Any = None,
        events: Any = None,
        api_token: str | None = None,
        allowed_device_ids: tuple[str, ...] | list[str] | None = None,
        default_device_id: str | None = None,
    ) -> None:
        self.orchestrator = orchestrator
        self.bus = bus
        self.scheduler = scheduler
        self.events = events
        self.api_token = api_token
        self.allowed_device_ids = (
            frozenset(allowed_device_ids) if allowed_device_ids is not None else None
        )
        self.default_device_id = default_device_id
        bus.manager = self
        self._sessions: dict[str, _DeviceSession] = {}
        self._executions: dict[str, _Execution] = {}
        self._confirmations: dict[str, _ConfirmationContext] = {}
        self._confirmation_inflight: set[str] = set()
        self._tasks: dict[asyncio.Task[Any], str] = {}
        self._closed = False

    @property
    def device_ids(self) -> list[str]:
        return sorted(self._sessions)

    def authenticate(self, device_id: str, authorization: str | None) -> bool:
        """Check device identity and a bearer token without logging either value."""
        if not isinstance(device_id, str) or not _DEVICE_ID.fullmatch(device_id):
            return False
        if self.allowed_device_ids is not None and device_id not in self.allowed_device_ids:
            return False
        if (
            not isinstance(self.api_token, str)
            or not self.api_token
            or not isinstance(authorization, str)
            or not authorization
        ):
            return False
        scheme, separator, supplied = authorization.partition(" ")
        if scheme.lower() != "bearer" or not separator or not supplied:
            return False
        return hmac.compare_digest(supplied, self.api_token)

    async def serve(self, websocket: Any, device_id: str) -> None:
        """Run one socket; the API performs authentication before calling this method."""
        await websocket.accept()
        existing = self._sessions.get(device_id)
        if existing is not None:
            # A new socket replaces the old one only after old-device tasks are cancelled.
            # The old socket's finally block cannot disconnect the replacement because of
            # the identity check in disconnect().
            await self.disconnect(existing)
        session = _DeviceSession(device_id=device_id, websocket=websocket)
        self._sessions[device_id] = session
        await self._send(
            session,
            {
                "type": "connected",
                "device_id": device_id,
                "capabilities": sorted(_WINDOWS_TOOLS),
            },
        )
        try:
            while not self._closed:
                raw = await websocket.receive_text()
                if len(raw.encode("utf-8")) > _MAX_MESSAGE_BYTES:
                    await self._send(session, {"type": "error", "error": "message too large"})
                    continue
                try:
                    message = json.loads(raw)
                except (TypeError, ValueError):
                    await self._send(session, {"type": "error", "error": "invalid JSON"})
                    continue
                if not isinstance(message, dict):
                    await self._send(session, {"type": "error", "error": "object required"})
                    continue
                await self.handle_message(session, message)
        except (WebSocketDisconnect, RuntimeError, OSError):
            # Starlette reports a disconnected socket as WebSocketDisconnect or
            # RuntimeError; network failures
            # must take the same offline path without exposing socket internals.
            pass
        finally:
            await self.disconnect(session)

    async def handle_message(self, session: _DeviceSession, message: dict[str, Any]) -> None:
        if self._sessions.get(session.device_id) is not session:
            return
        if message.get("device_id", session.device_id) != session.device_id:
            await self._send(session, {"type": "error", "error": "device ID mismatch"})
            return
        kind = message.get("type")
        if kind == "ping":
            await self._send(session, {"type": "pong"})
        elif kind == "hello":
            await self._send(session, {"type": "hello_ack", "device_id": session.device_id})
        elif kind == "action_request":
            await self._request_action(session, message)
        elif kind == "action_result":
            self._receive_result(session, message)
        elif kind == "confirmation_response":
            # Do not await resume_confirmation in the receive loop: it waits for the
            # device's action_result, which must be read by this same loop.
            task = asyncio.create_task(self._receive_confirmation(session, message))
            self._tasks[task] = session.device_id
            task.add_done_callback(lambda completed: self._tasks.pop(completed, None))
        elif kind == "telemetry":
            await self._receive_telemetry(session, message)
        else:
            await self._send(session, {"type": "error", "error": "unknown message type"})

    async def disconnect(self, session: _DeviceSession) -> None:
        if self._sessions.get(session.device_id) is not session:
            return
        self._sessions.pop(session.device_id, None)
        tasks = [
            task for task, device_id in tuple(self._tasks.items()) if device_id == session.device_id
        ]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        for execution_id, execution in tuple(self._executions.items()):
            if execution.session is session:
                self._executions.pop(execution_id, None)
                if not execution.future.done():
                    execution.future.cancel()
        for confirmation_id, context in tuple(self._confirmations.items()):
            if context.device_id == session.device_id:
                self._confirmations.pop(confirmation_id, None)
                self._forget_action(context.session_id)
        await self._publish_telemetry(
            session.device_id,
            {
                "online": False,
                "offline_reason": "websocket_disconnected",
                "observed_at": datetime.now(UTC).isoformat(),
            },
        )
        if self.events is not None:
            self.events.publish(
                session_id="device",
                phase="OBSERVE",
                event_type="DEVICE_OFFLINE",
                data={"device_id": session.device_id},
            )

    async def close(self) -> None:
        self._closed = True
        tasks = tuple(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        for execution in tuple(self._executions.values()):
            if not execution.future.done():
                execution.future.cancel()
        self._executions.clear()
        self._confirmations.clear()
        self._sessions.clear()

    async def _request_action(self, session: _DeviceSession, message: dict[str, Any]) -> None:
        request_id = message.get("request_id")
        tool_ref = message.get("tool_ref")
        arguments = message.get("arguments")
        if not isinstance(request_id, str) or not _ID.fullmatch(request_id):
            await self._send(session, {"type": "error", "error": "invalid request_id"})
            return
        if not isinstance(tool_ref, str) or tool_ref not in _WINDOWS_TOOLS:
            await self._send(
                session, {"type": "error", "error": f"tool is not remotely declared: {tool_ref}"}
            )
            return
        if not isinstance(arguments, dict) or not self._valid_arguments(arguments):
            await self._send(session, {"type": "error", "error": "invalid arguments"})
            return
        task = asyncio.create_task(
            self._run_action(session, request_id, tool_ref, arguments),
            name=f"device-action-{session.device_id}-{request_id}",
        )
        self._tasks[task] = session.device_id
        task.add_done_callback(lambda completed: self._tasks.pop(completed, None))

    @staticmethod
    def _valid_arguments(arguments: dict[str, Any]) -> bool:
        try:
            encoded = json.dumps(arguments, separators=(",", ":"), default=str)
        except (TypeError, ValueError):
            return False
        forbidden = {"auth_verified", "credential", "pin", "biometric_token"}

        def contains_forbidden(value: Any, depth: int = 0) -> bool:
            if depth > 20:
                return True
            if isinstance(value, dict):
                return any(
                    key in forbidden or contains_forbidden(item, depth + 1)
                    for key, item in value.items()
                )
            if isinstance(value, (list, tuple)):
                return any(contains_forbidden(item, depth + 1) for item in value)
            return False

        return len(encoded.encode("utf-8")) <= _MAX_ARGUMENTS_BYTES and not contains_forbidden(
            arguments
        )

    async def _run_action(
        self,
        session: _DeviceSession,
        request_id: str,
        tool_ref: str,
        arguments: dict[str, Any],
    ) -> None:
        session_id = uuid.uuid4().hex
        context = _ActionContext(session.device_id, session_id)
        token = self.bus.action_context.set(context)
        outcome: AgentOutcome | None = None
        try:
            plan = ActionPlan(
                utterance=f"remote device action: {tool_ref}",
                session_id=session_id,
                steps=(ActionStep(tool_ref=tool_ref, arguments=arguments),),
            )
            outcome = await self.orchestrator.execute_plan(plan)
            if outcome.pending_confirmation:
                await self._forward_confirmation(
                    session, request_id, context, tool_ref, arguments, outcome
                )
                return
            await self._send_outcome(session, request_id, outcome)
        except PermissionError as exc:
            await self._send(
                session,
                {
                    "type": "result",
                    "request_id": request_id,
                    "outcome": {"status": "DENIED", "ok": False, "error": str(exc)},
                },
            )
        except (ConnectionError, OSError, RuntimeError):
            await self._send(
                session,
                {
                    "type": "result",
                    "request_id": request_id,
                    "outcome": {"status": "DEVICE_OFFLINE", "ok": False},
                },
            )
        except Exception as exc:
            await self._send(
                session,
                {
                    "type": "result",
                    "request_id": request_id,
                    "outcome": {
                        "status": "ERROR",
                        "ok": False,
                        "error_type": type(exc).__name__,
                    },
                },
            )
        finally:
            self.bus.action_context.reset(token)
            if outcome is None or not outcome.pending_confirmation:
                self._forget_action(session_id)

    async def _forward_confirmation(
        self,
        session: _DeviceSession,
        request_id: str,
        context: _ActionContext,
        tool_ref: str,
        arguments: dict[str, Any],
        outcome: AgentOutcome,
    ) -> None:
        confirmation_id = outcome.pending_confirmation
        if not confirmation_id:
            return
        metadata = next(
            (
                item
                for item in self.orchestrator.pending_confirmations
                if item.get("id") == confirmation_id
            ),
            {},
        )
        self._confirmations[confirmation_id] = _ConfirmationContext(
            device_id=context.device_id,
            session_id=context.session_id,
            request_id=request_id,
            tool_ref=tool_ref,
            arguments=redact(arguments),
        )
        await self._send(
            session,
            {
                "type": "confirmation_request",
                "confirmation_id": confirmation_id,
                "request_id": request_id,
                "tool_ref": tool_ref,
                "risk": metadata.get("risk", "HIGH"),
                "required_auth": metadata.get("required_auth", "pin_or_biometric"),
                "expires_at": metadata.get("expires_at"),
                "arguments_digest": metadata.get("arguments_digest"),
                "prompt": metadata.get("prompt", "Confirm this device action"),
                "arguments": redact(arguments),
            },
        )

    async def _receive_confirmation(self, session: _DeviceSession, message: dict[str, Any]) -> None:
        # This is a hard boundary: a device can provide a proof for server verification,
        # but can never assert that verification already happened.
        if "auth_verified" in message:
            await self._send(session, {"type": "error", "error": "auth_verified is forbidden"})
            return
        allowed = {"type", "device_id", "confirmation_id", "confirmed", "auth_method", "credential"}
        if set(message) - allowed:
            await self._send(session, {"type": "error", "error": "invalid confirmation fields"})
            return
        confirmed = message.get("confirmed")
        credential = message.get("credential")
        if not isinstance(confirmed, bool) or (
            credential is not None and not isinstance(credential, str)
        ):
            await self._send(session, {"type": "error", "error": "invalid confirmation values"})
            return
        confirmation_id = message.get("confirmation_id")
        if not isinstance(confirmation_id, str) or not _ID.fullmatch(confirmation_id):
            await self._send(session, {"type": "error", "error": "invalid confirmation ID"})
            return
        context = self._confirmations.get(confirmation_id)
        if context is None or context.device_id != session.device_id:
            await self._send(session, {"type": "error", "error": "unknown confirmation"})
            return
        if confirmation_id in self._confirmation_inflight:
            await self._send(
                session, {"type": "error", "error": "confirmation is already in flight"}
            )
            return
        self._confirmation_inflight.add(confirmation_id)
        token = self.bus.action_context.set(_ActionContext(context.device_id, context.session_id))
        keep_context = False
        try:
            outcome = await self.orchestrator.resume_confirmation(
                confirmation_id,
                confirmed=confirmed,
                auth_method=message.get("auth_method"),
                credential=credential,
            )
            self._confirmations.pop(confirmation_id, None)
            if outcome is None:
                await self._send(
                    session,
                    {
                        "type": "result",
                        "request_id": context.request_id,
                        "outcome": {"status": "DENIED", "ok": False},
                    },
                )
            else:
                await self._send_outcome(session, context.request_id, outcome)
        except PermissionError as exc:
            detail = str(exc).lower()
            retryable_auth = confirmed and (
                "verification" in detail
                or "pin or biometric" in detail
                or "high risk requires" in detail
            )
            if retryable_auth:
                # AgentLoop leaves the pending request intact after a bad proof. Keep
                # the device correlation too, so the user can correct the proof without
                # starting a second action or receiving an execution message.
                keep_context = True
                await self._send(
                    session,
                    {"type": "error", "error": "confirmation was not verified; retry allowed"},
                )
            else:
                self._confirmations.pop(confirmation_id, None)
                await self._send(
                    session,
                    {
                        "type": "result",
                        "request_id": context.request_id,
                        "outcome": {"status": "DENIED", "ok": False, "error": str(exc)},
                    },
                )
        except Exception as exc:
            self._confirmations.pop(confirmation_id, None)
            await self._send(
                session,
                {
                    "type": "result",
                    "request_id": context.request_id,
                    "outcome": {
                        "status": "ERROR",
                        "ok": False,
                        "error_type": type(exc).__name__,
                    },
                },
            )
        finally:
            self._confirmation_inflight.discard(confirmation_id)
            self.bus.action_context.reset(token)
            if not keep_context:
                self._forget_action(context.session_id)

    async def _receive_telemetry(self, session: _DeviceSession, message: dict[str, Any]) -> None:
        metrics = message.get("metrics")
        if not isinstance(metrics, dict) or not self._valid_telemetry(metrics):
            await self._send(session, {"type": "error", "error": "invalid telemetry"})
            return
        sequence = message.get("sequence", 0)
        if isinstance(sequence, bool) or not isinstance(sequence, int) or sequence < 0:
            await self._send(session, {"type": "error", "error": "invalid telemetry sequence"})
            return
        metrics = dict(metrics)
        metrics.setdefault("online", True)
        metrics.setdefault("observed_at", datetime.now(UTC).isoformat())
        await self._publish_telemetry(session.device_id, metrics, sequence=sequence)
        await self._send(session, {"type": "telemetry_ack", "sequence": sequence})

    @staticmethod
    def _valid_telemetry(metrics: dict[str, Any]) -> bool:
        allowed = {
            "battery_percent",
            "cpu_percent",
            "disk_percent",
            "disk_free_bytes",
            "online",
            "observed_at",
            "offline_reason",
        }
        if set(metrics) - allowed:
            return False
        for key in ("battery_percent", "cpu_percent", "disk_percent"):
            value = metrics.get(key)
            if value is not None and not _valid_percentage(value):
                return False
        disk_free = metrics.get("disk_free_bytes")
        if disk_free is not None and (
            isinstance(disk_free, bool) or not isinstance(disk_free, int) or disk_free < 0
        ):
            return False
        if "online" in metrics and not isinstance(metrics["online"], bool):
            return False
        observed_at = metrics.get("observed_at")
        if observed_at is not None:
            if not isinstance(observed_at, str) or len(observed_at) > 100:
                return False
            try:
                datetime.fromisoformat(observed_at.replace("Z", "+00:00"))
            except ValueError:
                return False
        reason = metrics.get("offline_reason")
        return reason is None or (isinstance(reason, str) and len(reason) <= 100)

    async def _publish_telemetry(
        self, device_id: str, metrics: dict[str, Any], sequence: int = 0
    ) -> None:
        if self.scheduler is not None:
            method = getattr(self.scheduler, "publish_telemetry", None)
            if callable(method):
                try:
                    method(device_id=device_id, metrics=metrics, sequence=sequence)
                except Exception as exc:
                    _LOGGER.warning("telemetry publication failed (%s)", type(exc).__name__)
        if self.events is not None:
            self.events.publish(
                session_id="device",
                phase="OBSERVE",
                event_type="DEVICE_TELEMETRY",
                data={"device_id": device_id, "metrics": redact(metrics)},
            )

    async def execute_tool(self, tool_ref: str, arguments: dict[str, Any]) -> ToolResult:
        context = self.bus.action_context.get()
        if context is None:
            # HTTP/planner-originated plans do not carry a device-action context. Use
            # the sole connected device, or an explicit operator default; never pick
            # arbitrarily when several devices are online.
            device_id = self.default_device_id
            if device_id is None and len(self._sessions) == 1:
                device_id = next(iter(self._sessions))
            if device_id is None:
                if not self._sessions:
                    return ToolResult(tool_ref, False, "DEVICE_OFFLINE", retryable=False)
                raise PermissionError("multiple devices require an explicit device action context")
            context = _ActionContext(device_id, uuid.uuid4().hex)
        session = self._sessions.get(context.device_id)
        if session is None:
            return ToolResult(tool_ref, False, "DEVICE_OFFLINE", retryable=False)
        execution_id = uuid.uuid4().hex
        future: asyncio.Future[ToolResult] = asyncio.get_running_loop().create_future()
        self._executions[execution_id] = _Execution(session, future, tool_ref, context.session_id)
        try:
            await self._send(
                session,
                {
                    "type": "execute",
                    "request_id": context.session_id,
                    "execution_id": execution_id,
                    "tool_ref": tool_ref,
                    "arguments": arguments,
                },
            )
            return await future
        finally:
            self._executions.pop(execution_id, None)

    def _receive_result(self, session: _DeviceSession, message: dict[str, Any]) -> None:
        execution_id = message.get("execution_id")
        if not isinstance(execution_id, str):
            return
        execution = self._executions.get(execution_id)
        if (
            execution is None
            or execution.session is not session
            or message.get("request_id") != execution.request_id
        ):
            return
        payload = message.get("payload", {})
        if not isinstance(payload, dict):
            payload = {"result": payload}
        payload = redact(payload)
        # Never let a device turn a non-idempotent action into an automatic retry.
        result = ToolResult(
            tool_ref=execution.tool_ref,
            ok=message.get("ok") is True,
            status=str(message.get("status", "OK" if message.get("ok") is True else "ERROR")),
            payload=payload,
            retryable=False,
        )
        self._executions.pop(execution_id, None)
        if not execution.future.done():
            execution.future.set_result(result)

    async def _send_outcome(
        self, session: _DeviceSession, request_id: str, outcome: AgentOutcome
    ) -> None:
        await self._send(
            session,
            {
                "type": "result",
                "request_id": request_id,
                "outcome": {
                    "session_id": outcome.plan.session_id,
                    "status": outcome.status,
                    "ok": outcome.status in {"COMPLETED", "NO_ACTIONS"},
                    "results": [
                        {
                            "tool_ref": result.tool_ref,
                            "ok": result.ok,
                            "status": result.status,
                            "payload": result.payload,
                        }
                        for result in outcome.results
                    ],
                    "pending_confirmation": outcome.pending_confirmation,
                    "response": outcome.spoken_response,
                    "events": outcome.events,
                },
            },
        )

    def _forget_action(self, session_id: str) -> None:
        for confirmation_id, context in tuple(self._confirmations.items()):
            if context.session_id == session_id:
                self._confirmations.pop(confirmation_id, None)

    @staticmethod
    def _send(session: _DeviceSession, message: dict[str, Any]) -> Any:
        # Kept as a static method to make the transport boundary explicit in tests.
        return session.websocket.send_json(message)


__all__ = ["DeviceConnectionManager", "RemoteDeviceBus"]
