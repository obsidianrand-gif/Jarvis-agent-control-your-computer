"""Meta WhatsApp Business Cloud API channel.

WARNING: use only Meta's official WhatsApp Business Cloud API.  Unofficial
WhatsApp Web libraries (for example whatsapp-web.js), browser automation,
scraping, session tokens, and unofficial gateways are intentionally unsupported.
They can violate Meta's terms and expose the user's account/session.

Prerequisites are an approved Meta developer app with the WhatsApp Cloud API
product, a Meta Business Portfolio, a registered WhatsApp phone number and
PHONE_NUMBER_ID, a permanent access token, webhook verification/signature
configuration, recipient opt-in, and Meta-approved templates for proactive
messages outside the 24-hour customer-service window.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import time
from typing import Any

from jarvis.notify.channels.base import (
    ChannelConfigurationError,
    ChannelError,
    ChannelRateLimitError,
    HTTPChannel,
    debug_log,
    resolve_secret,
)
from jarvis.notify.models import Notification

logger = logging.getLogger(__name__)


# WARNING: Never substitute whatsapp-web.js, WhatsApp Web scraping, browser
# automation, session tokens, or an unofficial gateway for this Cloud API adapter.
class WhatsAppCloudChannel(HTTPChannel):
    name = "whatsapp"
    allowed_hosts = {"graph.facebook.com"}

    def __init__(
        self,
        access_token: str | None = None,
        phone_number_id: str | None = None,
        api_version: str | None = None,
        *,
        token: str | None = None,
        phone_id: str | None = None,
        app_secret: str | None = None,
        verify_token: str | None = None,
        approved_templates: Any = None,
        client: Any = None,
        graph_base: str | None = None,
        hub: Any = None,
        opt_in_store: Any = None,
        require_opt_in: bool = True,
        require_service_window: bool = False,
        rate_limit_seconds: float = 6.0,
        clock: Any = time.time,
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
        self.access_token = resolve_secret(
            access_token or token, "JARVIS_WHATSAPP_ACCESS_TOKEN", self.vault
        )
        phone_number = phone_number_id or phone_id
        self.phone_number_id = resolve_secret(
            str(phone_number) if phone_number is not None else None,
            "JARVIS_WHATSAPP_PHONE_NUMBER_ID",
            self.vault,
        )
        self.api_version = (
            api_version or os.getenv("JARVIS_WHATSAPP_API_VERSION") or "v21.0"
        ).strip("/")
        self.app_secret = resolve_secret(app_secret, "JARVIS_WHATSAPP_APP_SECRET", self.vault)
        self.verify_token = resolve_secret(verify_token, "JARVIS_WHATSAPP_VERIFY_TOKEN", self.vault)
        self.graph_base = (graph_base or "https://graph.facebook.com").rstrip("/")
        if graph_base is not None:
            self.allowed_hosts = None
        self.hub = hub
        self.opt_in_store = opt_in_store
        self.require_opt_in = require_opt_in
        self.require_service_window = require_service_window
        self.rate_limit_seconds = max(0.0, float(rate_limit_seconds))
        self.clock = clock
        self._opt_ins: set[str] = set()
        self._last_sent: dict[str, float] = {}
        self._rate_lock = asyncio.Lock()
        self.approved_templates = self._load_templates(approved_templates)

    @staticmethod
    def _load_templates(value: Any) -> dict[str, dict[str, Any]]:
        if value is None:
            value = os.getenv("JARVIS_WHATSAPP_APPROVED_TEMPLATES", "")
        if not value:
            return {}
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except ValueError:
                value = [item.strip() for item in value.split(",") if item.strip()]
        if isinstance(value, (list, tuple, set)):
            normalized: dict[str, Any] = {}
            for item in value:
                if isinstance(item, dict) and item.get("name"):
                    normalized[str(item["name"])] = item
                else:
                    normalized[str(item)] = {}
            value = normalized
        if not isinstance(value, dict):
            raise ChannelConfigurationError("approved WhatsApp templates must be a mapping or list")
        templates: dict[str, dict[str, Any]] = {}
        for name, configuration in value.items():
            if isinstance(configuration, dict):
                if configuration.get("approved") is False or configuration.get("status") not in {
                    None,
                    "approved",
                    "APPROVED",
                }:
                    continue
                templates[str(name)] = dict(configuration)
            elif configuration:
                templates[str(name)] = {}
        return templates

    @staticmethod
    def normalize_phone(recipient: str) -> str:
        value = re.sub(r"[\s()-]", "", recipient)
        if not value.startswith("+"):
            value = "+" + value.lstrip("+")
        if not re.fullmatch(r"\+[1-9]\d{7,14}", value):
            raise ValueError("WhatsApp recipient must be an E.164 phone number")
        return value

    def _destination(self, notification: Notification) -> str:
        destination = notification.recipient
        if destination in {"", "self"}:
            destination = os.getenv("JARVIS_WHATSAPP_TO") or os.getenv(
                "JARVIS_WHATSAPP_RECIPIENT", ""
            )
        if not destination or destination == "self":
            raise ChannelConfigurationError("WhatsApp recipient phone number is not configured")
        return self.normalize_phone(destination)

    def _is_opted_in(self, recipient: str) -> bool:
        if self.opt_in_store is not None:
            return bool(self.opt_in_store.is_opted_in(self.name, recipient))
        if self.hub is not None:
            return bool(self.hub.is_opted_in(self.name, recipient))
        return recipient in self._opt_ins

    def grant_opt_in(self, recipient: str) -> None:
        destination = self.normalize_phone(recipient)
        if self.opt_in_store is not None:
            self.opt_in_store.grant_opt_in(self.name, destination)
        elif self.hub is not None:
            self.hub.grant_opt_in(self.name, destination)
        else:
            self._opt_ins.add(destination)

    def revoke_opt_in(self, recipient: str) -> None:
        destination = self.normalize_phone(recipient)
        if self.opt_in_store is not None:
            self.opt_in_store.revoke_opt_in(self.name, destination)
        elif self.hub is not None:
            self.hub.revoke_opt_in(self.name, destination)
        else:
            self._opt_ins.discard(destination)

    check_opt_in = _is_opted_in

    def _template(self, notification: Notification) -> tuple[str, dict[str, Any]] | None:
        raw = notification.template or notification.metadata.get("template")
        if raw is None:
            return None
        if isinstance(raw, dict):
            name = str(raw.get("name") or "")
            supplied = dict(raw)
        else:
            name = str(raw)
            supplied = dict(notification.metadata.get("template_config") or {})
        if not name or name not in self.approved_templates:
            raise ChannelConfigurationError("WhatsApp template is not Meta-approved")
        approved = self.approved_templates[name]
        # Only known template fields are sent; arbitrary metadata cannot turn into
        # provider credentials or unexpected payload fields.
        language = supplied.get("language") or approved.get("language") or {"code": "en"}
        components = supplied.get("components", approved.get("components", []))
        return name, {"language": language, "components": components}

    async def _check_rate_limit(self, recipient: str) -> None:
        async with self._rate_lock:
            now = float(self.clock())
            if self.hub is not None:
                retry_after = self.hub.rate_limit_retry_after(
                    self.name,
                    recipient,
                    interval=self.rate_limit_seconds,
                    now=now,
                )
            else:
                previous = self._last_sent.get(recipient)
                retry_after = (
                    max(0.0, self.rate_limit_seconds - (now - previous))
                    if previous is not None
                    else 0.0
                )
            if retry_after > 0:
                raise ChannelRateLimitError(
                    "WhatsApp per-user six-second rate limit",
                    retry_after=retry_after,
                )
            # Reserve the slot before the network call so concurrent retries cannot
            # bypass the per-user limit. Failed attempts still count as attempts.
            if self.hub is not None:
                self.hub.record_rate_limit(self.name, recipient, now=now)
            else:
                self._last_sent[recipient] = now

    async def send(self, notification: Notification) -> str:
        self.validate(notification)
        if not self.access_token or not self.phone_number_id:
            raise ChannelConfigurationError("WhatsApp Cloud API credentials are not configured")
        destination = self._destination(notification)
        if self.require_opt_in and not self._is_opted_in(destination):
            raise ChannelError("WhatsApp recipient has not opted in")
        template = self._template(notification)
        metadata = notification.metadata
        if (
            self.require_service_window
            and not template
            and not metadata.get("within_service_window", False)
        ):
            raise ChannelError("WhatsApp free-form message requires the 24-hour service window")
        await self._check_rate_limit(destination)
        if template:
            name, template_config = template
            payload: dict[str, Any] = {
                "to": destination,
                "type": "template",
                "template": {"name": name, **template_config},
            }
        else:
            payload = {"to": destination, "type": "text", "text": {"body": notification.body}}
        url = f"{self.graph_base}/{self.api_version}/{self.phone_number_id}/messages"
        response = await self.request(
            "POST",
            url,
            json=payload,
            headers={"Authorization": f"Bearer {self.access_token}"},
        )
        result = await self.response_json(response)
        messages = result.get("messages") or []
        provider_id = messages[0].get("id") if messages and isinstance(messages[0], dict) else None
        if not provider_id:
            raise ChannelError("WhatsApp API response did not include a message ID")
        debug_log(
            logger,
            self.debug,
            "sent",
            channel=self.name,
            status="SENT",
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

    def verify_signature(self, raw_body: bytes | str, headers: Any) -> bool:
        """Verify Meta's X-Hub-Signature-256 HMAC over the exact raw body."""
        if not self.app_secret:
            raise ChannelConfigurationError("WhatsApp app secret is not configured")
        supplied = self._header(headers, "X-Hub-Signature-256")
        if not supplied:
            return False
        body = raw_body.encode("utf-8") if isinstance(raw_body, str) else raw_body
        expected = "sha256=" + hmac.new(self.app_secret.encode(), body, hashlib.sha256).hexdigest()
        return hmac.compare_digest(supplied, expected)

    def verify_webhook_token(self, mode: str, token: str, challenge: str) -> str:
        """Handle Meta's GET webhook verification handshake."""
        if not self.verify_token:
            raise ChannelConfigurationError("WhatsApp webhook verify token is not configured")
        if mode != "subscribe" or not hmac.compare_digest(token, self.verify_token):
            raise PermissionError("invalid WhatsApp webhook verification")
        return challenge

    @staticmethod
    def _event_id(value: dict[str, Any], kind: str) -> str:
        identifier = value.get("id") or value.get("message_id") or ""
        if kind == "status":
            # Status callbacks can reuse the message ID; include status/timestamp.
            identifier = "|".join(str(value.get(key, "")) for key in ("id", "status", "timestamp"))
        return str(identifier)

    def _webhook_group(self, value: dict[str, Any], item: dict[str, Any]) -> str | None:
        context = item.get("context") or {}
        metadata = item.get("metadata") or {}
        if not isinstance(context, dict):
            context = {}
        if not isinstance(metadata, dict):
            metadata = {}
        group_id = (
            context.get("group_id")
            or metadata.get("group_id")
            or value.get("group_id")
            or item.get("group_id")
        )
        dedupe_key = metadata.get("dedupe_key") or value.get("dedupe_key")
        if not group_id and dedupe_key and self.hub is not None:
            group = self.hub.get_group(dedupe_key=str(dedupe_key))
            group_id = group["id"] if group else None
        return str(group_id) if group_id else None

    def handle_webhook(
        self,
        raw_body: bytes | str,
        headers: Any = None,
        *,
        acknowledge: bool = True,
    ) -> list[dict[str, Any]]:
        """Verify and parse Meta message/delivery-status callbacks."""
        if not self.verify_signature(raw_body, headers):
            raise PermissionError("invalid WhatsApp webhook signature")
        try:
            payload = json.loads(raw_body)
        except (TypeError, ValueError, UnicodeDecodeError) as exc:
            raise ChannelError("invalid WhatsApp webhook JSON") from exc
        if not isinstance(payload, dict):
            raise ChannelError("invalid WhatsApp webhook payload")
        entries = payload.get("entry") or []
        if not isinstance(entries, list):
            raise ChannelError("invalid WhatsApp webhook entries")
        events: list[dict[str, Any]] = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            changes = entry.get("changes") or []
            if not isinstance(changes, list):
                continue
            for change in changes:
                if not isinstance(change, dict):
                    continue
                value = change.get("value") or {}
                if not isinstance(value, dict):
                    continue
                messages = value.get("messages") or []
                if not isinstance(messages, list):
                    messages = []
                for message in messages:
                    if not isinstance(message, dict):
                        continue
                    event_id = self._event_id(message, "message")
                    if not event_id:
                        continue
                    text = message.get("text") or {}
                    event = {
                        "id": event_id,
                        "direction": "inbound",
                        "channel": self.name,
                        "source": "whatsapp_cloud_webhook",
                        "status": "RECEIVED",
                        "provider_message_id": str(message.get("id") or event_id),
                        "recipient": str(message.get("from") or ""),
                        "body": text.get("body", "") if isinstance(text, dict) else "",
                        "group_id": self._webhook_group(value, message),
                        "metadata": {"message_type": message.get("type", "unknown")},
                    }
                    if self.hub is not None:
                        metadata = message.get("metadata") or {}
                        if not isinstance(metadata, dict):
                            metadata = {}
                        event["group_id"] = self.hub.acknowledgment_group(
                            self.name,
                            event["recipient"],
                            group_id=event["group_id"],
                            dedupe_key=metadata.get("dedupe_key") or value.get("dedupe_key"),
                        )
                    if self.hub is not None:
                        if not self.hub.record_webhook_event(self.name, event_id):
                            continue
                        self.hub.record_inbox(
                            **{key: item for key, item in event.items() if key != "id"}
                        )
                        if acknowledge and event["group_id"]:
                            self.hub.acknowledge_group(group_id=event["group_id"])
                    events.append(event)
                statuses = value.get("statuses") or []
                if not isinstance(statuses, list):
                    statuses = []
                for status in statuses:
                    if not isinstance(status, dict):
                        continue
                    event_id = self._event_id(status, "status")
                    if not event_id:
                        continue
                    event = {
                        "id": event_id,
                        "direction": "outbound",
                        "channel": self.name,
                        "source": "whatsapp_cloud_webhook",
                        "status": str(status.get("status") or "UNKNOWN").upper(),
                        "provider_message_id": str(status.get("id") or ""),
                        "recipient": str(status.get("recipient_id") or ""),
                        "body": None,
                        "group_id": self._webhook_group(value, status),
                        "metadata": {"timestamp": status.get("timestamp")},
                    }
                    if self.hub is not None:
                        if not self.hub.record_webhook_event(self.name, event_id):
                            continue
                        self.hub.record_inbox(
                            **{key: item for key, item in event.items() if key != "id"}
                        )
                        self.hub.update_provider_status(
                            event["provider_message_id"], event["status"]
                        )
                        if (
                            acknowledge
                            and event["status"] in {"READ", "ACKNOWLEDGED"}
                            and event["group_id"]
                        ):
                            self.hub.acknowledge_group(group_id=event["group_id"])
                    events.append(event)
        return events


WhatsAppChannel = WhatsAppCloudChannel
WhatsAppBusinessCloudChannel = WhatsAppCloudChannel


__all__ = ["WhatsAppBusinessCloudChannel", "WhatsAppChannel", "WhatsAppCloudChannel"]
