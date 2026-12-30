"""Discord webhook adapter using Discord's official webhook API."""

from __future__ import annotations

import json
import logging
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from jarvis.notify.channels.base import (
    ChannelConfigurationError,
    ChannelError,
    HTTPChannel,
    debug_log,
    resolve_secret,
)
from jarvis.notify.models import Notification

logger = logging.getLogger(__name__)


class DiscordChannel(HTTPChannel):
    name = "discord"
    allowed_hosts = {"discord.com", "discordapp.com", "canary.discord.com"}

    def __init__(
        self,
        webhook_url: str | None = None,
        *,
        client: Any = None,
        public_key: str | None = None,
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
        self.webhook_url = resolve_secret(
            webhook_url, "JARVIS_DISCORD_WEBHOOK_URL", self.vault
        ) or resolve_secret(webhook_url, "JARVIS_DISCORD_WEBHOOK", self.vault)
        self.public_key = resolve_secret(public_key, "JARVIS_DISCORD_PUBLIC_KEY", self.vault)
        self.hub = hub

    def _url(self, notification: Notification) -> str:
        value = notification.recipient
        if value in {"", "self"}:
            value = self.webhook_url or ""
        if not value or value == "self":
            raise ChannelConfigurationError("Discord webhook URL is not configured")
        if not value.startswith(("https://", "http://")):
            raise ChannelConfigurationError("Discord webhook must be an absolute URL")
        # Webhook URLs contain a secret token in their path.  They are used only for
        # the request and are never included in logs or persisted inbox metadata.
        return value

    @staticmethod
    def _with_wait(url: str) -> str:
        parsed = urlsplit(url)
        query = dict(parse_qsl(parsed.query, keep_blank_values=True))
        query["wait"] = "true"
        return urlunsplit(
            (parsed.scheme, parsed.netloc, parsed.path, urlencode(query), parsed.fragment)
        )

    async def send(self, notification: Notification) -> str:
        self.validate(notification)
        url = self._with_wait(self._url(notification))
        response = await self.request(
            "POST",
            url,
            json={"content": notification.body, "allowed_mentions": {"parse": []}},
        )
        result = await self.response_json(response)
        provider_id = result.get("id") or notification.idempotency_key
        debug_log(
            logger,
            self.debug,
            "sent",
            channel=self.name,
            status="PUBLISHED",
            provider_message_id=str(provider_id),
        )
        return str(provider_id)

    @staticmethod
    def _header(headers: Any, name: str) -> str | None:
        if hasattr(headers, "get"):
            value = headers.get(name) or headers.get(name.lower())
            if value is not None:
                return str(value)
        return None

    def verify_webhook(self, raw_body: bytes | str, headers: Any) -> bool:
        """Verify Discord's Ed25519 interaction signature when a public key is set."""
        if not self.public_key:
            raise ChannelConfigurationError("Discord public key is not configured")
        signature = self._header(headers, "X-Signature-Ed25519")
        timestamp = self._header(headers, "X-Signature-Timestamp")
        if not signature or timestamp is None:
            return False
        try:
            from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

            key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(self.public_key))
            body = raw_body.encode("utf-8") if isinstance(raw_body, str) else raw_body
            key.verify(bytes.fromhex(signature), timestamp.encode("utf-8") + body)
            return True
        except (ValueError, TypeError):
            return False
        except Exception:
            # Invalid signatures and malformed keys are both fail-closed.
            return False

    def handle_webhook(
        self,
        raw_body: bytes | str,
        headers: Any = None,
        *,
        acknowledge: bool = True,
    ) -> list[dict[str, Any]]:
        if not self.verify_webhook(raw_body, headers):
            raise PermissionError("invalid Discord webhook signature")
        try:
            payload = json.loads(raw_body)
        except (TypeError, ValueError, UnicodeDecodeError) as exc:
            raise ChannelError("invalid Discord webhook JSON") from exc
        if not isinstance(payload, dict):
            raise ChannelError("invalid Discord webhook payload")
        message = payload.get("message") or payload
        if not isinstance(message, dict):
            raise ChannelError("invalid Discord webhook message")
        event_id = str(message.get("id") or payload.get("id") or "")
        if not event_id:
            return []
        author = message.get("author") or {}
        if not isinstance(author, dict):
            author = {}
        metadata = payload.get("metadata") or {}
        if not isinstance(metadata, dict):
            metadata = {}
        group_id = metadata.get("group_id") or payload.get("group_id")
        dedupe_key = metadata.get("dedupe_key") or payload.get("dedupe_key")
        event = {
            "id": event_id,
            "direction": "inbound",
            "channel": self.name,
            "source": "discord_webhook",
            "status": "RECEIVED",
            "provider_message_id": event_id,
            "recipient": str(author.get("id") or ""),
            "body": message.get("content") or "",
            "group_id": str(group_id) if group_id else None,
            "metadata": {"interaction_type": payload.get("type")},
        }
        if self.hub is not None:
            event["group_id"] = self.hub.acknowledgment_group(
                self.name,
                event["recipient"],
                group_id=event["group_id"],
                dedupe_key=dedupe_key,
            )
        if self.hub is not None:
            if not self.hub.record_webhook_event(self.name, event_id):
                return []
            self.hub.record_inbox(**{key: value for key, value in event.items() if key != "id"})
            if acknowledge and event["group_id"]:
                self.hub.acknowledge_group(group_id=event["group_id"])
        return [event]


DiscordWebhookChannel = DiscordChannel


__all__ = ["DiscordChannel", "DiscordWebhookChannel"]
