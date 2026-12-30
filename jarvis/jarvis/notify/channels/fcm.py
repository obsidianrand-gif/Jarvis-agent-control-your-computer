"""Firebase Cloud Messaging push adapter using the official HTTP v1 API."""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import quote

from jarvis.notify.channels.base import (
    ChannelConfigurationError,
    ChannelError,
    HTTPChannel,
    debug_log,
    resolve_secret,
)
from jarvis.notify.models import Notification

logger = logging.getLogger(__name__)


class FCMChannel(HTTPChannel):
    name = "fcm"
    allowed_hosts = {"fcm.googleapis.com"}

    def __init__(
        self,
        project_id: str | None = None,
        access_token: str | None = None,
        *,
        oauth_token: str | None = None,
        client: Any = None,
        fcm_base: str | None = None,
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
        self.project_id = resolve_secret(project_id, "JARVIS_FCM_PROJECT_ID", self.vault)
        self.access_token = resolve_secret(
            access_token or oauth_token, "JARVIS_FCM_ACCESS_TOKEN", self.vault
        ) or resolve_secret(oauth_token, "JARVIS_FCM_OAUTH_TOKEN", self.vault)
        self.fcm_base = (fcm_base or "https://fcm.googleapis.com").rstrip("/")
        if fcm_base is not None:
            self.allowed_hosts = None
        self.hub = hub

    async def send(self, notification: Notification) -> str:
        self.validate(notification)
        if not self.project_id or not self.access_token:
            raise ChannelConfigurationError("FCM project ID or access token is not configured")
        destination = notification.recipient
        if destination in {"", "self"}:
            destination = resolve_secret(None, "JARVIS_FCM_TOKEN", self.vault) or (
                resolve_secret(None, "JARVIS_FCM_DEVICE_TOKEN", self.vault) or ""
            )
        if not destination or destination == "self":
            raise ChannelConfigurationError("FCM device token is not configured")
        if any(char.isspace() or ord(char) < 32 for char in destination):
            raise ValueError("FCM device token contains invalid characters")
        data: dict[str, str] = {}
        for key in ("dedupe_key", "group_id", "priority"):
            value = getattr(notification, key, None)
            if value is not None:
                data[key] = str(value)
        message: dict[str, Any] = {
            "token": destination,
            "notification": {
                "title": str(notification.metadata.get("title") or "JARVIS"),
                "body": notification.body,
            },
        }
        if data:
            message["data"] = data
        url = f"{self.fcm_base}/v1/projects/{quote(self.project_id, safe='')}/messages:send"
        response = await self.request(
            "POST",
            url,
            json={"message": message},
            headers={"Authorization": f"Bearer {self.access_token}"},
        )
        result = await self.response_json(response)
        provider_id = result.get("name")
        if not provider_id:
            raise ChannelError("FCM response did not include a message name")
        debug_log(
            logger,
            self.debug,
            "sent",
            channel=self.name,
            status="SENT",
            provider_message_id=str(provider_id),
        )
        return str(provider_id)


FCMPushChannel = FCMChannel
PushChannel = FCMChannel


__all__ = ["FCMChannel", "FCMPushChannel", "PushChannel"]
