# Unified notifications (Step 6)

JARVIS notification delivery is local-first: the SQLite outbox, escalation state, opt-in
state, webhook deduplication, and unified timeline live on the user's host. Provider
credentials are configuration/secrets, never message content or planner output. The
provider adapters live behind the notification MCP server; the core orchestrator does not
import provider SDKs.

## Unified API

```python
from jarvis.notify import NotificationService

service = NotificationService(
    db_path="~/.local/share/jarvis/state/outbox.sqlite",
    recipients={
        "telegram": "self",                 # resolved from JARVIS_TELEGRAM_CHAT_ID
        "sms": "+15551234567",
        "email": "person@example.com",
        "whatsapp": "+15551234567",
    },
    templates={"whatsapp": "workstation_ready"},  # Meta-approved template name
)
result = await service.notify(
    "Your workstation is ready",
    "high",
    channels=["telegram", "sms", "email"],
    escalate_after_sec=300,
    dedupe_key="workstation-ready-42",
)
```

The module-level `jarvis.notify.notify(...)` wrapper has the same arguments and uses a
configurable default service. `NotificationHub.notify(...)` is a convenience facade for
callers that already own a hub. The first channel is attempted immediately when
`auto_send=True` (the default for library users). The remaining channels are an **ordered
fallback list**, not a broadcast: if no acknowledgment arrives by the deadline, the next
channel is committed to the outbox and attempted. Call `run_once()` periodically or
`start_background()` to perform due transitions; deadlines are durable and do not depend on
an in-memory timer. Acknowledging the group cancels all future escalation. `auto_send=False`
is useful for a durable-enqueue-only MCP worker.

A repeated non-empty `dedupe_key` returns the existing group/row and does not send a second
message. This works across process restarts. Delivery uses idempotency keys and at-least-once
semantics; providers that do not support idempotency require reconciliation using the returned
provider message ID. The optional `templates` mapping selects approved template names by
channel and preserves them across fallback; the MCP server accepts the same WhatsApp default
through `JARVIS_WHATSAPP_TEMPLATE`.

## Durable state and inbox

`NotificationHub` transactionally writes each outbox row before any provider call. Temporary
provider/offline failures remain `PENDING` with bounded exponential backoff and jitter; a
restart does not discard them. Escalation deadlines, current fallback index, acknowledgment,
and webhook event IDs are persisted in the same database.

`UnifiedInbox` / `hub.timeline()` presents inbound messages, outbound delivery events, and
alerts (including escalation and retry events) in one chronological timeline. Every event has
`channel`, `source`, `status`, `direction`, and timestamps. Bodies and recipients are redacted
by default. Both explicit debug mode and `include_body=True` are required to reveal a body:

```python
hub.timeline()                              # body="[redacted]"
hub.timeline(debug=True)                    # still redacted
hub.timeline(debug=True, include_body=True) # explicit authorized operator view
```

Credential-like metadata keys are redacted before persistence/serialization. Status and MCP
responses never include message bodies or provider credentials.

## Channels and configuration

| Channel | Official integration | Important configuration |
| --- | --- | --- |
| Telegram | Telegram Bot API `sendMessage` | `JARVIS_TELEGRAM_BOT_TOKEN`, `JARVIS_TELEGRAM_CHAT_ID` |
| WhatsApp | Meta WhatsApp Business Cloud API | Phone number ID, permanent access token, app secret, approved templates |
| Email | SMTP with STARTTLS or implicit TLS | Host, port, sender, recipient, optional SMTP username/password |
| SMS | Twilio or MSG91 official API | Provider, sender, recipient, provider credentials |
| ntfy | ntfy HTTP publish API | Topic and optional bearer token/base URL |
| Discord | Discord webhook API | Webhook URL; Ed25519 public key for signed inbound interactions |
| FCM | Firebase Cloud Messaging HTTP v1 | Project ID, OAuth access token, device token |

See [`jarvis/deploy/.env.example`](../jarvis/deploy/.env.example) for the complete variable
catalog. HTTPS is required for remote provider endpoints; redirects are not followed. Loopback
HTTP is available only with an explicit local-test opt-in. Credentials are read from the
environment/vault and are not written to logs.

### WhatsApp: official API only — important warning

**Do not use unofficial WhatsApp Web libraries, `whatsapp-web.js`, browser automation,
scraping, cloned sessions, session tokens, or unofficial gateways.** They are not used by this
project and can violate Meta's terms or expose the user's WhatsApp account. The only supported
integration is Meta's official **WhatsApp Business Cloud API**.

Before enabling proactive WhatsApp delivery, the operator must complete all applicable Meta
prerequisites:

1. Create a Meta developer app and add the **WhatsApp Business Cloud API** product.
2. Configure a Meta Business Portfolio and complete the required business/verification and
   app-review steps for the intended use case.
3. Register/verify the WhatsApp business phone number and obtain its **PHONE_NUMBER_ID**.
4. Create a permanent access token and configure the app secret and webhook verify token in
   the encrypted vault/environment; never hardcode them.
5. Obtain recipient opt-in and record it before sending. Free-form messages are limited to the
   24-hour customer-service window; proactive messages outside that window require a
   **Meta-approved template**. Template names are allowlisted through
   `JARVIS_WHATSAPP_APPROVED_TEMPLATES`.
6. Configure the Meta webhook for message and delivery-status callbacks. Verify
   `X-Hub-Signature-256` over the exact raw request body and deduplicate provider event IDs.
7. Respect Meta's messaging limits and the hub's **one message per six seconds per user**
   backoff. A limited attempt is retried after the returned delay rather than bypassing the
   limit.

The adapter exposes `grant_opt_in`, `revoke_opt_in`, `check_opt_in`, `verify_signature`,
`verify_webhook_token`, and `handle_webhook`. Signed inbound replies can acknowledge a group; delivery/read statuses update the outbox and
timeline. A reply resolves only a valid explicit group/dedupe ID, a unique recipient match, or
—when the inbound recipient is omitted—the sole active group on that channel. Unknown,
ambiguous, or cross-channel identifiers are ignored rather than guessed. A delivery receipt
alone is not treated as a human acknowledgment unless the provider explicitly reports
`read`/`acknowledged`.
`create_webhook_router(hub)` provides mountable `/webhooks/whatsapp` (GET verification and
POST callbacks), `/webhooks/telegram`, and `/webhooks/discord` routes. Mount it behind the
control plane's HTTPS/authentication policy; responses contain only an event count.

## MCP and policy

The existing `notify_send`, `notify_schedule`, `notify_cancel`, `notify_status`, `channels_list`,
and `templates_list` tools remain available. New tools are `notify` (unified fallback API),
`notify_inbox` (redacted timeline), and `notify_acknowledge`. Notification tools retain their
operator-declared Policy & Consent Gate classifications; unknown tools remain deny-by-default.
Step 9 implements encrypted durable scheduling and fire-time dispatch. The scheduler decrypts a
job immediately before calling the orchestrator, so the normal Policy & Consent Gate runs again;
it does not reuse an earlier approval or bypass consent. `notify_schedule` persists the reminder,
and `notify()` uses the same durable ordered-fallback service. Real provider delivery still requires
operator configuration and verification.

## Verification boundary

Step 6 tests use `httpx.MockTransport` and local SMTP/channel doubles. They cover payloads,
signatures, deduplication, escalation, restart recovery, backoff, opt-in/rate limits, inbox
redaction, and secret-safe errors. Real Telegram, Meta, Twilio/MSG91, SMTP, ntfy, Discord, FCM,
and microphone/provider credentials require an operator's configured accounts and are **not**
claimed as live-verified in the sandbox.
