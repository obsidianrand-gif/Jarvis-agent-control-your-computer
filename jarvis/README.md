# JARVIS — Local-first voice AI assistant

> **Steps 4–9 scaffolded/implemented; live device/provider verification remains environment-dependent.**
> The 7-layer design and threat model are in [`docs/ARCHITECTURE.md`](../docs/ARCHITECTURE.md).
> Step 5 adds privacy-first model routing, local embedding memory, and the local voice/CLI pipeline.
>
> Step 3 provides the bounded agent loop, structured local-Ollama planner, HTTP/WebSocket APIs,
> policy/consent and strong authentication, retries/timeouts, audit, and kill switch. Step 4 adds
> registry-driven stdio and Streamable HTTP MCP clients, cached tool schemas and argument
> validation, vault-backed API-key/OAuth2 configuration, three sample device servers, a generic
> OpenAPI/Swagger bridge, and hardened Docker stdio sandboxes. Step 5 adds `ModelRouter`, local
> Ollama/bge embeddings with SQLite memory search, optional Postgres/pgvector with SQLite fallback,
> bounded session and persistent semantic/episodic memory, PII redaction, durable encrypted scheduling,
> Silero VAD/streaming ASR, Piper/Kokoro TTS, barge-in/push-to-talk, and end-to-end voice CLI smoke tests.

Stack: **Python 3.12** · **FastAPI + asyncio** · **MCP Python SDK 2.4.1** (spec
**2026-07-28**, stateless) · **SQLite + optional Postgres/pgvector** · **Ollama** ·
**faster-whisper + openWakeWord + Silero VAD + Piper/Kokoro** · **Tailscale/WireGuard**.

## Layout

```text
jarvis/
├── pyproject.toml                 # pinned dependencies and test/lint configuration
├── mcp_servers.yaml               # operator MCP registry (enable/disable and policy)
├── README.md
├── jarvis/
│   ├── config.py                  # JARVIS_* settings; no hardcoded secrets
│   ├── core/
│   │   ├── agent.py               # bounded agent loop and confirmation resumption
│   │   ├── mcp_client.py          # MCPClientManager, schema cache, transports, errors
│   │   ├── mcp_registry.py        # validated mcp_servers.yaml model
│   │   ├── openapi.py             # OpenAPI/Swagger loading and execution
│   │   ├── model_router.py        # privacy/consent/offline model routing
│   │   ├── memory.py              # session + semantic/episodic memory; SQLite/pgvector
│   │   ├── scheduler.py           # encrypted durable jobs, cron, event rules, catch-up
│   │   ├── vault.py               # encrypted/env secret vault adapters
│   │   └── ...                    # policy, audit, events, API, scheduler, etc.
│   ├── dashboard/                 # same-origin local web control plane at /ui
│   ├── notify/                    # hub.py, models.py, channels/
│   ├── voice/                     # wakeword, Silero VAD, streaming ASR, TTS, barge-in
│   └── cli.py                     # jarvis-voice end-to-end commands
├── mcp-servers/
│   ├── system/server.py           # time, battery, volume, health
│   ├── files/server.py            # allowlisted-folder-only file tools
│   ├── homeassistant/server.py    # lights, switches, scenes, climate
│   ├── openapi-bridge/server.py   # one MCP tool per OpenAPI operation
│   └── notification-hub/server.py
├── deploy/
│   ├── Dockerfile                 # control plane only; no local stdio scripts
│   ├── Dockerfile.mcp             # non-root hardened MCP image
│   ├── docker-compose.yml         # control plane + optional MCP sandboxes
│   ├── mcp_servers.docker.yaml    # host -> docker compose exec stdio registry
│   ├── .env.example
│   └── README.md
├── devices/
│   ├── android-app/               # Kotlin/Jetpack Compose companion scaffold
│   └── windows-agent/             # normal-user tray/WebSocket companion + security tests
└── tests/                         # unit, integration, and opt-in live tests
```

## 1. Prerequisites

- Python **3.12** (`python3.12`) and `pip`
- [Ollama](https://ollama.com/) for local planning/embeddings, e.g. `ollama pull gemma3:4b`,
  `ollama pull qwen3:8b`, and `ollama pull nomic-embed-text` (use the versions you configure)
- [Docker Engine + Compose](https://docs.docker.com/compose/) for the optional hardened MCP
  sandboxes and Postgres/pgvector service
- [Tailscale](https://tailscale.com/) or WireGuard for encrypted device/remote MCP traffic
- Android SDK 35 and Gradle 8.9+ only if building the Android companion

## 2. Install and configure (local development)

```bash
cd jarvis
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
pip install -e ".[voice,dev]"
# Optional local bge embeddings and Kokoro adapter (models are still local files):
pip install -e ".[memory,kokoro]"
cp deploy/.env.example .env
# Pull only the models you intend to use:
ollama pull gemma3:4b
ollama pull qwen3:8b
ollama pull nomic-embed-text
```

Edit `.env` with local paths and provider configuration. **Never commit `.env` or real
credentials.** `.env.example` contains variable names/placeholders only.

The registry never accepts inline tokens. It references keys in a vault. JARVIS includes:

- `EncryptedVault`: a Fernet-encrypted JSON vault, with the encryption key supplied separately
  through `JARVIS_VAULT_ENCRYPTION_KEY`;
- `EnvironmentVault`: an explicit local-development adapter for environment-backed references;
- injectable `SecretVault` implementations for an OS keyring, age/sops, SQLCipher, or another
  production secret store.

For example, `vault_key: home_assistant.token` is resolved by the configured vault, not read
from YAML. The environment adapter maps it to `JARVIS_VAULT_HOME_ASSISTANT_TOKEN`; an encrypted
vault uses the key literally. Keep the vault encryption key in a secret manager, not in Git.

For local voice, set `JARVIS_PIPER_MODEL` to a local Piper `.onnx` file and optionally
`JARVIS_WAKEWORD_MODEL`. For Silero VAD set `JARVIS_VAD_MODEL_PATH` to a local ONNX file. Kokoro
requires `JARVIS_KOKORO_MODEL_PATH` to an existing local model directory. Model weights and audio
stay on the host; missing files fail explicitly instead of triggering a download. The default
planner uses the router-selected local Ollama model and validates JSON output against a strict
schema.

## 3. Run checks

From the `jarvis/` project directory:

```bash
pytest
ruff check .
ruff format --check .
```

The suite covers policy denial/confirmation, single-use grants, PIN and biometric verification,
agent phases, max steps, timeouts/retries, audit hash chaining, kill-switch persistence, voice
facades, HTTP/WebSocket endpoints, registry validation, vault encryption, API-key and OAuth2
auth, schema caching, argument/error/rate-limit mapping, both real MCP transports, sample server
boundaries, OpenAPI/Swagger generation/execution, privacy/consent/offline model routing, local
memory search, streaming ASR/VAD boundaries, barge-in, and CLI self-test.

The public-demo test is opt-in so offline development remains deterministic:

```bash
JARVIS_RUN_LIVE_TESTS=1 \
JARVIS_HTTP_CA_BUNDLE=/path/to/ca-bundle.pem \
pytest tests/test_openapi_live.py
```

It calls the public GitHub REST API `GET /users/octocat` through a generated MCP operation. The
CA bundle is only needed in environments with a private proxy CA; TLS verification is never
disabled. Omit `JARVIS_HTTP_CA_BUNDLE` when the normal public CA store is usable.

## 4. Local intelligence, memory, and voice (Step 5)

### Privacy-first model routing

`jarvis.core.model_router.ModelRouter` is the default planner router. It applies these rules in
order:

1. Explicit private/sensitive context or common identifier/credential patterns → **local only**.
2. Privacy mode (`JARVIS_PRIVACY_MODE=true`) → local models for every request.
3. Short tool-oriented commands → local fast model (`JARVIS_OLLAMA_FAST_MODEL`).
4. Complex reasoning → optional cloud model only with `cloud_consent: true` **and** connectivity.
5. Offline, missing consent/configuration, or cloud failure → local reasoning model fallback.

Configure the local list and choices with comma-separated environment values (or a JSON array):

```dotenv
JARVIS_OLLAMA_MODELS=qwen3:8b,gemma3:4b
JARVIS_OLLAMA_FAST_MODEL=gemma3:4b
JARVIS_OLLAMA_REASONING_MODEL=qwen3:8b
JARVIS_CLOUD_ENABLED=false
JARVIS_PRIVACY_MODE=false
```

Optional cloud providers are `openai` (OpenAI-compatible) and `anthropic`; set
`JARVIS_CLOUD_PROVIDER`, `JARVIS_CLOUD_MODEL`, `JARVIS_CLOUD_ALLOWED_DOMAINS`, and a vault-backed
`JARVIS_CLOUD_API_KEY_VAULT_KEY`. Cloud is disabled by default. Consent is read only from an
explicit boolean `cloud_consent`/`allow_cloud` field in the observation or its context; model output
cannot grant it. Private observations are rejected again by `CloudPlanner` before HTTP is created.

### Local memory search

`jarvis.core.memory.MemoryStore` combines bounded, expiring short-term session memory with
persistent semantic/episodic memory. `LocalMemory` stores text, metadata, and vectors in SQLite
and searches with cosine similarity; setting `JARVIS_POSTGRES_DSN` selects Postgres/pgvector, with
an explicit SQLite fallback when Postgres is unavailable. The default embedding provider is local
Ollama `nomic-embed-text`; select `JARVIS_EMBEDDING_PROVIDER=sentence_transformers` and a local
bge-small model/cache for the other adapter. Both providers are local-only, and common PII or
credentials are redacted before embedding and persistence.

```python
from jarvis.core.memory import MemoryStore

memory = MemoryStore()  # SQLite by default; PostgreSQL when JARVIS_POSTGRES_DSN is set
memory.write_session("session-1", "I like tea")
memory.write_long_term("I like tea", kind="episodic")
matches = memory.search_long_term("tea", limit=5)
memory.forget_session("session-1")
memory.close()
```

Use `add`/`search` with synchronous embedders, or `aadd`/`asearch` with Ollama's async client.
The HTTP API provides `/v1/memory/write`, `/read`, `/search`, `/recall`, and `/forget`;
`what do you remember about me?` uses the same store.

### Durable reminders and event rules (Step 9)

`Scheduler` persists encrypted one-shot reminders, cron jobs, calendar events, and rules for low
battery (`<15%` by default), phone offline duration (`>10 min` by default), file appearance,
geofence entry, and sensor state changes. Jobs decrypt only at fire time and dispatch through the
policy-gated orchestrator to `jarvis.notification_hub.notify`; missed jobs are caught up after a
restart. `notify_schedule` in the Notification Hub MCP server is implemented, and the control plane
also exposes `/v1/scheduler/jobs`, `/reminders`, `/cron`, `/rules`, `/run`, and `/v1/events/ingest`.

Set `JARVIS_VAULT_ENCRYPTION_KEY` or `JARVIS_SCHEDULER_ENCRYPTION_KEY` for production encryption.
The local MVP can create an owner-only `scheduler.key` next to `scheduler.sqlite`; it is reused
across restarts and is not stored in the job database. Real provider/device delivery remains
operator-verified.

### Voice pipeline and CLI

The pipeline supports openWakeWord gating, Silero VAD, bounded PCM streaming with faster-whisper,
the orchestrator, Piper or Kokoro synthesis, local playback, barge-in, and push-to-talk. Playback
and microphone capture are never opened implicitly. PCM microphone input uses Silero VAD before
ASR; `pcm_stream` accepts sync or async chunks through `VoicePipeline.transcribe_stream`.

From `jarvis/`, after installing the extras and configuring local models:

```bash
# Deterministic local pipeline/orchestration smoke (test doubles, no model download):
jarvis-voice smoke --self-test

# Real mic → PCM/Silero VAD → faster-whisper → Ollama → Piper → WAV:
jarvis-voice run --mic --seconds 3 --output /tmp/jarvis-response.wav --json

# Add local playback (requires an audio output device):
jarvis-voice run --mic --seconds 3 --play --output /tmp/jarvis-response.wav

# Continuous wake-word/VAD/ASR loop; speech during TTS triggers barge-in:
jarvis-voice run --continuous --mic --wake-word --play --seconds 30 --max-utterances 5

# File-based ASR smoke:
jarvis-voice run --audio /path/to/utterance.wav --output /tmp/jarvis-response.wav --json

# Inspect configuration/dependencies without loading models:
jarvis-voice doctor --json
```

`--text "ping"` is a planner-only check and skips ASR; it is not a full microphone test. See
[`../docs/LATENCY_BUDGET.md`](../docs/LATENCY_BUDGET.md) for stage targets and measurement notes.
Real model/audio smoke tests require the corresponding local weights, Ollama, and sound devices;
the repository test suite uses injected local doubles and does not download models.

## 5. Run the control plane and dashboard

The Step 10 Next.js + TypeScript control center is in [`../dashboard/`](../dashboard/). Its setup,
FastAPI proxy configuration, and screenshot-free `npm run check` instructions are in
[`../dashboard/README.md`](../dashboard/README.md) and [`../docs/DASHBOARD.md`](../docs/DASHBOARD.md).

```bash
uvicorn jarvis.core.api:app --host 127.0.0.1 --port 8765
```

Open the local dashboard at `http://127.0.0.1:8765/ui/`. The dashboard uses same-origin
relative API URLs and no external CDNs. The default bind is local-only. The built-in
HTTP/dashboard routes do **not** add application authentication: keep them on loopback or place
them behind an authenticating reverse proxy. Remote exposure must use Tailscale/WireGuard + TLS
and that authenticated proxy; the device WebSocket has its own bearer-token authentication.

The control plane loads `mcp_servers.yaml` when present. Set `JARVIS_MCP_REGISTRY` to use another
registry file. The Step 3 API is:

| Method | Endpoint | Purpose |
| --- | --- | --- |
| POST | `/command` | Submit `{"command": "..."}` (also accepts `text`/`utterance`) to the agent loop |
| POST | `/voice` | Submit text or base64/raw local audio; audio is transcribed locally before planning |
| GET | `/events` | Return recent agent events, optionally filtered by `session_id` |
| GET | `/status` | Return agent runs, pending confirmations, MCP servers, limits, and audit health |
| GET | `/health` | Return control-plane and kill-switch health |
| WebSocket | `/ws` | Stream device events; `/ws/events`, `/events/ws`, and `/events` are aliases |

Example:

```bash
curl -X POST http://127.0.0.1:8765/command \
  -H 'Content-Type: application/json' \
  -d '{"command":"ping"}'
```

A MEDIUM-risk result returns `status: AWAITING_CONFIRMATION` and a confirmation ID. Approve it
with `POST /confirmations/{id}` and `{"confirmed":true}`. HIGH risk additionally requires
`{"auth_method":"pin","pin":"..."}` or `{"auth_method":"biometric","biometric_token":"..."}`;
the server verifies the proof through its configured authenticator and never trusts a client
`auth_verified` flag. Configure PIN verification with a vault-loaded PBKDF2 hash and salt
(`JARVIS_PIN_HASH`/`JARVIS_PIN_SALT`), or inject an OS biometric verifier through `create_app`.

### Windows companion (Step 8)

The normal-user Windows tray/WebSocket companion is in
[`devices/windows-agent/`](devices/windows-agent/README.md). It provides fixed app/command
allowlists, a sandboxed file API, screenshots/OCR, media/power controls, human confirmation,
and battery/CPU/disk/online telemetry. Its authenticated endpoint is
`/v1/devices/ws?device_id=...`; configure the same device token on both sides and use a
Tailscale/WireGuard `wss://` path. The orchestrator—not the device—owns MEDIUM/HIGH approval
and server-side PIN/biometric verification. See the Windows README for configuration,
per-user startup/uninstall scripts, least-privilege notes, and unverified hardware limitations.
Telemetry is stored as history only; scheduled fire-time action dispatch remains unimplemented.

## 6. MCP registry and client manager

`mcp_servers.yaml` is the operator allowlist. Each entry supports:

- `enabled`: enable or disable without deleting the entry;
- `transport`: `stdio` or `streamable_http` (aliases `http`/`streamable-http` are accepted);
- `command` for stdio, or `url` for Streamable HTTP;
- `allowed_domains`: exact hosts, `*.example.com` suffixes, optional ports, or an explicit `*`
  for a deliberately broad operator exception;
- `rate_limit`: requests/minute and burst, for example `{requests_per_minute: 60, burst: 10}`;
- `consent_level`: `LOW`, `MEDIUM`, or `HIGH`, plus optional per-tool `tool_consent` overrides;
- `auth`: vault-backed `api_key`, `bearer`, or OAuth2 client-credentials configuration;
- `env` for non-secret configuration and `env_vault` for vault-backed stdio environment values;
- `ttl_seconds` and `timeout_seconds` for discovery caching and request bounds.

`MCPClientManager` discovers `tools/list` over both transports, retains input/output JSON Schemas
with TTL caching, validates arguments before dispatch, and maps protocol, validation, timeout,
connection, authentication, and rate-limit failures to typed `ToolResult` statuses. Remote URLs
require HTTPS unless loopback HTTP is explicitly enabled for a local test. Redirect following is
disabled; the MCP transport only follows same-origin redirects supported by the SDK.

### Add a new OpenAPI API in three registry settings

No agent or planner change is needed. Add this entry under `servers:` in `mcp_servers.yaml`:

```yaml
  my_api:
    enabled: true
    openapi_url: https://api.example.com/openapi.json
    allowed_domains: [api.example.com]
```

Those three settings enable the entry, identify the OpenAPI/Swagger document, and pin its egress
domain. The bridge derives the API base URL from the document's `servers` (OpenAPI 3) or
`host`/`basePath` (Swagger 2). If the document has no usable server URL, add `base_url` as an
operator setting. `allowed_operations` is optional; `*` means all operations in this explicitly
approved document, while a comma-separated list restricts it. The default consent level is
`MEDIUM`; set `consent_level` or `tool_consent` for a different policy.

For a local file, use `openapi_url: /absolute/path/openapi.yaml` and provide `base_url` if the
file does not declare one. A registry `openapi_url` entry launches the bridge as its own stdio
server with a per-API environment, so tools are canonical references such as
`my_api.getUser`.

API-key authentication uses only a vault reference:

```yaml
    auth: {type: api_key, vault_key: my_api.key, header: X-API-Key, prefix: ""}
```

OAuth2 client credentials use vault references for both client values (and include the token
endpoint in `allowed_domains` when it is a different host):

```yaml
    auth:
      type: oauth2
      token_url: https://auth.example.com/token
      client_id_vault_key: my_api.client_id
      client_secret_vault_key: my_api.client_secret
      scopes: [tools.read]
```

A preissued OAuth access token can instead use `auth: {type: oauth2, vault_key: my_api.token}`.
Authorization-code/interactive flows require an operator-provided token or a dedicated OAuth
adapter; they are not silently faked.

For a stdio server that needs a vault-backed environment value:

```yaml
    env_vault: {JARVIS_HOMEASSISTANT_TOKEN: home_assistant.token}
```

### Sample servers

- **system:** `get_time`/`time`, `get_battery`/`battery`, `get_volume`/`volume`, plus `ping` and
  `policy_status`. Battery/volume report `available: false` when the host has no probe. Volume
  writes require `JARVIS_SYSTEM_ALLOW_VOLUME_CONTROL=1` and use a fixed `pactl` argument vector,
  never a shell.
- **files:** `read_text`, `write_text`, and `list_files`. `JARVIS_FILES_ROOT` and the optional
  comma-separated `JARVIS_FILES_ALLOWED_ROOTS` define the only readable/writable folders;
  traversal, absolute escapes, and symlink escapes are denied.
- **homeassistant:** lights, switches, scenes, climate temperature/HVAC mode, and entity state
  through the official REST API. Configure `JARVIS_HOMEASSISTANT_URL`, a token or vault key, and
  `JARVIS_HOMEASSISTANT_ALLOWED_DOMAINS`. No real home is contacted by the tests.
- **openapi-bridge:** loads OpenAPI 3 or Swagger 2 from a local file or approved URL, resolves
  references, generates one MCP tool per operation, validates path/query/header/body arguments,
  and executes only the configured host and allowlisted operations. JSON, text, URL-encoded, and
  Swagger form bodies are supported; unsupported multipart/cookie cases fail explicitly.

Run a server directly for development:

```bash
python mcp-servers/system/server.py
python mcp-servers/files/server.py
python mcp-servers/homeassistant/server.py
python mcp-servers/openapi-bridge/server.py
```

Set `JARVIS_OPENAPI_TRANSPORT=streamable-http` and `JARVIS_OPENAPI_HOST`/`PORT` to serve the
bridge over stateless Streamable HTTP instead of stdio.

## 7. Docker Compose and least-privilege stdio

The control-plane image deliberately does **not** contain local MCP scripts. This prevents a
container from accidentally launching an unsandboxed stdio server alongside the control plane.
Use approved remote HTTPS MCP endpoints in that image, or run the control plane on the host and
use the Docker stdio registry below.

Start the hardened sandbox holders:

```bash
cd jarvis
cp deploy/.env.example .env   # if not already done
# Configure only the credentials needed by the corresponding MCP container.
docker compose -f deploy/docker-compose.yml --profile mcp up -d \
  mcp-system mcp-files mcp-homeassistant mcp-openapi-bridge
```

Each MCP image runs as UID/GID `10001`, with a read-only root filesystem, all capabilities
dropped, `no-new-privileges`, a small tmpfs, and no network for `mcp-system`/`mcp-files`. Only the
files container receives the files volume; only the OpenAPI container receives the read-only spec
volume. The containers run `tail` as sandbox holders; the host starts each actual stdio server
with `docker compose exec -T`, so stdio is not shared between servers.

Run the host control plane with the Docker registry:

```bash
JARVIS_MCP_REGISTRY=deploy/mcp_servers.docker.yaml \
  uvicorn jarvis.core.api:app --host 127.0.0.1 --port 8765
```

The registry commands use `docker compose -f deploy/docker-compose.yml exec -T ...`; run the host
control plane from the `jarvis/` directory. Do not mount the Docker socket into the control-plane
container. For the normal containerized control plane, use a registry mounted into that container
with approved remote HTTPS servers instead.

SQLite is the default. To start optional Postgres/pgvector, set the Postgres password and matching
DSN in `.env`, then run:

```bash
docker compose -f deploy/docker-compose.yml --profile postgres up -d postgres
```

Ollama, voice models, and Tailscale remain host-side services unless separately deployed. See
[`deploy/README.md`](deploy/README.md) for the deployment details and unverified-build note.

## 8. Device companions

- Android: [`devices/android-app/README.md`](devices/android-app/README.md). Step 7 provides a
  Kotlin/Jetpack Compose scaffold with microphone foreground service/push-to-talk, configurable
  ASR/TTS, safe Intent controls, Home Assistant/Tasker/MacroDroid private-bridge actions, sensitive
  notification filtering, mTLS WebSocket transport, and a SQLite offline outbox. Prefer Intents,
  Home Assistant, and Tasker. AccessibilityService is disabled by default and requires an explicit
  opt-in, disclosure, revocation, and Play Store policy review. Build/install and live-verification
  boundaries are documented in the Android README.
- Windows: [`devices/windows-agent/README.md`](devices/windows-agent/README.md). Power control
  requires core HIGH-risk confirmation plus verified PIN/biometric proof and
  `JARVIS_WINDOWS_ALLOW_POWER=1`; commands use a fixed absolute-executable allowlist and
  `shell=False`.

## Security invariants

- Every action passes the deny-by-default LOW/MEDIUM/HIGH Policy & Consent Gate. LOW auto-approves,
  MEDIUM requires explicit confirmation, and HIGH requires explicit, expiring, single-invocation
  confirmation plus server-side PIN or biometric verification; unknown tools are denied.
- Dynamically discovered registry tools receive their operator consent level before execution;
  registry policy can escalate a built-in declaration but cannot silently downgrade it.
- The global kill switch short-circuits execution. Audit events are hash-chained, append-only
  SQLite rows with secret redaction and verification.
- Registry credentials are vault references. Remote MCP URLs and OpenAPI egress require HTTPS and
  an explicit domain allowlist; redirects are not followed to arbitrary hosts.
- Device traffic uses Tailscale/WireGuard + TLS. Notifications use only official provider APIs;
  no WhatsApp Web/browser automation is used.
- Notifications are committed to a transactional SQLite outbox before provider delivery, with
  idempotency keys, durable acknowledgment escalation, retry backoff, and a redacted unified
  inbox. See [`docs/NOTIFICATIONS.md`](../docs/NOTIFICATIONS.md) for the unified API and provider
  setup. Step 9 schedules encrypted jobs and repeats the vault/policy path at fire time; live provider
  delivery is not claimed as verified without operator credentials.

## Status

- **Step 1 — architecture:** complete (`docs/ARCHITECTURE.md`).
- **Step 2 — skeleton:** complete.
- **Step 3 — core:** implemented; agent loop, HTTP/WebSocket APIs, policy/consent, retries, audit,
  and kill switch are covered by tests.
- **Step 4 — MCP integration:** implemented and tested with real stdio and Streamable HTTP
  round trips, registry/auth/schema/error tests, sample servers, a generic OpenAPI bridge, and an
  opt-in public GitHub API test. Dockerfiles/Compose hardening are supplied; Docker builds and
  live Home Assistant/device integrations remain environment-dependent and are not claimed as
  verified in this sandbox. Vault/OS authenticator setup, provider delivery workers, and remote
  device integrations remain explicit phase work.
- **Step 5 — local intelligence:** implemented with privacy/consent/offline routing tests, local
  SQLite embedding search, streaming ASR/VAD and barge-in tests, and a passing CLI self-test.
  Real Ollama/Whisper/Piper/Kokoro/Silero inference and microphone/playback smoke tests require
  local models and hardware and are not claimed as verified in this sandbox.
- **Step 6 — unified notifications:** implemented with ordered fallback, durable acknowledgment
  escalation, dedupe keys, SQLite outbox/backoff, unified inbox, signed webhooks, and official
  Telegram/WhatsApp/SMS/SMTP/ntfy/Discord/FCM adapters. Tests use mocked HTTP and local doubles;
  real provider accounts and delivery remain environment-dependent and unverified here.
- **Step 7 — Android companion:** Kotlin/Jetpack Compose scaffold with foreground voice capture,
  push-to-talk, pluggable on-device/server ASR, TTS, chat/action UI, safe device-control tiers,
  sensitive-notification filtering, isolated disabled accessibility module, mTLS WebSocket client,
  and durable SQLite outbox. Gradle/manifest/build/install instructions are in the Android README;
  APK compilation and live device/model/Tailscale integrations require an Android environment and
  are not claimed as verified in this sandbox.
- **Step 8 — companion/security hardening:** implemented with authenticated device transport,
  server-verified HIGH-risk proof, fixed Windows command/app allowlists, and regression tests;
  target-platform runtime verification remains environment-dependent.
- **Step 9 — memory and durable scheduling:** implemented with local semantic/episodic memory,
  optional Postgres/pgvector and SQLite fallback, PII redaction, memory CRUD/recall APIs, encrypted
  cron/reminder/calendar/event-rule persistence, policy-gated fire-time dispatch, restart catch-up,
  and escalation/reminder tests. Real Postgres, providers, and devices remain operator-verified.
