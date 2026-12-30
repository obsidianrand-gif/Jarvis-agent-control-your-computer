"""Mountable, signature-verified provider webhook routes.

Mount this router behind the control plane's HTTPS/authentication policy.  The
routes return only an event count; inbound message bodies remain in the local
inbox and are never copied into webhook responses or logs.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse

from jarvis.notify.channels import create_channel
from jarvis.notify.channels.base import ChannelError
from jarvis.notify.hub import NotificationHub


def _http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, PermissionError):
        return HTTPException(status_code=403, detail="invalid webhook signature")
    return HTTPException(status_code=400, detail="invalid webhook payload")


def create_webhook_router(
    hub: NotificationHub, channels: dict[str, Any] | None = None
) -> APIRouter:
    """Create WhatsApp, Telegram, and Discord callback routes for an app."""
    router = APIRouter(prefix="/webhooks", tags=["notifications"])
    adapters = dict(channels or {})

    def channel(name: str) -> Any:
        if name not in adapters:
            adapters[name] = create_channel(name, hub=hub)
        return adapters[name]

    @router.get("/whatsapp", include_in_schema=False)
    async def whatsapp_verification(
        mode: str = Query(alias="hub.mode"),
        token: str = Query(alias="hub.verify_token"),
        challenge: str = Query(alias="hub.challenge"),
    ) -> PlainTextResponse:
        try:
            verified = channel("whatsapp").verify_webhook_token(mode, token, challenge)
        except (PermissionError, ChannelError, ValueError) as exc:
            raise _http_error(exc) from exc
        return PlainTextResponse(verified)

    @router.post("/whatsapp", include_in_schema=False)
    async def whatsapp_callback(request: Request) -> dict[str, Any]:
        try:
            events = channel("whatsapp").handle_webhook(await request.body(), request.headers)
        except (PermissionError, ChannelError, ValueError, TypeError) as exc:
            raise _http_error(exc) from exc
        return {"ok": True, "received": len(events)}

    @router.post("/telegram", include_in_schema=False)
    async def telegram_callback(request: Request) -> dict[str, Any]:
        try:
            events = channel("telegram").handle_webhook(await request.body(), request.headers)
        except (PermissionError, ChannelError, ValueError, TypeError) as exc:
            raise _http_error(exc) from exc
        return {"ok": True, "received": len(events)}

    @router.post("/discord", include_in_schema=False)
    async def discord_callback(request: Request) -> dict[str, Any]:
        try:
            events = channel("discord").handle_webhook(await request.body(), request.headers)
        except (PermissionError, ChannelError, ValueError, TypeError) as exc:
            raise _http_error(exc) from exc
        return {"ok": True, "received": len(events)}

    return router


__all__ = ["create_webhook_router"]
