# Deployment

## Local host development

```bash
cd jarvis
cp deploy/.env.example .env
# Edit .env; keep real credentials out of Git and use the vault adapters.
uvicorn jarvis.core.api:app --host 127.0.0.1 --port 8765
```

The default registry is `../mcp_servers.yaml` relative to the package source checkout. Set
`JARVIS_MCP_REGISTRY` to select another file. The control plane binds to loopback by default.
The built-in HTTP/dashboard routes do not add application authentication; keep them on loopback
or place them behind an authenticating reverse proxy. Remote exposure must pass through
Tailscale/WireGuard and TLS with that proxy's authentication. Device WebSockets use their own
configured device-token/mTLS authentication.

SQLite is the default for memory and scheduler state. To start optional Postgres/pgvector, set
`JARVIS_POSTGRES_PASSWORD` and a matching `JARVIS_POSTGRES_DSN`, then run:

```bash
docker compose -f deploy/docker-compose.yml --profile postgres up -d postgres
```

## Hardened Docker stdio MCP servers

The MCP containers use `Dockerfile.mcp`, run as UID/GID `10001`, and have:

- a read-only root filesystem and a small `/tmp` tmpfs;
- all Linux capabilities dropped and `no-new-privileges`;
- no network namespace for `mcp-system` and `mcp-files`;
- only the files data volume mounted read/write in `mcp-files`;
- only a read-only OpenAPI spec volume mounted in `mcp-openapi-bridge`.

Start the sandbox holders with the `mcp` profile:

```bash
cd jarvis
cp deploy/.env.example .env   # if not already done
docker compose -f deploy/docker-compose.yml --profile mcp up -d \
  mcp-system mcp-files mcp-homeassistant mcp-openapi-bridge
```

The containers run `tail` as holders. The host control plane starts each real stdio MCP server
with `docker compose exec -T`; stdio is not shared with the control plane or another server:

```bash
JARVIS_MCP_REGISTRY=deploy/mcp_servers.docker.yaml \
  uvicorn jarvis.core.api:app --host 127.0.0.1 --port 8765
```

Run that command from the `jarvis/` directory. The commands in
`deploy/mcp_servers.docker.yaml` use `docker compose -f deploy/docker-compose.yml exec -T`.
Do not mount the Docker socket into the control-plane container.

The normal `jarvis` image intentionally contains no `mcp-servers/` or `devices/` scripts. A
containerized control plane should use a registry mounted into it with approved remote HTTPS MCP
servers. This avoids accidentally launching local stdio processes with the control plane's
privileges.

## Configuration and secrets

- `mcp_servers.yaml` supports enable/disable, stdio/Streamable HTTP, allowed domains, rate limits,
  consent levels, and vault-backed API-key/OAuth2 authentication.
- `JARVIS_VAULT_ENCRYPTION_KEY` enables the Fernet-encrypted JSON vault adapter. The key must be
  supplied by a secret manager; never commit it. `EnvironmentVault` is only the local-development
  fallback, and custom vault implementations can be injected.
- `JARVIS_SCHEDULER_ENCRYPTION_KEY` optionally selects a separate Fernet key for durable job and
  event-rule payloads. Without an explicit key, the control plane creates an owner-only local
  `scheduler.key` in `JARVIS_DATA_DIR/state`; back it up with the scheduler database. Set
  `JARVIS_SCHEDULER_ENABLED=0` to disable the background worker (durable catch-up can still be run
  explicitly), and `JARVIS_SCHEDULER_POLL_SECONDS` to tune the worker interval.
- `JARVIS_POSTGRES_DSN` selects Postgres/pgvector for long-term memory. SQLite remains the fallback
  if the optional backend is unavailable; session memory is intentionally bounded and non-persistent.
- `JARVIS_HTTP_CA_BUNDLE` can point to a private CA bundle for outbound HTTPS. Certificate
  verification remains enabled. `SSL_CERT_FILE` is also honored.
- Loopback plain HTTP is accepted only with `JARVIS_ALLOW_INSECURE_LOCAL=1` for local tests.
  Remote servers and APIs otherwise require HTTPS and an explicit domain allowlist.

Ollama, voice models, and Tailscale remain host-side services unless separately deployed.

## Verification boundary

The Python unit/integration tests and real local stdio/Streamable HTTP round trips are run in the
development sandbox. Docker is not available in that sandbox, so the Docker image build, Compose
startup, and live Home Assistant/Android/Windows integrations are **not claimed as verified**.
Run the Compose commands above in a Docker-equipped environment before production deployment.
