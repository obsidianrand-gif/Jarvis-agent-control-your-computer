"""Telegram Bot API channel (official Bot API only)."""

from __future__ import annotations

import hmac
import json
import logging
from typing import Any

from jarvis.notify.channels.base import (
    ChannelConfigurationError,
    ChannelError,
    HTTPChannel,
    debug_log,
    resolve_secret,
)
from jarvis.notify.models import Notification

logger = logging.getLogger(__name__)


class TelegramChannel(HTTPChannel):
    name = "telegram"
    allowed_hosts = {"api.telegram.org"}

    def __init__(
        self,
        bot_token: str | None = None,
        chat_id: str | int | None = None,
        *,
        token: str | None = None,
        client: Any = None,
        api_base: str | None = None,
        webhook_secret: str | None = None,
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
        self.bot_token = resolve_secret(bot_token or token, "JARVIS_TELEGRAM_BOT_TOKEN", self.vault)
        self.chat_id = resolve_secret(
            str(chat_id) if chat_id is not None else None,
            "JARVIS_TELEGRAM_CHAT_ID",
            self.vault,
        )
        self.webhook_secret = resolve_secret(
            webhook_secret, "JARVIS_TELEGRAM_WEBHOOK_SECRET", self.vault
        )
        self.api_base = (api_base or "https://api.telegram.org").rstrip("/")
        if api_base is not None:
            # An operator-supplied compatible endpoint is an explicit configuration;
            # HTTPS and loopback policy still apply.
            self.allowed_hosts = None
        self.hub = hub

    def _destination(self, notification: Notification) -> str:
        destination = notification.recipient
        if destination in {"", "self"}:
            destination = str(self.chat_id or "")
        if not destination or destination == "self":
            raise ChannelConfigurationError("Telegram chat ID is not configured")
        return destination

    async def send(self, notification: Notification) -> str:
        self.validate(notification)
        if not self.bot_token:
            raise ChannelConfigurationError("Telegram bot token is not configured")
        destination = self._destination(notification)
        # The token is deliberately only in the provider URL, never in metadata or
        # logs.  The base HTTP error mapper does not include response bodies.
        url = f"{self.api_base}/bot{self.bot_token}/sendMessage"
        payload: dict[str, Any] = {"chat_id": destination, "text": notification.body}
        if notification.priority == "low":
            payload["disable_notification"] = True
        response = await self.request("POST", url, json=payload)
        result = await self.response_json(response)
        if result.get("ok") is False:
            raise ChannelError("Telegram API rejected the request")
        telegram_result = result.get("result") or {}
        message_id = telegram_result.get("message_id") or notification.idempotency_key
        debug_log(
            logger,
            self.debug,
            "sent",
            channel=self.name,
            status="DELIVERED",
            provider_message_id=str(message_id),
        )
        return str(message_id)

    @staticmethod
    def _header(headers: Any, name: str) -> str | None:
        if hasattr(headers, "get"):
            value = headers.get(name) or headers.get(name.lower())
            if value is not None:
                return str(value)
        return None

    def verify_webhook(self, headers: Any, raw_body: bytes | str = b"") -> bool:
        """Verify Telegram's secret-token header using a constant-time comparison."""
        del raw_body  # Telegram's header scheme does not sign the body.
        if not self.webhook_secret:
            raise ChannelConfigurationError("Telegram webhook secret is not configured")
        supplied = self._header(headers, "X-Telegram-Bot-Api-Secret-Token")
        if supplied is None:
            return False
        return hmac.compare_digest(supplied, self.webhook_secret)

    def handle_webhook(
        self,
        raw_body: bytes | str,
        headers: Any = None,
        *,
        acknowledge: bool = True,
    ) -> list[dict[str, Any]]:
        """Verify and parse an inbound Telegram update into inbox events."""
        if not self.verify_webhook(headers, raw_body):
            raise PermissionError("invalid Telegram webhook secret")
        try:
            payload = json.loads(raw_body)
        except (TypeError, ValueError, UnicodeDecodeError) as exc:
            raise ChannelError("invalid Telegram webhook JSON") from exc
        if not isinstance(payload, dict):
            raise ChannelError("invalid Telegram webhook payload")
        updates = payload.get("updates") or [payload]
        if not isinstance(updates, list):
            raise ChannelError("invalid Telegram webhook updates")
        events: list[dict[str, Any]] = []
        for update in updates:
            if not isinstance(update, dict):
                continue
            message = update.get("message") or update.get("edited_message") or {}
            if not isinstance(message, dict) or not message:
                continue
            chat = message.get("chat") or {}
            if not isinstance(chat, dict):
                chat = {}
            update_id = str(update.get("update_id") or message.get("message_id") or "")
            if not update_id:
                continue
            text = message.get("text") or message.get("caption") or ""
            metadata = message.get("metadata") or {}
            if not isinstance(metadata, dict):
                metadata = {}
            group_id = metadata.get("group_id") or update.get("group_id")
            dedupe_key = metadata.get("dedupe_key") or update.get("dedupe_key")
            event: dict[str, Any] = {
                "id": update_id,
                "direction": "inbound",
                "channel": self.name,
                "source": "telegram_webhook",
                "status": "RECEIVED",
                "provider_message_id": str(message.get("message_id") or update_id),
                "recipient": str(chat.get("id") or ""),
                "body": text,
                "metadata": {"update_id": update_id},
                "group_id": str(group_id) if group_id else None,
            }
            if self.hub is not None:
                event["group_id"] = self.hub.acknowledgment_group(
                    self.name,
                    event["recipient"],
                    group_id=event["group_id"],
                    dedupe_key=dedupe_key,
                )
            if self.hub is not None and self.hub.record_webhook_event(self.name, update_id):
                self.hub.record_inbox(**{key: value for key, value in event.items() if key != "id"})
                group_id = event["group_id"]
                if acknowledge and group_id:
                    self.hub.acknowledge_group(group_id=group_id)
                events.append(event)
            elif self.hub is None:
                events.append(event)
        return events


# A shorter alias is useful to applications that do not need the provider suffix.
TelegramBotChannel = TelegramChannel


__all__ = ["TelegramBotChannel", "TelegramChannel"]
