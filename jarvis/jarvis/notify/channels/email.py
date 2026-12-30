"""Email channel via SMTP with mandatory STARTTLS or implicit TLS."""

from __future__ import annotations

import asyncio
import logging
import os
import re
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import make_msgid, parseaddr
from typing import Any

from jarvis.notify.channels.base import (
    BaseChannel,
    ChannelConfigurationError,
    ChannelError,
    debug_log,
    resolve_secret,
)
from jarvis.notify.models import Notification

logger = logging.getLogger(__name__)


class EmailChannel(BaseChannel):
    name = "email"
    default_recipient = None

    def __init__(
        self,
        smtp_host: str | None = None,
        smtp_port: int | None = None,
        username: str | None = None,
        password: str | None = None,
        from_address: str | None = None,
        *,
        smtp_username: str | None = None,
        smtp_password: str | None = None,
        smtp_from: str | None = None,
        smtp_factory: Any = None,
        smtp_client: Any = None,
        use_ssl: bool | None = None,
        hub: Any = None,
        debug: bool = False,
        timeout: float = 15.0,
        vault: Any = None,
    ) -> None:
        self.vault = vault
        self.smtp_host = resolve_secret(smtp_host, "JARVIS_SMTP_HOST", self.vault)
        self.smtp_port = int(smtp_port or os.getenv("JARVIS_SMTP_PORT", "587"))
        self.username = resolve_secret(
            username or smtp_username, "JARVIS_SMTP_USERNAME", self.vault
        )
        self.password = resolve_secret(
            password or smtp_password, "JARVIS_SMTP_PASSWORD", self.vault
        )
        self.from_address = resolve_secret(
            from_address or smtp_from, "JARVIS_SMTP_FROM", self.vault
        )
        self.smtp_factory = smtp_factory
        self.smtp_client = smtp_client
        self.use_ssl = (self.smtp_port == 465) if use_ssl is None else use_ssl
        self.hub = hub
        self.debug = debug
        self.timeout = timeout

    @staticmethod
    def _address(value: str, label: str) -> str:
        if any(char in value for char in "\r\n\x00"):
            raise ValueError(f"{label} contains invalid control characters")
        parsed, address = parseaddr(value)
        del parsed
        if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", address):
            raise ValueError(f"{label} must be a valid email address")
        return address

    def _destination(self, notification: Notification) -> str:
        destination = notification.recipient
        if destination in {"", "self"}:
            destination = resolve_secret(None, "JARVIS_SMTP_TO", self.vault) or ""
        if not destination or destination == "self":
            raise ChannelConfigurationError("SMTP recipient is not configured")
        return self._address(destination, "SMTP recipient")

    def _deliver_sync(self, message: EmailMessage) -> None:
        if not self.smtp_host or not self.from_address:
            raise ChannelConfigurationError("SMTP host and sender are not configured")
        sender = self._address(self.from_address, "SMTP sender")
        message["From"] = sender
        factory = self.smtp_factory or (smtplib.SMTP_SSL if self.use_ssl else smtplib.SMTP)
        client = self.smtp_client
        try:
            if client is None:
                client = factory(self.smtp_host, self.smtp_port, timeout=self.timeout)
            if not self.use_ssl:
                client.starttls(context=ssl.create_default_context())
            if self.username:
                client.login(self.username, self.password or "")
            if hasattr(client, "send_message"):
                refused = client.send_message(message)
            else:
                refused = client.sendmail(sender, [message["To"]], message.as_string())
            if refused:
                raise ChannelError("SMTP recipients were refused")
        except ChannelError:
            raise
        except Exception as exc:
            raise ChannelError("SMTP delivery failed") from exc
        finally:
            if client is not None and hasattr(client, "quit"):
                try:
                    client.quit()
                except Exception:
                    # The provider result is already known; quit failures are not
                    # allowed to replace it with a credential-bearing exception.
                    if self.debug:
                        logger.debug("SMTP connection quit failed")

    async def send(self, notification: Notification) -> str:
        self.validate(notification)
        destination = self._destination(notification)
        if not self.smtp_host or not self.from_address:
            raise ChannelConfigurationError("SMTP host and sender are not configured")
        message = EmailMessage()
        message["To"] = destination
        message["Subject"] = str(notification.metadata.get("subject") or "JARVIS notification")
        message.set_content(notification.body)
        message_id = make_msgid()
        message["Message-ID"] = message_id
        await asyncio.to_thread(self._deliver_sync, message)
        debug_log(
            logger,
            self.debug,
            "sent",
            channel=self.name,
            status="ACCEPTED",
            provider_message_id=message_id,
        )
        return message_id


SMTPChannel = EmailChannel


__all__ = ["EmailChannel", "SMTPChannel"]
