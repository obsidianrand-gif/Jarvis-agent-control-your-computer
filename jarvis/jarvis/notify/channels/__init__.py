"""Official-provider notification channel adapters."""

from __future__ import annotations

from typing import Any

from jarvis.notify.channels.base import (
    BaseChannel,
    ChannelConfigurationError,
    ChannelError,
    ChannelRateLimitError,
    HTTPChannel,
)
from jarvis.notify.channels.discord import DiscordChannel, DiscordWebhookChannel
from jarvis.notify.channels.email import EmailChannel, SMTPChannel
from jarvis.notify.channels.fcm import FCMChannel, FCMPushChannel, PushChannel
from jarvis.notify.channels.ntfy import NtfyChannel, NtfyNotificationChannel
from jarvis.notify.channels.sms import MSG91SMSChannel, SMSChannel, TwilioSMSChannel
from jarvis.notify.channels.telegram import TelegramBotChannel, TelegramChannel
from jarvis.notify.channels.whatsapp import (
    WhatsAppBusinessCloudChannel,
    WhatsAppChannel,
    WhatsAppCloudChannel,
)

SUPPORTED_CHANNELS = (
    "telegram",
    "whatsapp",
    "email",
    "sms",
    "ntfy",
    "discord",
    "fcm",
)

_CHANNEL_ALIASES = {
    "telegram_bot": "telegram",
    "whatsapp_cloud": "whatsapp",
    "whatsapp_business": "whatsapp",
    "smtp": "email",
    "email_smtp": "email",
    "twilio": "sms",
    "msg91": "sms",
    "sms_twilio": "sms",
    "sms_msg91": "sms",
    "push": "fcm",
    "firebase": "fcm",
}

_CHANNEL_TYPES = {
    "telegram": TelegramChannel,
    "whatsapp": WhatsAppCloudChannel,
    "email": EmailChannel,
    "sms": SMSChannel,
    "ntfy": NtfyChannel,
    "discord": DiscordChannel,
    "fcm": FCMChannel,
}


def normalize_channel_name(name: str, *, allow_custom: bool = False) -> str:
    normalized = str(name).strip().lower()
    normalized = _CHANNEL_ALIASES.get(normalized, normalized)
    if normalized not in _CHANNEL_TYPES:
        if allow_custom and normalized.replace("_", "").replace("-", "").isalnum():
            return normalized
        raise ValueError(f"unsupported notification channel: {name}")
    return normalized


def create_channel(name: str, **kwargs: Any) -> BaseChannel:
    """Construct an adapter from environment configuration without sending anything."""
    raw_name = str(name).strip().lower()
    normalized = normalize_channel_name(raw_name)
    if raw_name in {"twilio", "sms_twilio"}:
        kwargs["provider"] = "twilio"
    elif raw_name in {"msg91", "sms_msg91"}:
        kwargs["provider"] = "msg91"
    channel_type = _CHANNEL_TYPES[normalized]
    if normalized == "email" and "client" in kwargs:
        kwargs["smtp_client"] = kwargs.pop("client")
    return channel_type(**kwargs)


__all__ = [
    "BaseChannel",
    "ChannelConfigurationError",
    "ChannelError",
    "ChannelRateLimitError",
    "DiscordChannel",
    "DiscordWebhookChannel",
    "EmailChannel",
    "FCMChannel",
    "FCMPushChannel",
    "HTTPChannel",
    "MSG91SMSChannel",
    "NtfyChannel",
    "NtfyNotificationChannel",
    "PushChannel",
    "SMTPChannel",
    "SMSChannel",
    "SUPPORTED_CHANNELS",
    "TelegramBotChannel",
    "TelegramChannel",
    "TwilioSMSChannel",
    "WhatsAppBusinessCloudChannel",
    "WhatsAppChannel",
    "WhatsAppCloudChannel",
    "create_channel",
    "normalize_channel_name",
]
