"""SMS channel via the official Twilio or MSG91 APIs."""

from __future__ import annotations

import logging
import os
import re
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


class SMSChannel(HTTPChannel):
    name = "sms"
    default_recipient = None

    def __init__(
        self,
        provider: str | None = None,
        *,
        account_sid: str | None = None,
        auth_token: str | None = None,
        from_number: str | None = None,
        msg91_auth_key: str | None = None,
        msg91_sender_id: str | None = None,
        client: Any = None,
        api_base: str | None = None,
        hub: Any = None,
        require_opt_in: bool = False,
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
        self.provider = (provider or os.getenv("JARVIS_SMS_PROVIDER", "twilio")).lower()
        if self.provider not in {"twilio", "msg91"}:
            raise ValueError("SMS provider must be twilio or msg91")
        self.account_sid = resolve_secret(account_sid, "JARVIS_TWILIO_ACCOUNT_SID", self.vault)
        self.auth_token = resolve_secret(auth_token, "JARVIS_TWILIO_AUTH_TOKEN", self.vault)
        self.from_number = resolve_secret(from_number, "JARVIS_TWILIO_FROM", self.vault)
        self.msg91_auth_key = resolve_secret(msg91_auth_key, "JARVIS_MSG91_AUTH_KEY", self.vault)
        self.msg91_sender_id = resolve_secret(msg91_sender_id, "JARVIS_MSG91_SENDER_ID", self.vault)
        self.api_base = api_base
        self.hub = hub
        self.require_opt_in = require_opt_in
        self._opt_ins: set[str] = set()
        if api_base is not None:
            self.allowed_hosts = None
        elif self.provider == "msg91":
            self.allowed_hosts = {"control.msg91.com", "api.msg91.com"}
        else:
            self.allowed_hosts = {"api.twilio.com"}

    @staticmethod
    def normalize_e164(recipient: str, default_country: str = "") -> str:
        value = re.sub(r"[\s()-]", "", recipient)
        if not value.startswith("+"):
            if default_country and value.isdigit():
                value = default_country.lstrip("+") + value
            value = "+" + value.lstrip("+")
        if not re.fullmatch(r"\+[1-9]\d{7,14}", value):
            raise ValueError("SMS recipient must be an E.164 phone number")
        return value

    def _destination(self, notification: Notification) -> str:
        destination = notification.recipient
        if destination in {"", "self"}:
            destination = resolve_secret(None, "JARVIS_SMS_TO", self.vault) or ""
        if not destination or destination == "self":
            raise ChannelConfigurationError("SMS recipient is not configured")
        return self.normalize_e164(destination, os.getenv("JARVIS_SMS_DEFAULT_COUNTRY", ""))

    def is_opted_in(self, recipient: str) -> bool:
        destination = self.normalize_e164(recipient)
        if self.hub is not None:
            return bool(self.hub.is_opted_in(self.name, destination))
        return destination in self._opt_ins

    check_opt_in = is_opted_in

    def _check_opt_in(self, destination: str) -> None:
        if not self.require_opt_in:
            return
        if not self.is_opted_in(destination):
            raise ChannelError("SMS recipient has not opted in")

    def grant_opt_in(self, recipient: str) -> None:
        destination = self.normalize_e164(recipient)
        self._opt_ins.add(destination)
        if self.hub is not None:
            self.hub.grant_opt_in(self.name, destination)

    def revoke_opt_in(self, recipient: str) -> None:
        destination = self.normalize_e164(recipient)
        self._opt_ins.discard(destination)
        if self.hub is not None:
            self.hub.revoke_opt_in(self.name, destination)

    async def send(self, notification: Notification) -> str:
        self.validate(notification)
        destination = self._destination(notification)
        self._check_opt_in(destination)
        if self.provider == "twilio":
            return await self._send_twilio(notification, destination)
        return await self._send_msg91(notification, destination)

    async def _send_twilio(self, notification: Notification, destination: str) -> str:
        if not self.account_sid or not self.auth_token or not self.from_number:
            raise ChannelConfigurationError("Twilio credentials or sender are not configured")
        sender = self.normalize_e164(self.from_number)
        base = (self.api_base or "https://api.twilio.com").rstrip("/")
        url = f"{base}/2010-04-01/Accounts/{self.account_sid}/Messages.json"
        response = await self.request(
            "POST",
            url,
            data={"To": destination, "From": sender, "Body": notification.body},
            auth=(self.account_sid, self.auth_token),
        )
        result = await self.response_json(response)
        provider_id = result.get("sid") or result.get("message_id")
        if not provider_id:
            raise ChannelError("Twilio response did not include a message SID")
        debug_log(
            logger,
            self.debug,
            "sent",
            channel=self.name,
            status="SENT",
            provider_message_id=str(provider_id),
        )
        return str(provider_id)

    async def _send_msg91(self, notification: Notification, destination: str) -> str:
        if not self.msg91_auth_key or not self.msg91_sender_id:
            raise ChannelConfigurationError("MSG91 credentials or sender are not configured")
        url = self.api_base or "https://control.msg91.com/api/v5/flow/"
        response = await self.request(
            "POST",
            url,
            data={
                "authkey": self.msg91_auth_key,
                "mobiles": destination.lstrip("+"),
                "message": notification.body,
                "sender": self.msg91_sender_id,
                "route": "4",
            },
        )
        result = await self.response_json(response)
        data = result.get("data")
        first = data[0] if isinstance(data, list) and data and isinstance(data[0], dict) else {}
        provider_id = (
            result.get("message_id")
            or result.get("request_id")
            or first.get("message_id")
            or first.get("request_id")
        )
        # MSG91 flow responses do not always include a provider ID.  Retain the
        # durable idempotency key as the reconciliation identifier in that case.
        provider_id = provider_id or notification.idempotency_key
        debug_log(
            logger,
            self.debug,
            "sent",
            channel=self.name,
            status="SENT",
            provider_message_id=str(provider_id),
        )
        return str(provider_id)


class TwilioSMSChannel(SMSChannel):
    def __init__(self, provider: str | None = None, **kwargs: Any) -> None:
        del provider
        super().__init__("twilio", **kwargs)


class MSG91SMSChannel(SMSChannel):
    def __init__(self, provider: str | None = None, **kwargs: Any) -> None:
        del provider
        super().__init__("msg91", **kwargs)


__all__ = ["MSG91SMSChannel", "SMSChannel", "TwilioSMSChannel"]
