# ruff: noqa: S105, S106 — deterministic fake credentials in mocked provider tests.
from __future__ import annotations

import hashlib
import hmac
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography.fernet import Fernet

from jarvis.core.vault import EncryptedVault
from jarvis.notify.channels.base import (
    BaseChannel,
    ChannelError,
    ChannelRateLimitError,
)
from jarvis.notify.channels.discord import DiscordChannel
from jarvis.notify.channels.email import EmailChannel
from jarvis.notify.channels.fcm import FCMChannel
from jarvis.notify.channels.ntfy import NtfyChannel
from jarvis.notify.channels.sms import SMSChannel
from jarvis.notify.channels.telegram import TelegramChannel
from jarvis.notify.channels.whatsapp import WhatsAppCloudChannel
from jarvis.notify.hub import NotificationHub
from jarvis.notify.models import Notification
from jarvis.notify.service import NotificationService


class FakeChannel(BaseChannel):
    def __init__(self, name: str, failures: int = 0) -> None:
        self.name = name
        self.failures = failures
        self.calls: list[Notification] = []

    async def send(self, notification: Notification) -> str:
        self.calls.append(notification)
        if self.failures:
            self.failures -= 1
            raise RuntimeError("provider offline with a private response")
        return f"{self.name}-message"


def notification(channel: str, recipient: str = "self", **kwargs: Any) -> Notification:
    return Notification(
        channel=channel,
        recipient=recipient,
        body="private message body",
        idempotency_key=f"{channel}-idempotency",
        **kwargs,
    )


@pytest.mark.asyncio
async def test_unified_notify_dedupes_escalates_and_acknowledges(tmp_path: Path) -> None:
    hub = NotificationHub(tmp_path / "outbox.sqlite")
    telegram = FakeChannel("telegram")
    sms = FakeChannel("sms")
    email = FakeChannel("email")
    clock = [1_000.0]
    service = NotificationService(
        hub=hub,
        channels={"telegram": telegram, "sms": sms, "email": email},
        recipients={"telegram": "self", "sms": "+15551234567", "email": "a@example.com"},
        clock=lambda: clock[0],
    )

    first = await service.notify(
        "hello",
        "high",
        channels=["telegram", "sms", "email"],
        escalate_after_sec=30,
        dedupe_key="same-request",
    )
    assert first["channel"] == "telegram"
    assert len(telegram.calls) == 1
    assert sms.calls == []
    assert len(hub.rows_for_group(first["group_id"])) == 1

    duplicate = await service.notify(
        "different text", "low", channels=["email"], dedupe_key="same-request"
    )
    assert duplicate["duplicate"] is True
    assert duplicate["group_id"] == first["group_id"]
    assert len(hub.rows_for_group(first["group_id"])) == 1

    assert await service.process_escalations(now=1_029) == []
    escalated = await service.process_escalations(now=1_030)
    assert len(escalated) == 1
    assert escalated[0]["channel"] == "sms"
    assert len(sms.calls) == 1
    assert email.calls == []

    service.acknowledge(dedupe_key="same-request")
    await service.process_escalations(now=1_060)
    assert email.calls == []
    assert hub.get_group(group_id=first["group_id"])["status"] == "ACKNOWLEDGED"

    timeline = hub.timeline()
    assert {event["direction"] for event in timeline} >= {"outbound", "alert"}
    assert all(event["body"] == "[redacted]" for event in timeline)
    assert all(event["body"] == "[redacted]" for event in hub.timeline(debug=True))
    revealed = hub.timeline(debug=True, include_body=True)
    assert any(event["body"] == "hello" for event in revealed)
    hub.close()


@pytest.mark.asyncio
async def test_escalation_survives_restart_and_backoff_retries(tmp_path: Path) -> None:
    path = tmp_path / "durable.sqlite"
    hub = NotificationHub(path)
    first = FakeChannel("telegram", failures=1)
    second = FakeChannel("sms")
    service = NotificationService(
        hub=hub,
        channels={"telegram": first, "sms": second},
        auto_send=True,
        clock=lambda: 100.0,
    )
    result = await service.notify(
        "persist me", "normal", channels=["telegram", "sms"], escalate_after_sec=10
    )
    row = hub.get_outbox_row(result["outbox_id"])
    assert row["attempts"] == 1
    assert row["next_attempt_at"] > 100
    assert await service.process_escalations(now=109) == []
    hub.close()

    reopened = NotificationHub(path)
    first_retry = FakeChannel("telegram")
    second_retry = FakeChannel("sms")
    restarted = NotificationService(
        hub=reopened,
        channels={"telegram": first_retry, "sms": second_retry},
        auto_send=True,
        clock=lambda: 111.0,
    )
    # The original row is still due for retry; escalation is independently durable.
    await restarted.run_once(now=111)
    assert first_retry.calls
    assert second_retry.calls
    assert reopened.get_group(group_id=result["group_id"])["current_channel_index"] == 1
    reopened.close()


@pytest.mark.asyncio
async def test_telegram_and_sms_official_http_adapters() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if "telegram" in str(request.url):
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 42}})
        if "twilio" in str(request.url):
            return httpx.Response(200, json={"sid": "SM123"})
        return httpx.Response(200, json={"request_id": "msg91-1", "data": []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        telegram = TelegramChannel("token", chat_id="chat", client=client)
        assert await telegram.send(notification("telegram")) == "42"
        telegram_payload = json.loads(requests[-1].content)
        assert telegram_payload["chat_id"] == "chat"
        assert telegram_payload["text"] == "private message body"

        twilio = SMSChannel(
            "twilio",
            client=client,
            account_sid="sid",
            auth_token="auth",
            from_number="+15551234567",
        )
        assert await twilio.send(notification("sms", "+15557654321")) == "SM123"
        assert requests[-1].headers["authorization"].startswith("Basic ")

        msg91 = SMSChannel(
            "msg91",
            client=client,
            msg91_auth_key="key",
            msg91_sender_id="JARVIS",
        )
        assert await msg91.send(notification("sms", "+15557654321")) == "msg91-1"
        assert b"authkey" in requests[-1].content


@pytest.mark.asyncio
async def test_whatsapp_templates_opt_in_rate_limit_and_webhooks(tmp_path: Path) -> None:
    hub = NotificationHub(tmp_path / "whatsapp.sqlite")
    clock = [1_000.0]
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"messages": [{"id": f"w{len(requests)}"}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        whatsapp = WhatsAppCloudChannel(
            "access-token",
            "phone-id",
            client=client,
            hub=hub,
            app_secret="app-secret",
            approved_templates={"reminder": {"language": {"code": "en"}}},
            clock=lambda: clock[0],
        )
        with pytest.raises(ChannelError, match="opted in"):
            await whatsapp.send(notification("whatsapp", "+15551234567"))
        assert requests == []

        whatsapp.grant_opt_in("+15551234567")
        template_message = notification("whatsapp", "+15551234567", template="reminder")
        assert await whatsapp.send(template_message) == "w1"
        payload = json.loads(requests[-1].content)
        assert payload["type"] == "template"
        assert payload["template"]["name"] == "reminder"
        with pytest.raises(ChannelRateLimitError) as error:
            await whatsapp.send(template_message)
        assert error.value.retry_after == 6.0
        clock[0] += 6
        assert await whatsapp.send(template_message) == "w2"

        with pytest.raises(ChannelError, match="not Meta-approved"):
            await whatsapp.send(notification("whatsapp", "+15551234567", template="not-approved"))

    row_id = hub.enqueue(notification("whatsapp", "+15551234567"))
    hub.mark_delivered(row_id, "w1")
    raw = json.dumps(
        {
            "entry": [
                {
                    "changes": [
                        {
                            "value": {
                                "messages": [
                                    {
                                        "id": "inbound-1",
                                        "from": "+15551234567",
                                        "type": "text",
                                        "text": {"body": "acknowledged"},
                                    }
                                ],
                                "statuses": [
                                    {
                                        "id": "w1",
                                        "status": "delivered",
                                        "timestamp": "123",
                                    }
                                ],
                            }
                        }
                    ]
                }
            ]
        }
    ).encode()
    signature = "sha256=" + hmac.new(b"app-secret", raw, hashlib.sha256).hexdigest()
    whatsapp = WhatsAppCloudChannel("token", "phone", hub=hub, app_secret="app-secret")
    events = whatsapp.handle_webhook(raw, {"X-Hub-Signature-256": signature})
    assert len(events) == 2
    assert whatsapp.handle_webhook(raw, {"X-Hub-Signature-256": signature}) == []
    assert any(event["status"] == "DELIVERED" for event in hub.timeline())
    with pytest.raises(PermissionError):
        whatsapp.handle_webhook(raw, {"X-Hub-Signature-256": "sha256=bad"})
    hub.close()


@pytest.mark.asyncio
async def test_service_uses_approved_template_during_fallback(tmp_path: Path) -> None:
    hub = NotificationHub(tmp_path / "template-service.sqlite")
    clock = [1_000.0]
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"messages": [{"id": "template-message"}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        whatsapp = WhatsAppCloudChannel(
            "access-token",
            "phone-id",
            client=client,
            hub=hub,
            approved_templates={"reminder": {"language": {"code": "en"}}},
            clock=lambda: clock[0],
        )
        service = NotificationService(
            hub=hub,
            channels={"telegram": FakeChannel("telegram"), "whatsapp": whatsapp},
            recipients={"telegram": "self", "whatsapp": "+15551234567"},
            templates={"whatsapp": "reminder"},
            clock=lambda: clock[0],
        )
        whatsapp.grant_opt_in("+15551234567")
        result = await service.notify(
            "fallback", channels=["telegram", "whatsapp"], escalate_after_sec=10
        )
        clock[0] += 10
        await service.process_escalations(now=clock[0])

        payload = json.loads(requests[0].content)
        assert payload["type"] == "template"
        assert payload["template"]["name"] == "reminder"
        assert hub.rows_for_group(result["group_id"])[-1]["template"] == "reminder"
    hub.close()


@pytest.mark.asyncio
async def test_telegram_signed_inbound_webhook(tmp_path: Path) -> None:
    hub = NotificationHub(tmp_path / "telegram.sqlite")
    channel = TelegramChannel("token", webhook_secret="webhook-secret", hub=hub)
    raw = json.dumps(
        {
            "update_id": 10,
            "message": {
                "message_id": 11,
                "chat": {"id": 12},
                "text": "yes",
                "metadata": {"group_id": "group-1"},
            },
        }
    ).encode()
    events = channel.handle_webhook(raw, {"X-Telegram-Bot-Api-Secret-Token": "webhook-secret"})
    assert events[0]["body"] == "yes"
    assert channel.handle_webhook(raw, {"X-Telegram-Bot-Api-Secret-Token": "webhook-secret"}) == []
    with pytest.raises(PermissionError):
        channel.handle_webhook(raw, {"X-Telegram-Bot-Api-Secret-Token": "wrong"})
    hub.close()


@pytest.mark.asyncio
async def test_inbound_reply_acknowledgment_is_unique_and_fail_safe(tmp_path: Path) -> None:
    hub = NotificationHub(tmp_path / "personal.sqlite")
    service = NotificationService(
        hub=hub,
        channels={"telegram": FakeChannel("telegram")},
        recipients={"telegram": "self"},
    )
    result = await service.notify("personal", "high", dedupe_key="personal")
    channel = TelegramChannel("token", webhook_secret="secret", hub=hub)
    headers = {"X-Telegram-Bot-Api-Secret-Token": "secret"}

    unrelated = json.dumps(
        {
            "update_id": 99,
            "message": {"message_id": 100, "chat": {"id": 123}, "text": "no"},
        }
    ).encode()
    event = channel.handle_webhook(unrelated, headers)[0]
    assert event["group_id"] is None
    assert hub.get_group(group_id=result["group_id"])["status"] == "PENDING"

    # With no inbound identifier, one active channel group is unambiguous.
    omitted = json.dumps({"update_id": 100, "message": {"message_id": 101, "text": "yes"}}).encode()
    event = channel.handle_webhook(omitted, headers)[0]
    assert event["group_id"] == result["group_id"]
    assert hub.get_group(group_id=result["group_id"])["status"] == "ACKNOWLEDGED"
    hub.close()


@pytest.mark.asyncio
async def test_acknowledgment_group_rejects_ambiguous_groups(tmp_path: Path) -> None:
    hub = NotificationHub(tmp_path / "ambiguous.sqlite")
    service = NotificationService(
        hub=hub,
        channels={"telegram": FakeChannel("telegram")},
        recipients={"telegram": "123"},
        auto_send=False,
    )
    first = await service.notify("first", dedupe_key="first")
    await service.notify("second", dedupe_key="second")
    sms_service = NotificationService(
        hub=hub,
        channels={"sms": FakeChannel("sms")},
        recipients={"sms": "123"},
        auto_send=False,
    )
    sms_group = await sms_service.notify("sms", dedupe_key="sms-only")

    assert hub.acknowledgment_group("telegram", "123") is None
    assert hub.acknowledgment_group("telegram") is None
    assert hub.acknowledgment_group("telegram", "123", dedupe_key="first") == first["group_id"]
    assert hub.acknowledgment_group("telegram", "someone-else") is None
    assert hub.acknowledgment_group("telegram", group_id=sms_group["group_id"]) is None
    assert hub.acknowledgment_group("sms", dedupe_key="first") is None
    assert hub.acknowledgment_group("sms", group_id=sms_group["group_id"]) == sms_group["group_id"]
    hub.close()


@pytest.mark.asyncio
async def test_ntfy_discord_and_fcm_mocked_http() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if "ntfy" in str(request.url):
            return httpx.Response(200, json={"id": "ntfy-1"})
        if "discord" in str(request.url):
            return httpx.Response(200, json={"id": "discord-1"})
        return httpx.Response(200, json={"name": "projects/p/messages/fcm-1"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        ntfy = NtfyChannel(client=client, topic="alerts", token="ntfy-token")
        assert await ntfy.send(notification("ntfy", "alerts")) == "ntfy-1"
        assert requests[-1].headers["priority"] == "3"

        discord = DiscordChannel("https://discord.com/api/webhooks/123/secret", client=client)
        assert await discord.send(notification("discord")) == "discord-1"
        assert "wait=true" in str(requests[-1].url)
        assert json.loads(requests[-1].content)["allowed_mentions"] == {"parse": []}

        fcm = FCMChannel("project", "oauth-token", client=client)
        assert await fcm.send(notification("fcm", "device-token")) == ("projects/p/messages/fcm-1")
        assert json.loads(requests[-1].content)["message"]["token"] == "device-token"


@pytest.mark.asyncio
async def test_email_requires_tls_and_tracks_message_id() -> None:
    class SMTPDouble:
        def __init__(self) -> None:
            self.calls: list[str] = []
            self.message: Any = None

        def starttls(self, **kwargs: Any) -> None:
            self.calls.append("starttls")

        def login(self, username: str, password: str) -> None:
            self.calls.append("login")

        def send_message(self, message: Any) -> None:
            self.calls.append("send")
            self.message = message

        def quit(self) -> None:
            self.calls.append("quit")

    smtp = SMTPDouble()
    channel = EmailChannel(
        "smtp.example.com",
        username="user",
        password="password",
        from_address="sender@example.com",
        smtp_client=smtp,
    )
    message_id = await channel.send(notification("email", "recipient@example.com"))
    assert message_id == smtp.message["Message-ID"]
    assert smtp.calls[:3] == ["starttls", "login", "send"]


@pytest.mark.asyncio
async def test_provider_errors_do_not_persist_secrets_or_bodies(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            500,
            json={"error": {"message": "private body and token=do-not-store"}},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        channel = TelegramChannel("do-not-log-token", chat_id="chat", client=client)
        hub = NotificationHub(tmp_path / "safe.sqlite")
        row_id = hub.enqueue(notification("telegram"))
        delivered, failed = await hub.drain(channel, now=100)
        assert (delivered, failed) == (0, 1)
        error = hub.get_outbox_row(row_id)["last_error"]
        assert "private message body" not in error
        assert "do-not-log-token" not in error
        assert "do-not-store" not in error
        hub.close()


def test_conflicting_idempotency_key_is_a_true_noop(tmp_path: Path) -> None:
    hub = NotificationHub(tmp_path / "idempotency.sqlite")
    first = Notification(
        channel="telegram", recipient="self", body="first body", idempotency_key="fixed"
    )
    second = Notification(
        channel="sms", recipient="+15551234567", body="second body", idempotency_key="fixed"
    )
    assert hub.enqueue(first) == hub.enqueue(second)
    assert len(hub.pending()) == 1
    events = hub.timeline(debug=True, include_body=True)
    assert [event["body"] for event in events if event["status"] == "PENDING"] == ["first body"]
    legacy_first = Notification(
        channel="telegram",
        recipient="self",
        body="legacy first",
        idempotency_key="legacy-first",
        dedupe_key="global-dedupe",
    )
    legacy_second = Notification(
        channel="sms",
        recipient="+15551234567",
        body="legacy second",
        idempotency_key="legacy-second",
        dedupe_key="global-dedupe",
    )
    assert hub.enqueue(legacy_first) == hub.enqueue(legacy_second)
    hub.close()


def test_encrypted_vault_resolves_provider_secrets(tmp_path: Path) -> None:
    vault = EncryptedVault(tmp_path / "notifications.age", Fernet.generate_key().decode())
    vault.set("telegram.bot_token", "vault-telegram-token")
    vault.set("whatsapp.access_token", "vault-whatsapp-token")
    telegram = TelegramChannel(vault=vault)
    whatsapp = WhatsAppCloudChannel(vault=vault)
    assert telegram.bot_token == "vault-telegram-token"
    assert whatsapp.access_token == "vault-whatsapp-token"
