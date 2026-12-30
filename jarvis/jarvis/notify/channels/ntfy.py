"""ntfy publish adapter using the official HTTP publish API."""

from __future__ import annotations

import logging
import os
import re
from typing import Any
from urllib.parse import quote

from jarvis.notify.channels.base import (
    ChannelConfigurationError,
    HTTPChannel,
    debug_log,
    resolve_secret,
)
from jarvis.notify.models import Notification

logger = logging.getLogger(__name__)


class NtfyChannel(HTTPChannel):
    name = "ntfy"
    allowed_hosts = {"ntfy.sh"}

    def __init__(
        self,
        topic: str | None = None,
        *,
        token: str | None = None,
        auth_token: str | None = None,
        base_url: str | None = None,
        client: Any = None,
        hub: Any = None,
        debug: bool = False,
        timeout: float = 15.0,
        allow_loopback: bool = False,
        allow_insecure_local: bool = False,
        vault: Any = None,
    ) -> None:
        super().__init__(
            client=client,
            debug=debug,
            timeout=timeout,
            allow_loopback=allow_loopback,
            allow_insecure_local=allow_insecure_local,
            vault=vault,
        )
        self.topic = resolve_secret(topic, "JARVIS_NTFY_TOPIC", self.vault)
        self.token = resolve_secret(
            token or auth_token, "JARVIS_NTFY_TOKEN", self.vault
        ) or resolve_secret(auth_token, "JARVIS_NTFY_AUTH_TOKEN", self.vault)
        self.base_url = (
            base_url
            or os.getenv("JARVIS_NTFY_BASE_URL")
            or os.getenv("JARVIS_NTFY_URL")
            or "https://ntfy.sh"
        ).rstrip("/")
        if (
            base_url is not None
            or os.getenv("JARVIS_NTFY_BASE_URL")
            or os.getenv("JARVIS_NTFY_URL")
        ):
            self.allowed_hosts = None
        self.hub = hub

    def _topic(self, notification: Notification) -> str:
        topic = notification.recipient
        if topic in {"", "self"}:
            topic = self.topic or ""
        if not topic or topic == "self":
            raise ChannelConfigurationError("ntfy topic is not configured")
        if not re.fullmatch(r"[A-Za-z0-9_-]+", topic):
            raise ValueError("ntfy topic contains invalid characters")
        return topic

    async def send(self, notification: Notification) -> str:
        self.validate(notification)
        topic = self._topic(notification)
        headers = {
            "Content-Type": "text/plain; charset=utf-8",
            "Priority": {"low": "4", "normal": "3", "high": "2", "urgent": "1"}.get(
                notification.priority, "3"
            ),
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        subject = notification.metadata.get("title")
        if subject is not None:
            if any(char in str(subject) for char in "\r\n"):
                raise ValueError("ntfy title contains invalid control characters")
            headers["Title"] = str(subject)
        response = await self.request(
            "POST",
            f"{self.base_url}/{quote(topic, safe='')}",
            content=notification.body.encode("utf-8"),
            headers=headers,
        )
        result = await self.response_json(response)
        provider_id = result.get("id") or result.get("message_id") or notification.idempotency_key
        debug_log(
            logger,
            self.debug,
            "sent",
            channel=self.name,
            status="PUBLISHED",
            provider_message_id=str(provider_id),
        )
        return str(provider_id)


NtfyNotificationChannel = NtfyChannel


__all__ = ["NtfyChannel", "NtfyNotificationChannel"]
