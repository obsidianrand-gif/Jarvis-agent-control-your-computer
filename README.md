# JARVIS — agent control your computer

JARVIS is a local-first, privacy-first personal voice assistant skeleton. It is designed around
MCP plus an authenticated Windows device facade, with local models, a Policy & Consent Gate, durable notifications,
and Android/Windows device adapters.

- **Architecture and threat model:** [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)
- **Implementation, setup, and run instructions:** [`jarvis/README.md`](jarvis/README.md)
- **Next.js control center:** [`docs/DASHBOARD.md`](docs/DASHBOARD.md) · [`dashboard/README.md`](dashboard/README.md)
- **Deployment:** [`jarvis/deploy/README.md`](jarvis/deploy/README.md)
- **Voice latency and smoke tests:** [`docs/LATENCY_BUDGET.md`](docs/LATENCY_BUDGET.md)
- **Unified notifications and provider setup:** [`docs/NOTIFICATIONS.md`](docs/NOTIFICATIONS.md)
- **Android companion scaffold:** [`jarvis/devices/android-app/README.md`](jarvis/devices/android-app/README.md)
- **Windows normal-user companion:** [`jarvis/devices/windows-agent/README.md`](jarvis/devices/windows-agent/README.md)

The current Steps 4–8 include the Step 3 agent core, registry-driven MCP integration, a generic
OpenAPI/Swagger bridge, hardened Docker stdio sandbox definitions, privacy-first model routing,
local embedding memory, the local voice/CLI pipeline, durable unified notifications with official
provider adapters, and Kotlin/Android plus Python/Windows companion scaffolds. The Android scaffold
includes safe Intent controls, private mTLS/offline outbox support, and disabled-by-default
accessibility/notification integrations. The Windows companion adds a normal-user tray/WebSocket
client, fixed command/app allowlists, a file sandbox, policy-gated confirmations, telemetry
history, and per-user startup scripts. Live models, providers, Tailscale/mTLS servers, and
on-device integrations remain environment-dependent rather than silently claimed as verified.
Scheduled fire-time action dispatch remains unimplemented; telemetry history is not a scheduler
for executing actions. See `docs/LATENCY_BUDGET.md` for voice latency targets and smoke commands.
