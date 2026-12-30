# JARVIS Dashboard

A Next.js + TypeScript control center for the local Jarvis agent. It includes Connector Studio, a grouped Unified Inbox, Jarvis chat and policy controls, active tools, scheduler rules, memory, audit verification, masked secret status, a global kill switch, and model-routing/privacy settings.

The interface uses **relative browser URLs** (`/api/...`). Next.js proxies those requests to FastAPI on the server; no backend hostname is embedded in browser code.

## Run locally

Requirements: Node.js 22+ and npm 10+. The repository's Python environment must already have the Jarvis dependencies installed.

```bash
cd dashboard
npm install
npm run dev
```

Open `http://localhost:3000`. The dev server binds to `0.0.0.0` so it also works in a preview environment.

Without a backend, the UI starts in clearly labeled **Demo preview** mode. Sample messages, tools, memories, and settings are for interface exploration only; demo commands do not execute Jarvis actions.

## Connect FastAPI

Start the existing control plane (do not recreate or replace its Step 9 services):

```bash
cd jarvis
uvicorn jarvis.core.api:app --host 127.0.0.1 --port 8765
```

Then, in another shell:

```bash
cd dashboard
JARVIS_API_URL=http://127.0.0.1:8765 npm run dev
```

`JARVIS_API_URL` is read only by the Next.js server. It may include a path prefix, but must be an HTTP(S) origin. The proxy does not forward browser credentials or authorization headers. Keep FastAPI and this dashboard on loopback or put both behind an authenticated TLS reverse proxy; these routes do not add application authentication.

For local OpenAPI/MCP preview URLs, set `JARVIS_ALLOW_PRIVATE_CONNECTORS=true` in the Next.js server environment. Private connector fetching is otherwise disabled. Connector authentication is a **vault key/reference**, never a pasted secret. Connector enable/disable preferences are local browser workspace state; actual agent registration remains in the operator-controlled `mcp_servers.yaml` registry and all execution remains behind Jarvis policy.

## Screenshot-free verification

Run the complete deterministic check from `dashboard/`:

```bash
npm run check
```

This runs TypeScript checking, Node unit tests, and a production Next.js build. No screenshots, model downloads, cloud credentials, or external services are required.

For a live smoke test, with both processes running:

```bash
# Next.js proxy health (returns FastAPI's health response when configured)
curl --fail http://localhost:3000/api/v1/health

# Existing Step 9 control-plane contracts used by the UI
curl --fail http://localhost:3000/api/v1/status
curl --fail 'http://localhost:3000/api/v1/notifications/inbox?include_body=true&debug=true&limit=5'
curl --fail 'http://localhost:3000/api/v1/scheduler/rules'
curl --fail 'http://localhost:3000/api/v1/memory?limit=5'
curl --fail 'http://localhost:3000/api/v1/settings/model-router'
```

If `JARVIS_API_URL` is unset or FastAPI is stopped, the proxy returns HTTP 503 and the UI retains its labeled demo fallback. A live empty response is not treated as demo data.

Useful additional checks:

```bash
npm run typecheck
npm test
npm run build
npm audit
```

## Security boundaries

- Commands use `/v1/command`; the dashboard never calls an MCP tool directly.
- MEDIUM/HIGH confirmations use the existing confirmation endpoint. HIGH-risk proof is requested only at explicit approval and is not persisted by the dashboard.
- Secret status returns masked/configuration state only. Inline connector credentials and cloud API keys are not accepted by the UI.
- Inbox bodies and recipients require the existing explicit `debug=true` operator view in addition to `include_body=true`; the default timeline remains redacted.
- Demo mutations are labeled and local. Live mutations call the existing FastAPI APIs and preserve its audit/policy behavior.
