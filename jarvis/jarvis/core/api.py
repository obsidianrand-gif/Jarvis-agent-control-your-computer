"""FastAPI control plane and device event stream.

All commands and utterances enter through the agent loop; no route invokes an MCP tool
directly. The default HTTP bind remains localhost-only in deployment configuration.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import logging
import os
import re
import uuid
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
from jarvis.core.memory import MemoryStore, redact_pii
from jarvis.core.models import AuthMethod
from jarvis.core.orchestrator import Orchestrator
from jarvis.core.planner import PlannerUnavailable
from jarvis.core.scheduler import Scheduler, ensure_scheduler_encryption_key
from jarvis.core.vault import default_vault, vault_value
from jarvis.dashboard import mount_dashboard
from jarvis.voice.pipeline import VoicePipeline

_DEFAULT_PLANNER = object()
_LOGGER = logging.getLogger(__name__)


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


class MemoryWriteRequest(BaseModel):
    text: str = Field(min_length=1, max_length=100_000)
    metadata: dict[str, Any] = Field(default_factory=dict)
    session_id: str | None = None
    user_id: str | None = None
    kind: str = "semantic"
    short_term: bool = False
    ttl_seconds: float | None = Field(default=None, gt=0)


class MemoryForgetRequest(BaseModel):
    item_id: str | None = None
    session_id: str | None = None

    def validate_target(self) -> None:
        if not self.item_id and not self.session_id:
            raise HTTPException(status_code=422, detail="item_id or session_id is required")


class MemorySearchRequest(BaseModel):
    query: str = Field(min_length=1, max_length=4000)
    user_id: str | None = None
    session_id: str | None = None
    kind: str | None = None
    limit: int = Field(default=10, ge=1, le=100)
    threshold: float = Field(default=0.0, ge=0, le=1)


class MemoryReadRequest(BaseModel):
    item_id: str | None = None
    session_id: str | None = None
    user_id: str | None = None
    kind: str | None = None
    query: str | None = Field(default=None, max_length=4000)
    limit: int = Field(default=100, ge=1, le=100)


class SchedulerJobRequest(BaseModel):
    job_id: str | None = None
    fire_at: str | None = None
    tool_ref: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    tz: str = "UTC"
    job_type: str = "one_shot"
    cron_expression: str | None = None
    dedupe_key: str | None = None


class ReminderRequest(BaseModel):
    text: str = Field(min_length=1, max_length=100_000)
    fire_at: str
    job_id: str | None = None
    priority: Any = "normal"
    channels: Any = None
    escalate_after_sec: float = Field(default=300, ge=0)
    dedupe_key: str | None = None
    tz: str = "UTC"


class EventIngestRequest(BaseModel):
    event_type: str = Field(min_length=1, max_length=100)
    payload: dict[str, Any] = Field(default_factory=dict)
    now: str | None = None


class NotificationAckRequest(BaseModel):
    id: int | str | None = None
    group_id: str | None = None
    dedupe_key: str | None = None


class ModelRouterSettingsRequest(BaseModel):
    cloud_enabled: bool | None = None
    privacy_mode: bool | None = None
    fast_model: str | None = Field(default=None, min_length=1, max_length=200)
    reasoning_model: str | None = Field(default=None, min_length=1, max_length=200)
    cloud_model: str | None = Field(default=None, max_length=200)
    cloud_provider: str | None = Field(default=None, max_length=100)


_MEMORY_QUESTION = re.compile(
    r"(?i)^\s*(?:"
    r"what(?:'s| is| does| do| did)?\s+(?:you\s+)?remember\b[\s\S]*"
    r"|what(?:'s| is| does| do| did)?\s+(?:you\s+)?know\s+about\s+(?:me|my)\b[\s\S]*"
    r"|tell\s+me\s+(?:what\s+)?(?:you\s+)?remember\b[\s\S]*"
    r"|do\s+you\s+remember\b[\s\S]*"
    r")\s*[?.!]*\s*$"
)
_REMEMBER_COMMAND = re.compile(r"(?i)^\s*remember\s+that\s+(.+?)\s*[.!]?\s*$")
_PERSONAL_FACT = re.compile(r"(?i)^\s*(?:i|i'm|my)\b")


def _result_dict(result: Any) -> dict[str, Any]:
    return jsonable_encoder(result.__dict__)


def _router_settings_dict(settings: Any) -> dict[str, Any]:
    return {
        "cloud_enabled": bool(settings.cloud_enabled),
        "privacy_mode": bool(getattr(settings, "privacy_mode", False)),
        "fast_model": settings.ollama_fast_model,
        "reasoning_model": settings.ollama_reasoning_model,
        "cloud_model": settings.cloud_model or "",
        "cloud_provider": settings.cloud_provider or "",
        "cloud_consent_required": True,
        "cloud_api_key_configured": bool(
            settings.cloud_api_key
            or settings.cloud_api_key_vault_key
            or os.getenv("JARVIS_CLOUD_API_KEY")
        ),
    }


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
    memory: Any = None,
    notification_service: Any = None,
) -> FastAPI:
    """Create an application with optional injected planners/tools for testing."""
    provided_device_manager = device_manager
    memory_instance = memory
    scheduler_instance = scheduler

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        nonlocal memory_instance, scheduler_instance
        settings = get_settings()
        settings.ensure_dirs()
        audit = AuditLog(settings.audit_db_path)
        kill_switch = KillSwitch(
            settings.state_dir / "kill_switch.sqlite",
            default_engaged=settings.default_kill_switch,
        )
        event_broker = events if events is not None else EventBroker()
        selected_bus = bus
        memory_instance = memory
        owns_memory = memory_instance is None
        if memory_instance is None:
            memory_instance = MemoryStore(settings=settings)
        scheduler_instance = scheduler
        owns_scheduler = scheduler_instance is None
        if scheduler_instance is None:
            scheduler_path = settings.scheduler_db_path or (settings.state_dir / "scheduler.sqlite")
            scheduler_vault = None
            scheduler_key = settings.scheduler_encryption_key
            if scheduler_key is None and settings.vault_encryption_key:
                scheduler_vault = default_vault(settings.vault_path, settings.vault_encryption_key)
            elif scheduler_key is None:
                scheduler_key = ensure_scheduler_encryption_key(scheduler_path.with_suffix(".key"))
            scheduler_instance = Scheduler(
                scheduler_path,
                notification_service=notification_service,
                vault=scheduler_vault,
                encryption_key=scheduler_key,
            )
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
        attach_orchestrator = getattr(scheduler_instance, "attach_orchestrator", None)
        if callable(attach_orchestrator):
            attach_orchestrator(orchestrator)
        attach_notifier = getattr(scheduler_instance, "attach_notifier", None)
        if notification_service is not None and callable(attach_notifier):
            attach_notifier(notification_service)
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
        app.state.memory = memory_instance
        app.state.notification_service = notification_service
        app.state.device_manager = manager_instance
        app.state.events = event_broker
        app.state.event_broker = event_broker
        app.state.orchestrator = orchestrator
        app.state.agent = orchestrator.agent
        app.state.policy_gate = orchestrator.gate
        app.state.authenticator = orchestrator.gate.authenticator
        app.state.planner = orchestrator.planner
        app.state.voice_pipeline = voice_pipeline if voice_pipeline is not None else VoicePipeline()
        if owns_scheduler and settings.scheduler_enabled:
            await scheduler_instance.start_background(settings.scheduler_poll_seconds)
        try:
            yield
        finally:
            if owns_scheduler:
                stop_scheduler = getattr(scheduler_instance, "stop_background", None)
                if callable(stop_scheduler):
                    await stop_scheduler()
            await manager_instance.close()
            orchestrator.close()
            audit.close()
            kill_switch.close()
            if owns_memory:
                memory_instance.close()
            if owns_scheduler:
                scheduler_instance.close()

    app = FastAPI(title="JARVIS Control Plane", version="0.0.1", lifespan=lifespan)
    mount_dashboard(app)

    async def run_text(
        text: str, session_id: str | None, context: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        sid = session_id or uuid.uuid4().hex
        context = context or {}
        user_id = str(context.get("user_id") or "local")
        if _MEMORY_QUESTION.fullmatch(text):
            rows = memory_instance.recall_about_me(
                query=text, user_id=user_id, session_id=sid, limit=10
            )
            response = memory_instance.format_recall(rows)
            return {
                "session_id": sid,
                "status": "COMPLETED",
                "ok": True,
                "results": [],
                "pending_confirmation": None,
                "spoken_response": response,
                "response": response,
                "events": [],
                "steps_executed": 0,
                "memory": redact_pii(rows),
                "memory_count": len(rows),
            }
        remember_match = _REMEMBER_COMMAND.fullmatch(text)
        if remember_match and remember_match.group(1).strip():
            fact = remember_match.group(1).strip()
            try:
                item_id = memory_instance.write_long_term(
                    fact,
                    {"source": "utterance"},
                    kind="episodic",
                    user_id=user_id,
                    session_id=sid,
                )
            except Exception as exc:
                raise HTTPException(
                    status_code=503, detail=f"memory write failed: {type(exc).__name__}"
                ) from exc
            response = "I'll remember that."
            return {
                "session_id": sid,
                "status": "COMPLETED",
                "ok": True,
                "results": [],
                "pending_confirmation": None,
                "spoken_response": response,
                "response": response,
                "events": [],
                "steps_executed": 0,
                "memory_id": item_id,
            }
        # Personal statements become episodic memories; commands and questions do
        # not.  This is best-effort because an embedding outage must not disable the
        # rest of the agent loop.  The text is redacted by the memory layer before
        # either embedding or persistence.
        if _PERSONAL_FACT.match(text) and "?" not in text and len(text.strip()) > 2:
            try:
                memory_instance.write_long_term(
                    text,
                    {"source": "utterance"},
                    kind="episodic",
                    user_id=user_id,
                    session_id=sid,
                )
            except Exception:
                _LOGGER.debug("episodic memory is unavailable", exc_info=True)
        # Session history is bounded and never requires an embedding call.  It is
        # best-effort so an unavailable memory backend cannot disable tool commands.
        try:
            memory_instance.write_session(sid, text, {"source": "utterance", "user_id": user_id})
        except Exception:
            _LOGGER.debug("session memory is unavailable", exc_info=True)
        if app.state.orchestrator.planner is None:
            raise HTTPException(status_code=501, detail="No planner is configured")
        try:
            outcome = await app.state.orchestrator.handle_utterance(
                text, session_id=sid, context=context
            )
        except PlannerUnavailable as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except NotImplementedError as exc:
            raise HTTPException(status_code=501, detail=str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        return _outcome_dict(app, outcome)

    @app.post("/v1/memory/write")
    @app.post("/memory/write")
    async def memory_write(req: MemoryWriteRequest) -> dict[str, Any]:
        short_term = req.short_term or req.kind == "session"
        if short_term and not req.session_id:
            raise HTTPException(status_code=422, detail="session_id is required for session memory")
        try:
            item_id = memory_instance.add(
                req.text,
                req.metadata,
                session_id=req.session_id,
                user_id=req.user_id,
                kind="session" if short_term else req.kind,
                ttl_seconds=req.ttl_seconds,
                short_term=short_term,
            )
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(
                status_code=503, detail=f"memory write failed: {type(exc).__name__}"
            ) from exc
        return {"id": item_id, "memory_id": item_id, "status": "COMPLETED"}

    async def _memory_read(req: MemoryReadRequest) -> dict[str, Any]:
        try:
            if req.item_id:
                row = memory_instance.read(req.item_id, session_id=req.session_id)
                if row is None:
                    raise HTTPException(status_code=404, detail="memory not found")
                return {"memory": redact_pii(row), "item": redact_pii(row)}
            if req.query:
                rows = memory_instance.search(
                    req.query,
                    user_id=req.user_id or "local",
                    session_id=req.session_id,
                    kind=req.kind,
                    limit=req.limit,
                )
            elif req.session_id:
                rows = memory_instance.read_session(req.session_id, limit=req.limit)
            else:
                rows = memory_instance.read(
                    user_id=req.user_id or "local", kind=req.kind, limit=req.limit
                )
        except HTTPException:
            raise
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(
                status_code=503, detail=f"memory read failed: {type(exc).__name__}"
            ) from exc
        rows = redact_pii(list(rows))
        return {"items": rows, "memories": rows, "count": len(rows)}

    @app.post("/v1/memory/read")
    @app.post("/memory/read")
    async def memory_read_post(req: MemoryReadRequest | None = None) -> dict[str, Any]:
        return await _memory_read(req or MemoryReadRequest())

    @app.get("/v1/memory/read")
    @app.get("/memory/read")
    async def memory_read_get(
        item_id: str | None = None,
        session_id: str | None = None,
        user_id: str | None = None,
        kind: str | None = None,
        query: str | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        return await _memory_read(
            MemoryReadRequest(
                item_id=item_id,
                session_id=session_id,
                user_id=user_id,
                kind=kind,
                query=query,
                limit=limit,
            )
        )

    @app.get("/v1/memory")
    @app.get("/memory")
    async def memory_list(
        item_id: str | None = None,
        session_id: str | None = None,
        user_id: str | None = None,
        kind: str | None = None,
        query: str | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        return await _memory_read(
            MemoryReadRequest(
                item_id=item_id,
                session_id=session_id,
                user_id=user_id,
                kind=kind,
                query=query,
                limit=limit,
            )
        )

    @app.post("/v1/memory/search")
    @app.post("/memory/search")
    async def memory_search_post(req: MemorySearchRequest) -> dict[str, Any]:
        try:
            rows = memory_instance.search(
                req.query,
                user_id=req.user_id or "local",
                session_id=req.session_id,
                kind=req.kind,
                limit=req.limit,
                threshold=req.threshold,
            )
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(
                status_code=503, detail=f"memory search failed: {type(exc).__name__}"
            ) from exc
        rows = redact_pii(list(rows))
        return {"items": rows, "memories": rows, "count": len(rows)}

    @app.get("/v1/memory/search")
    @app.get("/memory/search")
    async def memory_search_get(
        query: str,
        user_id: str | None = None,
        session_id: str | None = None,
        kind: str | None = None,
        limit: int = 10,
        threshold: float = 0.0,
    ) -> dict[str, Any]:
        return await memory_search_post(
            MemorySearchRequest(
                query=query,
                user_id=user_id,
                session_id=session_id,
                kind=kind,
                limit=limit,
                threshold=threshold,
            )
        )

    @app.get("/v1/memory/recall")
    @app.get("/memory/recall")
    async def memory_recall(
        query: str = "",
        session_id: str | None = None,
        user_id: str | None = None,
        limit: int = 10,
    ) -> dict[str, Any]:
        try:
            rows = memory_instance.recall_about_me(
                query=query,
                user_id=user_id or "local",
                session_id=session_id,
                limit=limit,
            )
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        rows = redact_pii(rows)
        response = memory_instance.format_recall(rows)
        return {
            "items": rows,
            "memories": rows,
            "count": len(rows),
            "response": response,
            "spoken_response": response,
        }

    @app.post("/v1/memory/forget")
    @app.post("/memory/forget")
    @app.delete("/v1/memory/forget")
    @app.delete("/memory/forget")
    async def memory_forget(req: MemoryForgetRequest) -> dict[str, Any]:
        req.validate_target()
        try:
            removed = memory_instance.forget(req.item_id, session_id=req.session_id)
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {
            "forgotten": removed,
            "deleted": removed,
            "status": "COMPLETED" if removed else "NOT_FOUND",
        }

    @app.delete("/v1/memory/{item_id}")
    @app.delete("/memory/{item_id}")
    async def memory_delete(item_id: str) -> dict[str, Any]:
        return await memory_forget(MemoryForgetRequest(item_id=item_id))

    @app.post("/v1/scheduler/jobs")
    @app.post("/scheduler/jobs")
    async def scheduler_create_job(req: SchedulerJobRequest) -> dict[str, Any]:
        try:
            job_id = scheduler_instance.schedule(
                job_id=req.job_id,
                fire_at=req.fire_at,
                tool_ref=req.tool_ref,
                arguments=req.arguments,
                tz=req.tz,
                job_type=req.job_type,
                cron_expression=req.cron_expression,
                dedupe_key=req.dedupe_key,
            )
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(
                status_code=503, detail=f"scheduler write failed: {type(exc).__name__}"
            ) from exc
        return {"job_id": job_id, "status": "PENDING"}

    @app.get("/v1/scheduler/jobs")
    @app.get("/scheduler/jobs")
    async def scheduler_list_jobs() -> dict[str, Any]:
        jobs = scheduler_instance.list_jobs()
        return {"jobs": jobs, "count": len(jobs)}

    @app.post("/v1/scheduler/reminders")
    @app.post("/scheduler/reminders")
    async def scheduler_create_reminder(req: ReminderRequest) -> dict[str, Any]:
        try:
            job_id = scheduler_instance.remind(
                req.text,
                req.fire_at,
                job_id=req.job_id,
                priority=req.priority,
                channels=req.channels,
                escalate_after_sec=req.escalate_after_sec,
                dedupe_key=req.dedupe_key,
                tz=req.tz,
            )
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(
                status_code=503, detail=f"scheduler write failed: {type(exc).__name__}"
            ) from exc
        return {"job_id": job_id, "reminder_id": job_id, "status": "PENDING"}

    @app.post("/v1/scheduler/cron")
    @app.post("/scheduler/cron")
    async def scheduler_create_cron(req: SchedulerJobRequest) -> dict[str, Any]:
        if not req.cron_expression:
            raise HTTPException(status_code=422, detail="cron_expression is required")
        req.job_type = "cron"
        return await scheduler_create_job(req)

    @app.post("/v1/scheduler/calendar")
    @app.post("/scheduler/calendar")
    async def scheduler_create_calendar(req: dict[str, Any]) -> dict[str, Any]:
        try:
            job_id = scheduler_instance.schedule_calendar(req)
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(
                status_code=503, detail=f"calendar write failed: {type(exc).__name__}"
            ) from exc
        return {"job_id": job_id, "reminder_id": job_id, "status": "PENDING"}

    @app.post("/v1/scheduler/run")
    @app.post("/scheduler/run")
    async def scheduler_run(now: str | None = None) -> dict[str, Any]:
        try:
            return await scheduler_instance.run_once(now)
        except Exception as exc:
            raise HTTPException(
                status_code=503, detail=f"scheduler run failed: {type(exc).__name__}"
            ) from exc

    @app.delete("/v1/scheduler/jobs/{job_id}")
    @app.delete("/scheduler/jobs/{job_id}")
    async def scheduler_cancel_job(job_id: str) -> dict[str, Any]:
        cancelled = scheduler_instance.cancel(job_id)
        return {"job_id": job_id, "cancelled": cancelled}

    @app.post("/v1/scheduler/rules")
    @app.post("/scheduler/rules")
    async def scheduler_create_rule(req: dict[str, Any]) -> dict[str, Any]:
        try:
            rule_id = scheduler_instance.add_rule(req)
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(
                status_code=503, detail=f"rule write failed: {type(exc).__name__}"
            ) from exc
        return {"rule_id": rule_id, "status": "ENABLED"}

    @app.get("/v1/scheduler/rules")
    @app.get("/scheduler/rules")
    async def scheduler_list_rules() -> dict[str, Any]:
        rules = redact_pii(scheduler_instance.list_rules())
        return {"rules": rules, "count": len(rules)}

    @app.delete("/v1/scheduler/rules/{rule_id}")
    @app.delete("/scheduler/rules/{rule_id}")
    async def scheduler_cancel_rule(rule_id: str) -> dict[str, Any]:
        cancelled = scheduler_instance.cancel_rule(rule_id)
        return {"rule_id": rule_id, "cancelled": cancelled}

    @app.post("/v1/events/ingest")
    @app.post("/v1/device-events")
    async def ingest_event(req: EventIngestRequest) -> dict[str, Any]:
        try:
            results = await scheduler_instance.handle_event(
                req.event_type, req.payload, now=req.now
            )
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(
                status_code=503, detail=f"event processing failed: {type(exc).__name__}"
            ) from exc
        return {"results": results, "count": len(results)}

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

    @app.get("/v1/dashboard/audit")
    @app.get("/v1/audit/events")
    async def dashboard_audit(limit: int = 100) -> dict[str, Any]:
        events = app.state.audit.list_events(limit=limit)
        ok, count, error = app.state.audit.verify()
        return {
            "events": events,
            "count": len(events),
            "audit_count": count,
            "ok": ok,
            "error": error,
        }

    @app.get("/v1/dashboard/tools")
    async def dashboard_tools() -> dict[str, Any]:
        from jarvis.core.policy import DEFAULT_TOOL_RISK

        servers = set(getattr(app.state.bus, "_servers", {}))
        tools = [
            {
                "name": name,
                "risk": risk.value,
                "enabled": any(
                    name == server or name.startswith(f"{server}.") for server in servers
                ),
                "server": name.split(".", 1)[0],
            }
            for name, risk in sorted(DEFAULT_TOOL_RISK.items())
        ]
        return {"tools": tools, "mcp_servers": sorted(servers)}

    @app.get("/v1/dashboard/secrets")
    async def dashboard_secrets() -> dict[str, Any]:
        settings = app.state.settings
        variables = {
            "Telegram bot token": "JARVIS_TELEGRAM_BOT_TOKEN",
            "SMS provider credentials": "JARVIS_TWILIO_AUTH_TOKEN",
            "SMTP password": "JARVIS_SMTP_PASSWORD",
            "WhatsApp access token": "JARVIS_WHATSAPP_ACCESS_TOKEN",
            "Device API token": "JARVIS_DEVICE_API_TOKEN",
        }
        configured = {
            "Cloud planner API key": _router_settings_dict(settings)["cloud_api_key_configured"],
            "Vault encryption key": bool(settings.vault_encryption_key),
            "Scheduler encryption key": bool(settings.scheduler_encryption_key),
            **{label: bool(os.getenv(variable)) for label, variable in variables.items()},
            "Device API token": bool(settings.device_api_token),
        }
        if settings.device_token_vault_key:
            configured["Device API token"] = True
        return {
            "secrets": [
                {
                    "name": name,
                    "configured": bool(value),
                    "value": "••••••••" if value else None,
                }
                for name, value in sorted(configured.items())
            ]
        }

    @app.get("/v1/notifications/inbox")
    @app.get("/v1/inbox")
    async def notification_inbox(
        limit: int = 100,
        channel: str | None = None,
        include_body: bool = False,
        debug: bool = False,
    ) -> dict[str, Any]:
        from jarvis.notify.hub import NotificationHub

        hub = NotificationHub(app.state.settings.outbox_db_path)
        try:
            messages = hub.timeline(
                limit=limit,
                channel=channel,
                include_body=include_body,
                debug=debug,
            )
        finally:
            hub.close()
        return {"messages": messages, "count": len(messages)}

    @app.post("/v1/notifications/ack")
    @app.post("/v1/inbox/ack")
    async def notification_ack(req: NotificationAckRequest) -> dict[str, Any]:
        from jarvis.notify.hub import NotificationHub

        if not req.group_id and not req.dedupe_key and req.id is None:
            raise HTTPException(status_code=422, detail="id, group_id, or dedupe_key is required")
        hub = NotificationHub(app.state.settings.outbox_db_path)
        try:
            group_id = req.group_id
            if group_id is None and req.id is not None:
                message = next(
                    (
                        item
                        for item in hub.timeline(limit=1000)
                        if str(item.get("id")) == str(req.id)
                    ),
                    None,
                )
                group_id = message.get("group_id") if message else None
            if group_id is None and req.dedupe_key is None:
                raise HTTPException(status_code=404, detail="notification group not found")
            group = hub.acknowledge_group(group_id=group_id, dedupe_key=req.dedupe_key)
        finally:
            hub.close()
        if group is None:
            raise HTTPException(status_code=404, detail="notification group not found")
        return {
            "acknowledged": True,
            "group_id": group["id"],
            "status": group["status"],
        }

    @app.get("/v1/settings/model-router")
    @app.get("/v1/settings/router")
    async def get_model_router_settings() -> dict[str, Any]:
        return _router_settings_dict(app.state.settings)

    @app.post("/v1/settings/model-router")
    @app.post("/v1/settings/router")
    async def update_model_router_settings(req: ModelRouterSettingsRequest) -> dict[str, Any]:
        settings = app.state.settings
        values = req.model_dump(exclude_unset=True)
        for field in ("cloud_enabled", "privacy_mode", "fast_model", "reasoning_model"):
            if field in values and values[field] is None:
                raise HTTPException(status_code=422, detail=f"{field} cannot be null")
        for field in ("fast_model", "reasoning_model", "cloud_model", "cloud_provider"):
            if field not in values or values[field] is None:
                continue
            value = str(values[field]).strip()
            if not value:
                if field in {"cloud_model", "cloud_provider"}:
                    values[field] = None
                    continue
                raise HTTPException(status_code=422, detail=f"{field} cannot be empty")
            values[field] = value
        provider = values.get("cloud_provider", settings.cloud_provider)
        if provider and str(provider).lower() not in {
            "openai",
            "openai_compatible",
            "openai-compatible",
            "anthropic",
        }:
            raise HTTPException(status_code=422, detail="unsupported cloud_provider")
        cloud_enabled = values.get("cloud_enabled", settings.cloud_enabled)
        privacy_mode = values.get("privacy_mode", getattr(settings, "privacy_mode", False))
        cloud_provider = values.get("cloud_provider", settings.cloud_provider)
        cloud_model = values.get("cloud_model", settings.cloud_model)
        if cloud_enabled and not privacy_mode and (not cloud_provider or not cloud_model):
            raise HTTPException(
                status_code=422,
                detail="cloud routing requires both cloud_provider and cloud_model",
            )
        for field, value in values.items():
            if field == "fast_model":
                settings.ollama_fast_model = value
            elif field == "reasoning_model":
                settings.ollama_reasoning_model = value
            elif field == "cloud_model":
                settings.cloud_model = value or None
            elif field == "cloud_provider":
                settings.cloud_provider = value or None
            else:
                setattr(settings, field, value)
        planner = app.state.orchestrator.planner
        if hasattr(planner, "route"):
            for attribute, field in (
                ("fast_model", "ollama_fast_model"),
                ("reasoning_model", "ollama_reasoning_model"),
                ("cloud_model", "cloud_model"),
            ):
                if hasattr(planner, attribute):
                    setattr(planner, attribute, getattr(settings, field))
        return _router_settings_dict(settings)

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
            resume = getattr(app.state.scheduler, "resume_confirmation", None)
            if callable(resume):
                outcome = await resume(
                    confirmation_id,
                    confirmed=req.confirmed,
                    auth_method=auth_method,
                    credential=credential,
                )
            else:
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
