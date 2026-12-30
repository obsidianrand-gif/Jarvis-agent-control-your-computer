"""Asyncio WebSocket client for the normal-user Windows companion."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import logging
import ssl
import uuid
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlencode, urlsplit, urlunsplit

from .backend import WindowsBackend
from .settings import DeviceSettings
from .telemetry import TelemetryCollector

_LOGGER = logging.getLogger(__name__)


class DeviceClientConfigurationError(RuntimeError):
    """A local setup error that cannot be fixed by reconnecting."""


@dataclass(frozen=True)
class ConfirmationChoice:
    approved: bool = False
    auth_method: str | None = None
    credential: str | None = field(default=None, repr=False)


class DeviceClient:
    def __init__(
        self,
        settings: DeviceSettings,
        *,
        backend: Any = None,
        confirmation_handler: Any = None,
        telemetry: TelemetryCollector | None = None,
        connection_factory: Any = None,
        telemetry_interval: float = 60.0,
    ) -> None:
        if telemetry_interval <= 0:
            raise ValueError("telemetry_interval must be positive")
        self.settings = settings
        self.backend = backend or WindowsBackend(settings)
        self.confirmation_handler = confirmation_handler
        self.telemetry = telemetry or TelemetryCollector()
        self.connection_factory = connection_factory
        self.telemetry_interval = telemetry_interval
        self._websocket: Any = None
        self._stop = asyncio.Event()
        self._telemetry_task: asyncio.Task[Any] | None = None

    @property
    def url(self) -> str:
        try:
            parsed = urlsplit(self.settings.orchestrator_url)
            hostname = parsed.hostname
            _ = parsed.port  # Validate a configured port without including it in errors.
        except (TypeError, ValueError) as exc:
            raise DeviceClientConfigurationError("invalid orchestrator WebSocket URL") from exc
        if (
            parsed.scheme not in {"wss", "ws"}
            or not hostname
            or parsed.username
            or parsed.password
            or parsed.fragment
        ):
            raise DeviceClientConfigurationError("invalid orchestrator WebSocket URL")
        # Never propagate a configured query string: it could contain a credential.
        return urlunsplit(
            (
                parsed.scheme,
                parsed.netloc,
                parsed.path,
                urlencode({"device_id": self.settings.device_id}),
                "",
            )
        )

    async def run(self) -> None:
        """Reconnect with bounded backoff until ``stop`` is called."""
        self._stop.clear()
        while not self._stop.is_set():
            try:
                await self._run_connection()
            except asyncio.CancelledError:
                raise
            except DeviceClientConfigurationError:
                raise
            except Exception as exc:
                # Log only the exception type: URLs, headers, and credentials must not
                # accidentally enter a log through a transport exception message.
                _LOGGER.warning("device connection failed (%s); retrying", type(exc).__name__)
            if not self._stop.is_set():
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=5.0)
                except TimeoutError:
                    pass

    async def stop(self) -> None:
        self._stop.set()
        if self._websocket is not None:
            with contextlib.suppress(Exception):
                await self._websocket.close()

    async def request_action(self, tool_ref: str, arguments: dict[str, Any]) -> str:
        """Request a tray-originated action; the orchestrator still applies policy."""
        if self._websocket is None:
            raise ConnectionError("device is not connected")
        request_id = uuid.uuid4().hex
        await self._websocket.send(
            json.dumps(
                {
                    "type": "action_request",
                    "request_id": request_id,
                    "tool_ref": tool_ref,
                    "arguments": arguments,
                }
            )
        )
        return request_id

    async def _run_connection(self) -> None:
        if self.connection_factory is not None:
            connection = self.connection_factory(self.url, self.settings.api_token)
        else:
            connection = self._default_connection()
        async with connection as websocket:
            self._websocket = websocket
            await websocket.send(
                json.dumps(
                    {
                        "type": "hello",
                        "device_id": self.settings.device_id,
                        "platform": "windows",
                    }
                )
            )
            self._telemetry_task = asyncio.create_task(self._publish_telemetry_loop())
            try:
                async for raw in websocket:
                    if len(raw.encode("utf-8")) > 1_000_000:
                        continue
                    try:
                        message = json.loads(raw)
                    except (TypeError, ValueError):
                        continue
                    if isinstance(message, dict):
                        await self._handle_message(message)
            finally:
                if self._telemetry_task is not None:
                    self._telemetry_task.cancel()
                    await asyncio.gather(self._telemetry_task, return_exceptions=True)
                    self._telemetry_task = None
                await self._send_offline()
                self._websocket = None

    def _default_connection(self) -> Any:
        try:
            import websockets
        except ImportError as exc:
            raise DeviceClientConfigurationError(
                "the WebSocket client requires the project websockets dependency"
            ) from exc
        try:
            parsed = urlsplit(self.settings.orchestrator_url)
            _ = parsed.port
        except (TypeError, ValueError) as exc:
            raise DeviceClientConfigurationError("invalid orchestrator WebSocket URL") from exc
        if parsed.scheme not in {"wss", "ws"} or (
            parsed.scheme == "ws" and not self.settings.allow_insecure_websocket
        ):
            raise DeviceClientConfigurationError(
                "device WebSocket requires wss:// unless explicitly opted in"
            )
        kwargs: dict[str, Any] = {
            "additional_headers": {"Authorization": f"Bearer {self.settings.api_token}"},
            "max_size": 1_000_000,
            "ping_interval": 20,
            "ping_timeout": 20,
            "open_timeout": 15,
        }
        if parsed.scheme == "wss":
            kwargs["ssl"] = ssl.create_default_context()
        try:
            return websockets.connect(self.url, **kwargs)
        except TypeError as exc:
            # websockets <=14 called this argument extra_headers. Do not retry any
            # other TypeError, which could hide a configuration error.
            if "additional_headers" not in str(exc):
                raise
            kwargs["extra_headers"] = kwargs.pop("additional_headers")
            return websockets.connect(self.url, **kwargs)

    async def _handle_message(self, message: dict[str, Any]) -> None:
        kind = message.get("type")
        if kind == "execute":
            await self._execute(message)
        elif kind == "confirmation_request":
            await self._confirm(message)
        elif kind == "ping":
            await self._websocket.send(json.dumps({"type": "ping"}))
        elif kind in {"connected", "hello_ack", "result", "telemetry_ack", "pong"}:
            return
        elif kind == "error":
            # Errors contain no credentials; keep the connection alive so a transient
            # bad request does not cause an unintended retry of a privileged action.
            return

    async def _execute(self, message: dict[str, Any]) -> None:
        execution_id = message.get("execution_id")
        request_id = message.get("request_id")
        tool_ref = message.get("tool_ref")
        arguments = message.get("arguments")
        if (
            not isinstance(execution_id, str)
            or not isinstance(request_id, str)
            or not isinstance(tool_ref, str)
            or not isinstance(arguments, dict)
        ):
            return
        try:
            result = await asyncio.to_thread(self.backend.execute, tool_ref, arguments)
            if not isinstance(result, dict):
                result = {"result": result}
            ok = result.get("ok", True) is True
            payload = dict(result)
            status = "OK" if ok else "ERROR"
        except Exception as exc:
            ok = False
            status = "ERROR"
            # Do not forward raw OS/JSON exceptions: they can contain local paths or
            # other private data that should not flow into planner-visible results.
            payload = {"error_type": type(exc).__name__}
        await self._websocket.send(
            json.dumps(
                {
                    "type": "action_result",
                    "execution_id": execution_id,
                    "request_id": request_id,
                    "ok": ok,
                    "status": status,
                    "payload": payload,
                },
                default=str,
            )
        )

    async def _confirm(self, message: dict[str, Any]) -> None:
        confirmation_id = message.get("confirmation_id")
        if not isinstance(confirmation_id, str) or self.confirmation_handler is None:
            choice = ConfirmationChoice()
        else:
            try:
                if inspect.iscoroutinefunction(self.confirmation_handler):
                    result = await self.confirmation_handler(message)
                else:
                    result = await asyncio.to_thread(self.confirmation_handler, message)
                if inspect.isawaitable(result):
                    result = await result
                choice = self._choice(result)
            except Exception:
                choice = ConfirmationChoice()
        response: dict[str, Any] = {
            "type": "confirmation_response",
            "confirmation_id": confirmation_id,
            "confirmed": choice.approved is True,
        }
        if choice.approved is True and message.get("risk") == "HIGH":
            if (
                choice.auth_method in {"pin", "biometric"}
                and isinstance(choice.credential, str)
                and choice.credential
            ):
                response["auth_method"] = choice.auth_method
                response["credential"] = choice.credential
        # Deliberately no auth_verified field and no credential for MEDIUM approvals.
        await self._websocket.send(json.dumps(response))

    @staticmethod
    def _choice(value: Any) -> ConfirmationChoice:
        if isinstance(value, ConfirmationChoice):
            return value
        if isinstance(value, dict):
            credential = value.get("credential")
            return ConfirmationChoice(
                approved=value.get("approved") is True,
                auth_method=value.get("auth_method"),
                credential=credential if isinstance(credential, str) else None,
            )
        if hasattr(value, "approved"):
            credential = getattr(value, "credential", None)
            return ConfirmationChoice(
                approved=value.approved is True,
                auth_method=getattr(value, "auth_method", None),
                credential=credential if isinstance(credential, str) else None,
            )
        return ConfirmationChoice()

    async def _publish_telemetry_loop(self) -> None:
        while not self._stop.is_set():
            report = self.telemetry.collect(online=True)
            await self._websocket.send(
                json.dumps(
                    {
                        "type": "telemetry",
                        "sequence": report["sequence"],
                        "metrics": report["metrics"],
                    }
                )
            )
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self.telemetry_interval)
            except TimeoutError:
                pass

    async def _send_offline(self) -> None:
        if self._websocket is None:
            return
        try:
            report = self.telemetry.offline()
            await self._websocket.send(
                json.dumps(
                    {
                        "type": "telemetry",
                        "sequence": report["sequence"],
                        "metrics": report["metrics"],
                    }
                )
            )
        except Exception as exc:
            _LOGGER.debug("offline telemetry could not be sent (%s)", type(exc).__name__)


__all__ = ["ConfirmationChoice", "DeviceClient", "DeviceClientConfigurationError"]
