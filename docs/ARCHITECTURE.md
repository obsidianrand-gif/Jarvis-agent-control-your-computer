# JARVIS — Architecture

> **Status:** Steps 4–8 scaffolded/implemented; later production provider/device phases and live verification remain explicit.
> **Scope:** Local-first, privacy-first, voice-first personal AI assistant.
> **Protocol baseline:** MCP **2026-07-28** (stateless), JSON-RPC 2.0.
> **Related:** `../README.md`, `../jarvis/README.md`, `../jarvis/deploy/.env.example`, and the
> vault adapters in `../jarvis/jarvis/core/vault.py`; voice latency targets are in
> `../docs/LATENCY_BUDGET.md`.

---

## 0. Design invariants

These invariants are non-negotiable and are enforced in code, tests, and review:

1. **Local-first, privacy-first.** Voice audio, transcripts, prompts, policy state, and the audit log live on the user's own hardware by default. Cloud egress is limited to explicitly configured notification providers, approved remote MCP servers, and complex model inference with explicit per-request consent. Private data always remains local, and offline/cloud-failure paths use local models.
2. **No hardcoded secrets.** All credentials come from `.env.example`-documented environment variables or the encrypted secrets vault. CI runs a secret scanner; a hardcoded key is a build failure.
3. **MCP is the tool/API layer, with an explicit authenticated device facade.** The Core Orchestrator never calls an external tool, device API, or device SDK directly. Capabilities are MCP tools/resources/prompts on the MCP Tool Bus, or declared tools behind the authenticated `RemoteDeviceBus` WebSocket facade for the normal-user Windows companion. The optional Step 5 cloud *inference* adapter is a consented model-routing exception, not a tool integration, and never receives tool credentials. Other provider SDKs exist *inside* the adapter that owns that integration.
4. **Everything passes the Policy & Consent Gate.** No tool invocation bypasses it — including notifications, reminders, scheduled jobs, and proactive agent actions.
5. **Append-only audit log + global kill switch.** Every decision, invocation, and outcome is hash-chained to an append-only log. The kill switch halts all tool execution immediately, including queued/proactive work.
6. **Official APIs only.** Meta WhatsApp Business Cloud API (never `whatsapp-web.js`, WhatsApp Web scraping, or unofficial gateways), Telegram Bot API, Twilio / MSG91 for SMS, standard SMTP/IMAP for email.
7. **Explicit `TODO` for unimplemented paths.** Critical paths are never silently stubbed.

### Protocol details (MCP 2026-07-28)

| Aspect | JARVIS usage |
| --- | --- |
| Framing | JSON-RPC 2.0, single JSON-RPC request or notification per message |
| Statelessness | No `initialize` / `notifications/initialized` handshake, no `Mcp-Session-Id` |
| Versioning | Every request carries `_meta["io.modelcontextprotocol.protocolVersion"] = "2026-07-28"`, `/clientCapabilities`, and `/clientInfo`; Streamable HTTP POSTs also carry `MCP-Protocol-Version`, `Mcp-Method`, `Mcp-Name`, `Accept: application/json, text/event-stream` |
| Discovery | `server/discover` advertises supported versions, capabilities, identity, `ttlMs`, `cacheScope`; used before first call on remote servers and as a compatibility probe on stdio |
| Local transport | **stdio** for local MCP servers (notification hub and other local tools); the Windows companion uses its authenticated WebSocket facade instead |
| Remote transport | **Streamable HTTP** (single POST endpoint; response is a JSON object or request-scoped SSE stream) over Tailscale/WireGuard + TLS; `Origin` validation, `X-Accel-Buffering: no`, SSE keep-alives |
| Server → client | `InputRequiredResult` (`resultType: "input_required"`, `inputRequests`) retry flow per MRTR (SEP-2322); `subscriptions/listen` for long-lived change notifications; no server-initiated requests on request SSE streams |
| Cancellation | On stdio: `notifications/cancelled`; on Streamable HTTP: closing the SSE response stream cancels the request; no SSE resumability (`Last-Event-ID`) |
| Results | `resultType` (`"complete"` / `"input_required"`), `structuredContent`, `CacheableResult` fields where applicable |
| Auth | OAuth 2.1 / RFC 9207 `iss` validation, issuer-keyed credential storage, Dynamic Client Registration with `application_type`; no credential reuse across issuers |

---

## 1. Seven-layer architecture

Layers are numbered L1–L7 in the order of the control/data path from the user down to durable state. **Trust boundaries exist between L1/L4, L4/L3, L3/L6, L3/L2, and L6/L7.** Each boundary is crossed only through typed, schema-validated messages.

```
┌──────────────────────────────────────────────────────────────────────────┐
│ L1  UI / Control Plane      (phone app, desktop tray, web console, CLI)  │
├──────────────────────────────────────────────────────────────────────────┤
│ L2  Notification Hub        (WhatsApp / Telegram / SMS / Email + outbox) │
├──────────────────────────────────────────────────────────────────────────┤
│ L3  MCP Tool Bus            (registry, stdio + Streamable HTTP clients)  │
├──────────────────────────────────────────────────────────────────────────┤
│ L4  Core Orchestrator       (dialogue, planner, Policy & Consent Gate,   │
│                              audit, kill switch, scheduler)              │
├──────────────────────────────────────────────────────────────────────────┤
│ L5  Model Router + Voice    (local LLM, STT, TTS, wake word, VAD)        │
├──────────────────────────────────────────────────────────────────────────┤
│ L6  Device Adapters         (Android, Windows PC, Home Assistant, Tasker)│
├──────────────────────────────────────────────────────────────────────────┤
│ L7  Storage                 (SQLite outbox, audit log, secrets vault,    │
│                              vector/memory store, encrypted backups)     │
└──────────────────────────────────────────────────────────────────────────┘
```

### L1 — UI / Control Plane
- **Owns:** voice capture endpoints, human confirmation prompts, kill-switch toggle, consent grants, tool/server registry management, audit log viewer, notification preferences, manual command injection.
- **Surfaces:** Android companion app (Intents-based), Windows tray app, local web control console
  (loopback deployment; the built-in HTTP/dashboard routes do not add application authentication),
  CLI for operator use.
- **Trust rule:** L1 is *never* trusted to execute a tool. It submits intents/utterances to L4 and renders confirmation requests from L4. The kill switch is the one control that can short-circuit L4 directly (fail-closed hardware/UI path).
- **Confirmation UX:** HIGH-risk actions show the exact tool name, server identity, resolved arguments, target device, and irreversible effects before approval; approval is scoped to a single invocation (no blanket "allow all" by default).

### L2 — Notification Hub
- **Owns:** unified outbound notifications across **WhatsApp Business Cloud API**, **Telegram Bot API**, **Twilio / MSG91 (SMS)**, **Email (SMTP)**, **ntfy**, **Discord webhooks**, and **FCM push**; ordered channel selection and acknowledgment-based fallback; template management; durable delivery queue; delivery-status callbacks (webhooks); unified inbox timeline; reminder scheduling interface.
- **MCP surface:** exposed to L3 as a local stdio MCP server (`jarvis.notification_hub`) with tools such as `notify.send`, `notify.schedule`, `notify.status`, `notify.cancel`, `channels.list`, `templates.list`.
- **Provider specifics:**
  - WhatsApp: Cloud API only; outbound messages outside the 24-hour service window require Meta-approved templates. No session tokens, no browser automation.
  - Telegram: Bot API `sendMessage`; chat ID bound to the authenticated user.
  - SMS: Twilio or MSG91 adapter selected by config; E.164 normalization and consent checks.
  - Email: SMTP with STARTTLS/TLS; DKIM/SPF/DMARC recommended for the sending domain.
  - ntfy/Discord/FCM: official HTTP publish/webhook/push APIs; Discord interaction signatures
    and FCM OAuth tokens are verified/configured by the operator.
  - Step 6 adds ordered fallback after an acknowledgment deadline, durable dedupe keys, a
    unified inbound/outbound/alert timeline, and redacted debug-only body access. See
    [`NOTIFICATIONS.md`](NOTIFICATIONS.md).
- **Offline guarantee:** the hub writes every notification to the L7 SQLite outbox **before** attempting provider delivery (transactional outbox). Delivery workers retry with exponential backoff + jitter, honoring provider rate limits and idempotency keys. A phone being offline does not block delivery because WhatsApp/Telegram/SMS/Email are server-side/cloud relays; the hub only needs egress to those providers. If the hub host itself is offline, the outbox drains on reconnect.

### L3 — MCP Tool Bus
- **Owns:** MCP server registry, transport adapters (stdio for local, Streamable HTTP for remote), `server/discover` negotiation, `tools/list` caching (`ttlMs` / `cacheScope`), tool schema validation, MRTR `InputRequiredResult` handling, `subscriptions/listen` management, cancellation, per-server rate limiting and timeouts, tool-result redaction before handing context to L5. The Step 8 `RemoteDeviceBus` is a declared Windows-tool facade over an authenticated WebSocket; it does not bypass the same AgentLoop/PolicyGate path.
- **Allowlist:** only registered, signed/config-pinned MCP servers may be attached. Remote servers require Tailscale/WireGuard + TLS and explicit user approval. Unknown servers are rejected.
- **Canonical tool reference:** `server_id.tool_name` (e.g. `home_assistant.light_turn_off`, `jarvis.notification_hub.notify_schedule`, `windows_agent.set_sleep_state`).
- **No import escape:** orchestrator code cannot import device/provider SDKs; `pytest` architecture tests enforce an import boundary.
- **Step 4 implementation:** `jarvis/core/mcp_client.py` provides `MCPClientManager` for stdio and
  Streamable HTTP discovery, TTL schema caching, JSON Schema argument validation, rate limits,
  and typed error mapping. `jarvis/mcp_servers.yaml` is the operator registry; its entries carry
  enable/disable, domain, rate-limit, consent, and vault-reference auth policy. The OpenAPI bridge
  in `jarvis/core/openapi.py` generates operation tools from approved OpenAPI/Swagger documents.

### L4 — Core Orchestrator
- **Owns:** session state, dialogue management, intent decomposition into an ordered action plan, tool selection, **Policy & Consent Gate**, confirmation brokerage, execution engine (sequential/conditional steps), audit log writer, global kill switch, scheduler for deferred actions, error recovery and rollback where possible.
- **Policy & Consent Gate (every action):**
  1. **Kill switch check** — if engaged, deny immediately and log `KILL_SWITCH_DENIED`.
  2. **Risk classification** — `LOW` / `MEDIUM` / `HIGH`, from static tool policy plus argument-level rules (scope, target, blast radius, reversibility). Deny-by-default for unclassified tools.
  3. **Consent resolution** — `LOW`: execute automatically; `MEDIUM`: explicit interactive confirmation required; `HIGH`: explicit interactive confirmation plus server-side PIN or biometric verification, with argument digest and expiry (e.g. 120 s). Confirmation may be delivered via L2 when L1 is not reachable. Grants are single-invocation and unknown tools are denied.
  4. **Authorization & scoping** — check per-tool/per-target grants, time windows, and device ownership.
  5. **Audit before execution** — append `POLICY_DECISION` and `TOOL_INVOCATION` records (hash-chained) before the call is dispatched.
  6. **Dispatch via L3 only**, then append `TOOL_RESULT`.
- **Audit log:** append-only SQLite table + optional daily signed JSONL export. Each row contains `seq`, `prev_hash`, `sha256(canonical_row)`, `timestamp_utc`, `session_id`, `actor`, `tool_ref`, `arguments_digest` (PII redacted), `risk`, `decision`, `result_status`, `confirmation_id`. Hash-chain verification is part of startup and test suite.
- **Scheduler:** durable one-shot, cron, calendar, and event-rule jobs in L7 use vault/Fernet-encrypted payloads. Due jobs decrypt immediately before dispatch, re-enter the Policy & Consent Gate through the orchestrator, and call `jarvis.notification_hub.notify`; missed occurrences are caught up after restart. Telemetry remains a bounded observation-history table that feeds rules, never an executable action queue.

### L5 — Model Router + Voice Pipeline
- **Owns:** local LLM selection/routing (task-appropriate model, context budgeting, optional cloud-escape only if explicitly enabled), local STT, local TTS, wake-word detection, VAD, speaker verification (optional), and structured output parsing for the planner.
- **Local-first defaults:** `llama.cpp` / Ollama for LLM, Whisper-class local STT, Piper / Kokoro-class local TTS. All model weights and audio remain local.
- **Router contract:** returns a typed `ActionPlan` (not executable code) to L4. The planner never receives raw credentials and never gets direct network or tool-execution capability.
- **Safety:** prompt-injection resistance via untrusted-content isolation (tool results and external messages are clearly delimited and never elevated to policy or system instructions), output schema validation, and bounded token/tool-call budgets.
- **Step 5 implementation:** `jarvis/core/model_router.py` implements private-data local-only routing,
  local fast/simple commands, consented complex cloud routing, and offline/cloud-failure fallback.
  `jarvis/core/memory.py` provides bounded short-term session memory plus persistent semantic/episodic memory. It uses local Ollama/bge embeddings with SQLite cosine search by default, optional Postgres/pgvector when `JARVIS_POSTGRES_DSN` is configured, and an explicit SQLite fallback if Postgres is unavailable. Common PII/credentials are redacted before embedding and persistence.
  `jarvis/voice/` contains openWakeWord, Silero VAD, bounded streaming ASR, Piper/Kokoro TTS,
  stoppable playback/barge-in, and push-to-talk. `jarvis/cli.py` provides real and deterministic
  end-to-end smoke commands; see `docs/LATENCY_BUDGET.md`.

### L6 — Device Adapters
Each adapter is reached through L3. Most adapters are MCP server processes owned by the device or local LAN; the Step 8 Windows adapter is a normal-user tray/WebSocket client behind the authenticated `RemoteDeviceBus` facade.

| Adapter | Transport | Preferred mechanism | Notes / TODO |
| --- | --- | --- | --- |
| Android companion | `wss` WebSocket over Tailscale/WireGuard + mTLS (or stdio when USB-tethered) | **Android Intents** (`ACTION_DIAL`, SMS composer, alarms, volume/brightness/Wi-Fi/app/media controls), **Home Assistant**, **Tasker**, **MacroDroid** private bridge | Step 7 Kotlin/Compose scaffold includes microphone foreground service, pluggable ASR/TTS, sensitive-notification filtering, and SQLite offline outbox. Per-device mTLS keys use Android Keystore; live tunnel/server verification remains operator work. |
| Android power-user | Same | **AccessibilityService** — isolated, opt-in only, disabled by default | **Play Store policy warning:** Accessibility APIs may only be used for accessibility/user-authorized automation, require explicit in-app disclosure, and must not be used for banking/credential harvesting or covert control. Step 7 supplies the disabled module and disclosure-gated component toggle; production policy review/hardening remains TODO. |
| Windows PC | Authenticated `wss` WebSocket over Tailscale/WireGuard + TLS | Normal-user tray and Win32 backend for allowlisted apps/windows/hotkeys, text/clipboard, sandboxed files, screenshot/OCR, media/power, and fixed PowerShell scripts | Step 8 implements fixed command/app allowlists, path sandbox tests, core-gated MEDIUM/HIGH confirmations, telemetry history, and per-user Limited logon install/uninstall scripts. Real Win32/hardware/Tailscale verification remains operator work; no administrator service is installed. |
| Home Assistant | Streamable HTTP (Tailscale + TLS) | HA REST/WebSocket via `home_assistant` MCP server | Primary path for lights, climate, scenes, presence sensors. |

- Device adapters never hold long-lived cloud API keys; credentials are fetched from the encrypted vault at startup.

### L7 — Storage
| Store | Format | Purpose | Protection |
| --- | --- | --- | --- |
| SQLite outbox | `outbox.sqlite` (WAL) | Durable notifications, reminders, deferred actions, idempotency keys, delivery attempts | Encrypted at rest (SQLCipher or LUKS volume); fsync before ack |
| Append-only audit log | `audit.sqlite` (WAL, triggers blocking UPDATE/DELETE) + signed JSONL export | Hash-chained decision/invocation trail | Write-only role for orchestrator; separate read role for viewer |
| Encrypted secrets vault | age/sops-encrypted file or SQLCipher-backed store, unlocked via OS keyring / hardware key | Provider tokens, OAuth client credentials, device certs, API keys | No plaintext secrets in repo, logs, or LLM context; `TODO: finalize backend in Phase 0` |
| Device telemetry | SQLite `telemetry` table in the scheduler database | Bounded battery/CPU/disk/online observation history and event-rule input | Not an action queue; scheduled action payloads are encrypted separately |
| Memory / profile | SQLite + optional Postgres/pgvector and local embeddings | Short-term sessions, semantic facts, and episodic memories | Redaction before embedding/persistence, bounded sessions, explicit forget APIs |
| Model artifacts | Local filesystem | Weights, voice profiles | Integrity checksums |

---

## 2. End-to-end voice command lifecycle

```mermaid
flowchart TB
    subgraph L1["L1 UI / Control Plane"]
        MIC["Mic / Android companion"]
        UI["Control console + confirmation UI"]
    end

    subgraph L5["L5 Model Router + Voice Pipeline"]
        VAD["Wake word + VAD"]
        STT["Local STT (Whisper-class)"]
        ROUTER["Model Router + local LLM planner"]
        TTS["Local TTS (Piper / Kokoro-class)"]
    end

    subgraph L4["L4 Core Orchestrator"]
        CTX["Context assembly: prefs, device state, time"]
        PLAN["Typed ActionPlan: ordered steps"]
        KILL{"Global kill switch ON?"}
        RISK["Policy & Consent Gate: LOW / MEDIUM / HIGH"]
        CONFIRM{"MEDIUM/HIGH or MRTR input required?"}
        AUTH{"HIGH: PIN/biometric verified?"}
        AUDIT["Append hash-chained audit records"]
        EXEC["Sequential / conditional executor"]
        SCHED["Durable scheduler + reminders"]
    end

    subgraph L3["L3 MCP Tool Bus"]
        REG["Registry + server/discover + tools/list cache"]
        DISPATCH["MCP client: stdio / Streamable HTTP 2026-07-28"]
    end

    subgraph TARGETS["L6 Device Adapters / L2 Notification Hub / Remote MCP"]
        HA["Home Assistant MCP: lights"]
        HUB["Notification Hub MCP: WhatsApp / Telegram / SMS / Email"]
        PC["Windows Agent MCP: sleep"]
        EXT["Any external API via MCP server"]
    end

    subgraph L7["L7 Storage"]
        OUTBOX[("SQLite outbox + reminders")]
        AUDITDB[("Append-only audit log")]
        VAULT[("Encrypted secrets vault")]
    end

    MIC --> VAD --> STT --> CTX
    UI --> CTX
    CTX --> ROUTER --> PLAN --> KILL
    KILL -- "yes" --> DENY["Deny + audit KILL_SWITCH_DENIED"] --> TTS
    KILL -- "no" --> RISK --> CONFIRM
    CONFIRM -- "yes: ask user" --> UI
    UI -- "MEDIUM approved / denied" --> AUDIT
    UI -- "HIGH approved" --> AUTH
    AUTH -- "verified" --> AUDIT
    AUTH -- "failed" --> DENY
    CONFIRM -- "no: LOW" --> AUDIT
    AUDIT --> EXEC --> REG --> DISPATCH
    DISPATCH --> HA
    DISPATCH --> HUB
    DISPATCH --> PC
    DISPATCH --> EXT
    HUB --> OUTBOX
    SCHED --> OUTBOX
    SCHED --> RISK
    HA --> AUDITDB
    HUB --> AUDITDB
    PC --> AUDITDB
    EXT --> AUDITDB
    AUDIT --> AUDITDB
    DISPATCH -. "secrets at startup" .-> VAULT
    EXEC -- "results + redaction" --> ROUTER
    EXEC -- "spoken confirmation" --> TTS --> MIC
```

**Failure and control paths:**
- **MRTR (`InputRequiredResult`)**: if a tool needs more information, L3 returns `resultType: "input_required"` with `inputRequests`; L4 routes them to L1 for user input and retries the original request with `inputResponses` (same logical action, new request ID).
- **Ambiguity**: the planner may ask one clarifying question before producing an `ActionPlan` — never guessing on HIGH-risk targets.
- **Cancellation**: user barge-in or UI cancel closes the SSE stream (Streamable HTTP) or sends `notifications/cancelled` (stdio); no resumption via `Last-Event-ID`.
- **Denied / failed**: audit `DENIED` or `TOOL_ERROR`, speak a concise explanation, and do not continue dependent steps in the plan.

---

## 3. Data-flow walkthrough

**Utterance:** *"turn off lights, remind me tomorrow at 9 AM on WhatsApp, then put my PC to sleep"*

Assumptions: today is 2026-12-30, user's local timezone is UTC (Kolkata, IST = UTC+5:30 — resolved from device profile), "lights" resolves to `living_room` + `kitchen` via Home Assistant state, WhatsApp target is the user's own number via an approved Cloud API utility template, and Windows PC is awake and reachable over Tailscale.

### Step 0 — Capture & transcription (L1 → L5)
1. Wake word + VAD on the phone or PC capture the utterance; audio never leaves the device.
2. Local STT produces the transcript with timestamp, device origin, and confidence.
3. L1 submits `{transcript, device_id, timestamp, channel}` to L4.

### Step 1 — Context & planning (L4 ↔ L5)
4. L4 assembles context: user profile, timezone, current date, last known Home Assistant entity list (`tools/list` cache from L3), PC power state, channel preferences, and active consent grants.
5. Local LLM planner emits a typed `ActionPlan` with **three ordered steps** and explicit dependencies:

| # | Step | MCP tool ref | Risk | Rationale |
| --- | --- | --- | --- | --- |
| 1 | Turn off lights | `home_assistant.light_turn_off` | **LOW** | Reversible, scoped to home entities |
| 2 | Create reminder for tomorrow 09:00 IST via WhatsApp | `jarvis.notification_hub.notify_schedule` | **MEDIUM** | Creates a durable future outbound message; resolves to an approved WhatsApp template |
| 3 | Put PC to sleep *after* steps 1–2 | `windows_agent.set_sleep_state` | **HIGH** | Power-state change can drop unsaved work, remote sessions, and active backups; explicit confirmation required |

6. Time resolution: "tomorrow at 9 AM" → `2026-12-31T09:00:00+05:30` (`2026-12-31T03:30:00Z`), stored with both local and UTC representations plus the originating timezone so DST/user travel cannot silently shift it.

### Step 2 — Policy & Consent Gate (L4)
7. Kill switch checked → OFF, proceed.
8. Step 1 (`LOW`): auto-approved, audit `POLICY_DECISION(ALLOW_LOW)` + `TOOL_INVOCATION` written **before** dispatch.
9. Step 2 (`MEDIUM`): explicit user confirmation is requested; no MCP dispatch occurs until it is granted; audit records written.
10. Step 3 (`HIGH`): L4 pauses the plan and asks for explicit confirmation via L1 (or L2 if the phone UI is not reachable): *"Put 'workstation' to sleep now? This will end active sessions."* with a 120 s expiry. The notification hub confirms delivery of the prompt through the outbox.
11. User approves step 3 and supplies a verified PIN or biometric proof → `CONFIRMATION_GRANTED` and `AUTH_VERIFIED` are recorded with `confirmation_id`, scoped to this single invocation. If denied, expired, or authentication fails, step 3 is not dispatched.

### Step 3 — MCP dispatch & execution (L4 → L3 → L6 / L2)
12. **Step 1**: L3 sends `tools/call` for `home_assistant.light_turn_off` with `{"entity_ids": ["light.living_room", "light.kitchen"]}` over Streamable HTTP (`MCP-Protocol-Version: 2026-07-28`, `Mcp-Method`, `Mcp-Name`, `_meta` version/capabilities/trace context) across Tailscale + TLS. Home Assistant returns `resultType: "complete"`. Audit `TOOL_RESULT(OK)`.
13. **Step 2**: L3 calls `jarvis.notification_hub.notify_schedule` over stdio with:
    ```json
    {
      "channel": "whatsapp",
      "recipient": "self",
      "body": "Reminder: tomorrow at 9 AM (from your voice command).",
      "fire_at": "2026-12-31T03:30:00Z",
      "fire_at_local": "2026-12-31T09:00:00+05:30",
      "timezone": "Asia/Kolkata",
      "template": "jarvis_reminder_v1",
      "idempotency_key": "rem-20261230-9am-wa-001"
    }
    ```
    The hub validates the request and writes an encrypted scheduler job, acknowledges the schedule, and returns a `reminder_id`. The durable outbox row is created at fire time after the repeated policy decision; scheduling alone does not send a message. Audit `TOOL_RESULT(OK)`.
    - **Note:** WhatsApp Business Cloud API requires a Meta-approved template for proactive messages outside the 24-hour customer service window; the hub validates template approval at configuration time and falls back to Telegram/SMS/Email per user policy if the channel is unavailable (with an explicit notice).
14. **Step 3** (only after steps 1 and 2 succeeded and confirmation was granted): the authenticated Windows facade sends `windows_agent.set_sleep_state` with `{"action": "sleep", "grace_seconds": 10}` to the normal-user companion. The companion requires its explicit power opt-in and performs the Win32 sleep request; active-backup/session/unsaved-work detection is not implemented and remains an operator safety limitation. Audit `TOOL_RESULT(OK)` or an explicit error/offline result.

### Step 4 — Response & durable follow-through (L4 → L5 / L2 / L7)
15. L4 composes a compact spoken summary for L5 TTS: *"Lights off. I'll remind you on WhatsApp at 9 AM tomorrow. Your PC is going to sleep now."*
16. **Scheduling boundary (Step 9):** reminder arguments are encrypted before they are inserted into the scheduler database. At fire time the scheduler decrypts the payload immediately before dispatch and re-enters the **Policy & Consent Gate** through `Orchestrator.execute_plan()`. A MEDIUM `jarvis.notification_hub.notify` action therefore requires a new explicit confirmation; it is not sent as an implicit consent bypass. The stable job/occurrence dedupe key is passed to `notify()` (or the compatible targeted `notify_send` template path) for idempotent retry behavior.
17. Notification provider delivery, offline retries, ordered fallback escalation, and acknowledgment remain owned by `NotificationService`/`NotificationHub`. The hub can post to an operator-configured **Meta WhatsApp Business Cloud API** or another approved provider using vault-fetched credentials; live provider delivery is not claimed as verified in the sandbox.

### Audit trail produced (append-only, hash-chained)
`UTTERANCE_RECEIVED` → `PLAN_CREATED` → `POLICY_DECISION(LOW/ALLOW)` → `TOOL_INVOCATION(home_assistant.light_turn_off)` → `TOOL_RESULT(OK)` → `POLICY_DECISION(MEDIUM/CONFIRM_REQUIRED)` → `CONFIRMATION_REQUESTED` → `CONFIRMATION_GRANTED` → `TOOL_INVOCATION(notify_schedule)` → `TOOL_RESULT(OK)` → `POLICY_DECISION(HIGH/CONFIRM_REQUIRED)` → `CONFIRMATION_REQUESTED` → `CONFIRMATION_GRANTED` + `AUTH_VERIFIED` → `TOOL_INVOCATION(windows_agent.set_sleep_state)` → `TOOL_RESULT(OK)` → `RESPONSE_SPOKEN`. A later `SCHEDULER_FIRE` sequence repeats the policy decision and confirmation flow for the scheduled `notify()` action; it does not reuse an old approval.

---

## 3A. Step 9 — memory and durable scheduling

`MemoryStore` combines a bounded, expiring `SessionMemory` with persistent semantic/episodic
storage. SQLite is the default MVP backend. Set `JARVIS_POSTGRES_DSN` to select Postgres with the
`vector` extension; if the server, driver, or pgvector extension is unavailable, `MemoryStore`
falls back to the configured SQLite path and exposes `backend="sqlite"` plus `fallback_reason`.
Embeddings remain local Ollama or local sentence-transformers models; no cloud embedding request
is made implicitly.

The control plane exposes `POST /v1/memory/write`, `GET|POST /v1/memory/read`,
`GET|POST /v1/memory/search`, `GET /v1/memory/recall`, and `POST|DELETE /v1/memory/forget`.
`POST /v1/command` with **“what do you remember about me?”** reads the current session and local
user's memories without invoking a planner. `remember that …` writes an episodic memory. Text and
metadata are recursively redacted before embedding or storage; callers can explicitly forget an
item or a session.

`Scheduler` persists encrypted one-shot/reminder, cron, calendar, and event-rule jobs. Supported
rules are battery below a threshold (default 15%), phone offline for a duration (default 10
minutes), file glob appearance, geofence zone/coordinate entry, and sensor state changes. Event
ingestion is available at `POST /v1/events/ingest`; job/rule management is under
`/v1/scheduler/`. On startup and each worker pass, due work is dispatched through the orchestrator
so the normal risk gate and audit path run again. Cron occurrences have distinct idempotency keys,
and missed work is caught up in a bounded pass. Notification fallback and acknowledgment remain in
the durable outbox.

For production, inject `JARVIS_VAULT_ENCRYPTION_KEY` or `JARVIS_SCHEDULER_ENCRYPTION_KEY`. The
local MVP can instead create an owner-only `scheduler.key` beside the scheduler database; the key
is reused across restarts and is never written to the job database. Real Postgres, provider, and
device integrations still require operator verification.

---

## 4. Threat model, permission boundaries, offline behaviour

### 4.1 Threat model

**Assets:** voice audio & transcripts; secrets (WhatsApp/Telegram/Twilio/MSG91/SMTP/OAuth tokens, device certs); device control authority (lights, PC, Android); append-only audit log; user profile & location/routine data; notification outbox.

**Adversaries:** remote attacker on the public internet; malicious or compromised remote MCP server; malicious web page performing DNS rebinding against local MCP endpoints; rogue app on the Android device; malicious tool-output / prompt injection; physically proximate speaker injecting voice commands; insider/abused confirmation fatigue; provider outage or account takeover.

| ID | Threat | Mitigation |
| --- | --- | --- |
| T1 | Secret leakage into repo, logs, or LLM context | `.env.example` + encrypted vault; secret scanner in CI; L4/L5 redaction; secrets never passed as tool arguments or prompt context |
| T2 | Unofficial WhatsApp bridging / session hijack | Cloud API only; Meta app review + webhook signature verification (`X-Hub-Signature-256`); no browser automation, no session tokens |
| T3 | DNS rebinding / unauthorized local MCP access | Streamable HTTP validates `Origin` (403 on mismatch) and binds localhost; stdio uses process isolation; keep the local console on loopback or behind an authenticating proxy; use device-token/mTLS authentication for device connections |
| T4 | Malicious or confused remote MCP server | Server allowlist + config pinning, `server/discover` version/capability check, JSON Schema validation of inputs/outputs, strict timeouts and rate limits, per-server risk labels |
| T5 | Prompt injection via tool results / messages | Untrusted content isolation; no tool result can modify policy, grants, or system instructions; typed `ActionPlan`; HIGH-risk confirmation shows the real resolved arguments, not LLM prose |
| T6 | Unauthorized or over-broad device control | Intent-first Android design; AccessibilityService opt-in with Play Store policy disclosure; Windows allowlist; risk classification by argument scope; per-target consent grants; kill switch |
| T7 | Voice spoofing / replay | Optional speaker verification; confirmation required for HIGH risk; short-lived challenge phrase for sensitive actions; audio replay detection `TODO` (Phase 3) |
| T8 | Confirmation fatigue / social engineering | Stable, minimal confirmation copy showing exact tool + target + effect; no blanket approvals; expiry window; audit of every grant |
| T9 | Tampering with audit trail | Append-only SQLite triggers + SHA-256 hash chain + signed daily JSONL export; verification on startup |
| T10 | Replay / duplicate notifications | Idempotency keys persisted in outbox; provider message IDs recorded; webhook deduplication |
| T11 | Compromised host / physical access | Full-disk encryption, OS keyring-backed vault unlock, no plaintext secrets at rest, user-controlled kill switch and vault lock |
| T12 | Provider credential or webhook forgery | HMAC verification on Telegram/WhatsApp/Twilio webhooks; issuer-bound OAuth credentials (RFC 9207 `iss` validation); TLS certificate pinning for device links where feasible |

**Explicitly out of scope for Phase 0–2:** defending against a fully compromised OS kernel, a malicious Meta/Telegram/Twilio provider, or a user who voluntarily approves a HIGH-risk action with full disclosure.

### 4.2 Permission boundaries

| Boundary | L1 may do | L1 may **not** do | Enforcement |
| --- | --- | --- | --- |
| L1 → L4 | Submit utterances, approvals, consent changes, config | Invoke MCP tools directly, edit audit log | Single ingress service; no MCP client in UI code |
| L4 → L3 | Call allowlisted `server.tool` with schema-valid args | Import provider/device SDKs, open raw sockets to providers | Import-boundary pytest + registry allowlist |
| L3 → L6/L2 | Transport MCP messages over approved transports | Reach devices outside Tailscale/WireGuard or localhost | Network policy, mTLS, `Origin` checks |
| L6 → Device OS | Use declared Intents / HA APIs / Tasker; opt-in Accessibility only | Silent elevated actions, Accessibility without disclosure | Manifest permissions, runtime opt-in, Play Store disclosure |
| L2 → Providers | Official Cloud/Bot/SMS/SMTP APIs with vault credentials | Scraping, unofficial libraries, storing plaintext tokens | Dependency allowlist, secret scanner |
| L4/L5 → L7 | Write via append-only/write-only DB roles | `UPDATE`/`DELETE` on audit log; read secrets into prompts | DB roles + triggers, redaction layer |
| Global | Engage kill switch (L1 → L4) | — | Checked before every dispatch and every scheduler fire |

**Least privilege:** each MCP server runs as its own OS user/container with only the capabilities and files it needs; the vault is readable only by processes explicitly granted a secret handle, and secrets are injected at process start, never queried by the planner.

### 4.3 Offline behaviour

| Condition | Behaviour | Durability / recovery |
| --- | --- | --- |
| **Phone offline** (no cellular/Wi-Fi, or JARVIS companion unreachable) | Home automation and PC control continue if the hub host is online. Outbound WhatsApp/Telegram/SMS/Email still work — they are server-side relays; the phone receives the message when it reconnects. HIGH-risk confirmations are sent through alternate available channels per policy; if no channel is reachable, HIGH actions are **deferred or denied**, never auto-approved. | Reminders and notifications persist in L7 outbox; webhooks recorded on delivery. |
| **Hub host has no internet egress** | Local voice, local LLM, Home Assistant LAN control, and local PC control continue. Outbound notifications are written to SQLite outbox as `PENDING` with idempotency keys. | Background worker retries with exponential backoff + jitter once egress returns; FIFO per recipient with channel fallback. |
| **PC asleep / offline** | PC tools return `DEVICE_OFFLINE`; plan step is skipped or deferred (configurable), audit records `TOOL_RESULT(DEVICE_OFFLINE)`, spoken feedback explains it. Wake-on-LAN is an opt-in HIGH/MEDIUM policy action. | Deferred PC actions stored in outbox with a deadline and re-checked on state change (`subscriptions/listen` or HA presence). |
| **LAN / Tailscale down** | Remote device adapters unreachable; local-only capabilities on the host remain available. | No silent retry storm; circuit breaker per server, queued actions expire or replay on reconnect with idempotency. |
| **Voice pipeline unavailable** | L1 text/CLI control plane still reaches L4. | Same Policy & Consent Gate and audit path — no bypass. |
| **Kill switch engaged** | All tool calls and scheduled fires denied immediately (`KILL_SWITCH_DENIED`); outbox delivery paused. | State persisted in L7 so it survives restart; disarming requires explicit L1 action and is audited. |
| **Power loss / crash** | WAL-mode SQLite commits before tool dispatch and before ack; in-flight MCP calls are marked `UNKNOWN` on recovery. | Startup reconciliation queries server state where safe (idempotent read tools) before any retry; never blindly double-executes non-idempotent actions. |

**Delivery semantics:** at-least-once with idempotency keys where providers/servers support them; otherwise **at-most-once with explicit `UNKNOWN` audit state** and user-visible reconciliation, to avoid duplicate irreversible actions (e.g. sending the same WhatsApp message twice).

---

## 5. Phased roadmap

### Phase 0 — MVP (local voice → one MCP tool, one notification channel)
- Repo skeleton, `pyproject.toml`, `pytest` harness, `.env.example`, encrypted vault scaffold, Docker Compose for local services.
- **MCP 2026-07-28 stateless client** (stdio + Streamable HTTP, `server/discover`, `_meta` version headers, MRTR input flow, cancellation) with contract tests.
- Core Orchestrator + Policy & Consent Gate + append-only hash-chained audit log + global kill switch.
- Local voice pipeline: wake word/VAD, local STT (Whisper-class), local LLM planner, local TTS
  (**Step 5 implementation present**; concrete hardware/model profiling remains operator work).
- First MCP servers: `home_assistant` (lights, low risk) and `jarvis.notification_hub` with **Telegram** as the first channel.
- **Exit criteria:** spoken command turns a light on/off end-to-end; risk classification and HIGH confirmation demonstrably block an action; kill switch halts execution; audit hash chain verifies; `pytest` green.

### Phase 1 — Unified Notification Hub + device adapters
- Step 6 hub: **WhatsApp Business Cloud API** (approved templates + verified webhooks), **Twilio/MSG91 SMS**, **Email SMTP**, **ntfy**, **Discord**, and **FCM**, with ordered acknowledgment fallback, transactional SQLite outbox retry/backoff, dedupe keys, and a unified inbox. Live provider delivery still requires operator accounts and is not claimed as verified by mocked tests.
- Android companion scaffold (Step 7): Kotlin/Compose, safe Intents, Home Assistant/Tasker/MacroDroid private bridge, mTLS WebSocket client, and offline outbox drain. Production MCP/device verification remains environment-dependent.
- Windows PC MCP agent: power/sleep, app/window control, constrained command allowlist.
- Durable reminder scheduler with re-evaluation through the gate at fire time.
- **Exit criteria:** the full Section 3 walkthrough executes with phone offline at reminder fire time; all four channels deliver; outbox survives host restart.

### Phase 2 — Hardening, multi-server MCP ecosystem, operator UX
- Remote MCP server onboarding with OAuth 2.1 / RFC 9207 `iss` validation, `subscriptions/listen`, tool caching (`ttlMs`, `cacheScope`), per-server sandboxing and rate limits.
- Any-API extensibility: **Step 4 implemented** through `openapi_url` registry entries and the
  generic OpenAPI/Swagger bridge; adding an approved API requires registry configuration, not
  orchestrator changes.
- Control console: audit viewer, policy editor, consent grants, secret rotation, kill switch, backup/restore.
- Prompt-injection regression suite, threat-model tests, secret scanning, Docker Compose production profile.
- **Exit criteria:** adding a new external API requires only a new MCP server + policy entry (zero orchestrator changes); security test suite passes.

### Phase 3 — Multi-modal & power-user capabilities
- Camera/vision input via MCP, speaker verification, voice replay detection, barge-in/cancellation refinement.
- Opt-in **AccessibilityService** mode with explicit Play Store policy disclosure and revocation flow.
- On-device model switching / offline vs. online router policies, personalization with privacy budgets and retention controls.
- Context-aware disambiguation and multi-turn clarification via MRTR.
- **Exit criteria:** power-user mode is off by default and gated behind explicit consent + disclosure; all personalization data is user-purgeable.

### Phase 4 — Proactive agent
- Event-driven triggers from MCP `subscriptions/listen` (calendar, presence, home sensors, email/notification signals), routines, and predictive reminders.
- Every proactive action re-enters the Policy & Consent Gate with stricter defaults (proactive HIGH actions always require confirmation), strict rate/budget caps, and a "quiet hours" policy.
- Self-monitoring: delivery health, drift detection, audit anomaly alerts, and graceful degradation when models or providers fail.
- **Exit criteria:** proactive suggestions never execute a HIGH-risk action without confirmation, respect quiet hours and the kill switch, and are fully explainable from the audit log.

---

## 6. Explicit `TODO` register (design stage)

- `TODO(Phase 0)`: choose the production encrypted secrets vault backend (age/sops, SQLCipher, or
  OS keyring) and key-unlock flow. Step 4 includes encrypted-JSON and injectable vault adapters,
  but does not claim a production key-management rollout.
- `TODO(Phase 0)`: choose local LLM/STT/TTS hardware profiles and validate the selected local
  model artifacts. Step 5 supplies configurable Ollama/bge/Piper/Kokoro/Silero adapters and smoke
  commands, but does not claim unverified model/hardware benchmarks.
- `TODO(Phase 1)`: choose Windows PC automation backend and signed command allowlist.
- `TODO(Phase 1)`: Meta WhatsApp Business Cloud API app setup and approved reminder template.
- `TODO(Phase 3)`: production AccessibilityService policy review and hardening. Step 7 includes the isolated disabled module, disclosure-gated component toggle, and revocation path; Android still requires a separate accessibility grant.
- `TODO`: per-provider message template catalog and localization (including `Asia/Kolkata` DST-independent time handling).
