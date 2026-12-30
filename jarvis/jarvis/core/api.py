"""FastAPI control plane and device event stream.

All commands and utterances enter through the agent loop; no route invokes an MCP tool
directly. The default HTTP bind remains localhost-only in deployment configuration.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from jarvis.config import get_settings
from jarvis.core.audit import AuditLog
from jarvis.core.devices import DeviceConnectionManager, RemoteDeviceBus
from jarvis.core.events import EventBroker
from jarvis.core.kill_switch import KillSwitch
from jarvis.core.mcp_bus import MCPBus
from jarvis.core.mcp_registry import DEFAULT_REGISTRY_PATH, MCPRegistry
from jarvis.core.models import AuthMethod
from jarvis.core.orchestrator import Orchestrator
from jarvis.core.planner import PlannerUnavailable
from jarvis.core.scheduler import Scheduler
from jarvis.core.vault import default_vault, vault_value
from jarvis.dashboard import mount_dashboard
from jarvis.voice.pipeline import VoicePipeline

_DEFAULT_PLANNER = object()


class CommandRequest(BaseModel):
    command: str | None = Field(default=None, min_length=1, max_length=4000)
    text: str | None = Field(default=None, min_length=1, max_length=4000)
    utterance: str | None = Field(default=None, min_length=1, max_length=4000)
    session_id: str | None = None
    context: dict[str, Any] = Field(default_factory=dict)

    def value(self) -> str:
        values = [item for item in (self.command, self.text, self.utterance) if item is not None]
        if not values:
            raise HTTPException(status_code=422, detail="command, text, or utterance is required")
        if len(set(values)) != 1:
            raise HTTPException(status_code=422, detail="conflicting command fields")
        return values[0]


class UtteranceRequest(BaseModel):
    text: str = Field(min_length=1, max_length=4000)
    session_id: str | None = None


class VoiceRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    text: str | None = Field(default=None, min_length=1, max_length=4000)
    audio_base64: str | None = Field(default=None, alias="audio")
    session_id: str | None = None
    language: str | None = None


class ConfirmationApproval(BaseModel):
    confirmed: bool = True
    auth_method: AuthMethod | None = None
    credential: SecretStr | None = None
    pin: SecretStr | None = None
    biometric_token: SecretStr | None = None

    def credential_value(self) -> str | None:
        value = self.credential or self.pin or self.biometric_token
        return value.get_secret_value() if value is not None else None


class KillSwitchRequest(BaseModel):
    engaged: bool


def _result_dict(result: Any) -> dict[str, Any]:
    return jsonable_encoder(result.__dict__)


def _outcome_dict(app: FastAPI, outcome: Any) -> dict[str, Any]:
    confirmation = next(
        (
            item
            for item in app.state.orchestrator.pending_confirmations
            if item["id"] == outcome.pending_confirmation
        ),
        None,
    )
    return {
        "session_id": outcome.plan.session_id,
        "status": outcome.status,
        "ok": outcome.status in {"COMPLETED", "NO_ACTIONS"},
        "results": [_result_dict(result) for result in outcome.results],
        "pending_confirmation": outcome.pending_confirmation,
        "confirmation": confirmation,
        "spoken_response": outcome.spoken_response,
        "response": outcome.spoken_response,
        "events": outcome.events,
        "steps_executed": outcome.steps_executed,
    }


def create_app(
    *,
    planner: Any = _DEFAULT_PLANNER,
    bus: Any = None,
    authenticator: Any = None,
    events: EventBroker | None = None,
    voice_pipeline: Any = None,
    scheduler: Any = None,
    device_manager: Any = None,
) -> FastAPI:
    """Create an application with optional injected planners/tools for testing."""
    provided_device_manager = device_manager

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        settings = get_settings()
        settings.ensure_dirs()
        audit = AuditLog(settings.audit_db_path)
        kill_switch = KillSwitch(
            settings.state_dir / "kill_switch.sqlite",
            default_engaged=settings.default_kill_switch,
        )
        event_broker = events if events is not None else EventBroker()
        selected_bus = bus
        scheduler_instance = scheduler
        owns_scheduler = scheduler_instance is None
        if scheduler_instance is None:
            scheduler_instance = Scheduler(settings.state_dir / "scheduler.sqlite")
        registry = None
        if selected_bus is None:
            configured_values = (
                settings.mcp_registry_path,
                os.getenv("JARVIS_MCP_REGISTRY"),
                os.getenv("JARVIS_MCP_REGISTRY_PATH"),
            )
            configured_registry = next(
                (
                    str(value).strip()
                    for value in configured_values
                    if value is not None and str(value).strip()
                ),
                "",
            )
            registry_path = (
                Path(configured_registry) if configured_registry else DEFAULT_REGISTRY_PATH
            )
            if registry_path.is_file():
                registry = MCPRegistry.load(registry_path)
            selected_bus = MCPBus(settings, registry=registry)
            selected_bus.register_default_servers()
        orchestrator_kwargs: dict[str, Any] = {}
        if planner is not _DEFAULT_PLANNER:
            orchestrator_kwargs["planner"] = planner
        if authenticator is not None:
            orchestrator_kwargs["authenticator"] = authenticator
        remote_bus = RemoteDeviceBus(fallback=selected_bus)
        orchestrator = Orchestrator(
            audit=audit,
            kill_switch=kill_switch,
            bus=remote_bus,
            settings=settings,
            events=event_broker,
            **orchestrator_kwargs,
        )
        device_token = settings.device_api_token
        if not device_token and settings.device_token_vault_key:
            device_token = vault_value(
                default_vault(settings.vault_path, settings.vault_encryption_key),
                settings.device_token_vault_key,
            )
        if provided_device_manager is None:
            manager_instance = DeviceConnectionManager(
                orchestrator=orchestrator,
                bus=remote_bus,
                scheduler=scheduler_instance,
                events=event_broker,
                api_token=device_token,
                allowed_device_ids=settings.allowed_device_ids or None,
                default_device_id=settings.default_device_id,
            )
        else:
            # Injection is useful for embedders/tests; the live orchestrator remains
            # the sole policy authority even when a manager was constructed earlier.
            manager_instance = provided_device_manager
            manager_instance.orchestrator = orchestrator
            manager_instance.bus = remote_bus
            remote_bus.manager = manager_instance
        app.state.settings = settings
        app.state.audit = audit
        app.state.kill_switch = kill_switch
        app.state.bus = selected_bus
        app.state.remote_bus = remote_bus
        app.state.mcp_registry = registry
        app.state.scheduler = scheduler_instance
        app.state.device_manager = manager_instance
        app.state.events = event_broker
        app.state.event_broker = event_broker
        app.state.orchestrator = orchestrator
        app.state.agent = orchestrator.agent
        app.state.policy_gate = orchestrator.gate
        app.state.authenticator = orchestrator.gate.authenticator
        app.state.planner = orchestrator.planner
        app.state.voice_pipeline = voice_pipeline if voice_pipeline is not None else VoicePipeline()
        try:
            yield
        finally:
            await manager_instance.close()
            orchestrator.close()
            audit.close()
            kill_switch.close()
            if owns_scheduler:
                scheduler_instance.close()

    app = FastAPI(title="JARVIS Control Plane", version="0.0.1", lifespan=lifespan)
    mount_dashboard(app)

    async def run_text(
        text: str, session_id: str | None, context: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        if app.state.orchestrator.planner is None:
            raise HTTPException(status_code=501, detail="No planner is configured")
        try:
            outcome = await app.state.orchestrator.handle_utterance(
                text, session_id=session_id, context=context
            )
        except PlannerUnavailable as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except NotImplementedError as exc:
            raise HTTPException(status_code=501, detail=str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        return _outcome_dict(app, outcome)

    @app.post("/command")
    @app.post("/v1/command")
    async def command(req: CommandRequest) -> dict[str, Any]:
        return await run_text(req.value(), req.session_id, req.context)

    @app.post("/v1/utterance")
    async def utterance(req: UtteranceRequest) -> dict[str, Any]:
        return await run_text(req.text, req.session_id)

    async def transcribe_audio(
        audio: bytes, language: str | None = None
    ) -> tuple[str, dict[str, Any]]:
        if not audio:
            raise HTTPException(status_code=422, detail="audio is empty")
        if len(audio) > app.state.settings.max_voice_bytes:
            raise HTTPException(status_code=413, detail="audio exceeds max_voice_bytes")
        try:
            if language is None:
                result = await app.state.voice_pipeline.transcribe(audio)
            else:
                result = await app.state.voice_pipeline.transcribe(audio, language=language)
        except NotImplementedError as exc:
            raise HTTPException(status_code=501, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(
                status_code=503, detail=f"local speech recognition failed: {type(exc).__name__}"
            ) from exc
        text = str(result.get("text", "")).strip()
        if not text:
            raise HTTPException(status_code=422, detail="speech recognition returned no text")
        metadata = {
            key: value for key, value in result.items() if key in ("language", "duration_seconds")
        }
        return text, metadata

    @app.post("/voice")
    @app.post("/v1/voice")
    async def voice(request: Request) -> dict[str, Any]:
        # Keeping raw-body support here allows both JSON base64 and audio/* uploads
        # without a multipart dependency.
        content_type = request.headers.get("content-type", "")
        audio: bytes | None = None
        req: VoiceRequest | None = None
        if content_type.startswith("application/json"):
            try:
                req = VoiceRequest.model_validate(await request.json())
            except Exception as exc:
                raise HTTPException(status_code=422, detail="invalid voice JSON") from exc
            if req.text is not None and req.audio_base64 is not None:
                raise HTTPException(status_code=422, detail="provide text or audio, not both")
            if req.audio_base64:
                encoded = req.audio_base64.split(",", 1)[-1]
                try:
                    audio = base64.b64decode(encoded, validate=True)
                except (binascii.Error, ValueError) as exc:
                    raise HTTPException(status_code=422, detail="invalid base64 audio") from exc
        elif content_type.startswith("audio/") or content_type == "application/octet-stream":
            audio = await request.body()
        else:
            raise HTTPException(status_code=415, detail="use application/json or audio/*")

        session_id = req.session_id if req else None
        if req is not None and req.text is not None:
            outcome = await run_text(req.text, session_id)
            outcome["transcript"] = req.text
            return outcome
        if audio is None:
            raise HTTPException(status_code=422, detail="text or audio is required")
        transcript, metadata = await transcribe_audio(audio, req.language if req else None)
        outcome = await run_text(transcript, session_id)
        outcome["transcript"] = transcript
        outcome["voice"] = metadata
        return outcome

    @app.get("/events")
    @app.get("/v1/events")
    async def list_events(session_id: str | None = None, limit: int = 100) -> dict[str, Any]:
        limit = max(1, min(limit, 1000))
        events = app.state.events.list_events(session_id=session_id, limit=limit)
        return {"events": events, "count": len(events)}

    @app.get("/status")
    @app.get("/v1/status")
    async def status() -> dict[str, Any]:
        audit_ok, audit_count, audit_error = app.state.audit.verify()
        servers = getattr(app.state.bus, "_servers", {})
        return {
            "status": "ok",
            "kill_switch": app.state.kill_switch.is_engaged(),
            "agent_runs": app.state.orchestrator.agent.run_status,
            "pending_confirmations": app.state.orchestrator.pending_confirmations,
            "mcp_servers": sorted(servers),
            "devices": app.state.device_manager.device_ids,
            "max_steps": app.state.orchestrator.agent.config.max_steps,
            "tool_timeout_seconds": app.state.orchestrator.agent.config.tool_timeout_seconds,
            "audit": {"ok": audit_ok, "events": audit_count, "error": audit_error},
        }

    @app.get("/health")
    @app.get("/v1/health")
    async def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "kill_switch": app.state.kill_switch.is_engaged(),
            "agent": "ready",
        }

    @app.get("/v1/kill-switch")
    async def get_kill_switch() -> dict[str, bool]:
        return {"engaged": app.state.kill_switch.is_engaged()}

    @app.post("/v1/kill-switch")
    async def set_kill_switch(req: KillSwitchRequest) -> dict[str, bool]:
        app.state.kill_switch.set(req.engaged)
        app.state.audit.append(
            event_type="KILL_SWITCH_ENGAGED" if req.engaged else "KILL_SWITCH_DISARMED"
        )
        return {"engaged": app.state.kill_switch.is_engaged()}

    @app.get("/v1/audit/verify")
    async def verify_audit() -> dict[str, Any]:
        ok, count, error = app.state.audit.verify()
        return {"ok": ok, "events": count, "error": error}

    async def confirm(
        confirmation_id: str, req: ConfirmationApproval | None = None
    ) -> dict[str, Any]:
        req = req or ConfirmationApproval()
        auth_method = req.auth_method
        credential = req.credential_value()
        if auth_method is None and req.pin is not None:
            auth_method = AuthMethod.PIN
        if auth_method is None and req.biometric_token is not None:
            auth_method = AuthMethod.BIOMETRIC
        try:
            outcome = await app.state.orchestrator.resume_confirmation(
                confirmation_id,
                confirmed=req.confirmed,
                auth_method=auth_method,
                credential=credential,
            )
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        if outcome is None:
            raise HTTPException(status_code=404, detail="unknown or expired confirmation")
        return _outcome_dict(app, outcome)

    @app.post("/confirmations/{confirmation_id}")
    @app.post("/v1/confirmations/{confirmation_id}")
    async def confirm_route(confirmation_id: str, req: ConfirmationApproval | None = None):
        return await confirm(confirmation_id, req)

    async def device_socket(websocket: WebSocket) -> None:
        device_id = websocket.query_params.get("device_id", "")
        authorization = websocket.headers.get("authorization")
        device_token = websocket.headers.get("x-jarvis-device-token")
        if authorization is None and device_token is not None:
            authorization = f"Bearer {device_token}"
        if not app.state.device_manager.authenticate(device_id, authorization):
            # Fail closed before accepting a socket when identity/token configuration is
            # absent or invalid. Tailscale is a network boundary, not a substitute for
            # application authentication.
            await websocket.close(code=1008)
            return
        await app.state.device_manager.serve(websocket, device_id)

    app.add_api_websocket_route("/v1/devices/ws", device_socket)
    app.add_api_websocket_route("/devices/ws", device_socket)
    app.add_api_websocket_route("/device/ws", device_socket)

    async def stream_device_events(websocket: WebSocket) -> None:
        await websocket.accept()
        queue = app.state.events.subscribe()
        receive_task: asyncio.Task[Any] | None = None
        event_task: asyncio.Task[Any] | None = None
        try:
            await websocket.send_json(
                {"type": "connected", "events": app.state.events.list_events(limit=100)}
            )
            receive_task = asyncio.create_task(websocket.receive())
            event_task = asyncio.create_task(queue.get())
            while True:
                done, _ = await asyncio.wait(
                    {receive_task, event_task}, return_when=asyncio.FIRST_COMPLETED
                )
                if receive_task in done:
                    message = receive_task.result()
                    if message.get("type") == "websocket.disconnect":
                        break
                    if message.get("text") == "ping":
                        await websocket.send_json({"type": "pong"})
                    receive_task = asyncio.create_task(websocket.receive())
                if event_task in done:
                    await websocket.send_json(event_task.result())
                    event_task = asyncio.create_task(queue.get())
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            for task in (receive_task, event_task):
                if task is not None:
                    task.cancel()
            if receive_task is not None or event_task is not None:
                await asyncio.gather(
                    *(task for task in (receive_task, event_task) if task is not None),
                    return_exceptions=True,
                )
            app.state.events.unsubscribe(queue)
            with contextlib.suppress(RuntimeError, WebSocketDisconnect):
                await websocket.close()

    # /ws is the concise device URL; the other names are aliases for clients that
    # prefer an events-specific endpoint. /events also supports a WebSocket upgrade.
    app.add_api_websocket_route("/ws", stream_device_events)
    app.add_api_websocket_route("/ws/events", stream_device_events)
    app.add_api_websocket_route("/events/ws", stream_device_events)
    app.add_api_websocket_route("/events", stream_device_events)

    return app


app = create_app()
