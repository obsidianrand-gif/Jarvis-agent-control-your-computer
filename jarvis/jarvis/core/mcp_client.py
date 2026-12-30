"""MCP 2026-07-28 client manager with schema and transport policy enforcement."""

from __future__ import annotations

import asyncio
import copy
import re
import sys
import time
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
import httpx2
from dotenv import load_dotenv
from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError, ValidationError
from mcp import Client, Implementation
from mcp.client.stdio import StdioServerParameters
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import MCPError

from jarvis.config import MCP_PROTOCOL_VERSION, Settings
from jarvis.core.mcp_registry import (
    AuthConfig,
    MCPRegistry,
    RateLimitConfig,
    ServerConfig,
)
from jarvis.core.models import RiskLevel, ToolResult
from jarvis.core.net import tls_verify
from jarvis.core.vault import SecretVault, VaultError, default_vault, vault_value

CLIENT_INFO = Implementation(name="jarvis-core", version="0.0.1")


class MCPClientError(RuntimeError):
    """A safe, machine-readable MCP client failure."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "MCP_ERROR",
        status: str = "ERROR",
        retryable: bool = False,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.status = status
        self.retryable = retryable


@dataclass(frozen=True)
class ToolSchema:
    server_id: str
    name: str
    input_schema: dict[str, Any]
    output_schema: dict[str, Any] | None = None
    description: str = ""

    @property
    def tool_ref(self) -> str:
        return f"{self.server_id}.{self.name}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "tool_ref": self.tool_ref,
            "name": self.name,
            "server_id": self.server_id,
            "description": self.description,
            "inputSchema": copy.deepcopy(self.input_schema),
            "outputSchema": copy.deepcopy(self.output_schema),
        }


@dataclass(frozen=True)
class ServerSpec:
    """Compatibility specification accepted by :class:`MCPBus`."""

    server_id: str
    transport: str
    command: tuple[str, ...] = ()
    url: str | None = None
    cwd: str | None = None
    env: dict[str, str] = field(default_factory=dict)
    allowed_domains: tuple[str, ...] = ()
    rate_limit: RateLimitConfig = field(default_factory=RateLimitConfig)
    consent_level: RiskLevel = RiskLevel.MEDIUM
    auth: AuthConfig = field(default_factory=AuthConfig)
    ttl_seconds: float = 300.0
    timeout_seconds: float = 30.0
    allow_insecure_local: bool = False
    config: ServerConfig | None = None

    def to_config(self) -> ServerConfig:
        if self.config is not None:
            return self.config
        domains = self.allowed_domains
        if self.url and not domains:
            hostname = urlsplit(self.url).hostname
            if hostname:
                domains = (hostname.lower(),)
        return ServerConfig(
            server_id=self.server_id,
            transport=self.transport,
            command=self.command,
            url=self.url,
            cwd=self.cwd,
            env=dict(self.env),
            auth=self.auth,
            allowed_domains=domains,
            rate_limit=self.rate_limit,
            consent_level=self.consent_level,
            ttl_seconds=self.ttl_seconds,
            timeout_seconds=self.timeout_seconds,
            allow_insecure_local=self.allow_insecure_local,
        )


class DomainPolicyError(PermissionError, ValueError):
    """URL policy failure compatible with both legacy and security callers."""


class DomainPolicy:
    """Enforce HTTPS and an explicit hostname allowlist for outbound URLs."""

    @staticmethod
    def validate(
        url: str,
        allowed_domains: tuple[str, ...] | list[str],
        *,
        allow_insecure_local: bool = False,
    ) -> str:
        parsed = urlsplit(url)
        if not parsed.hostname or parsed.username or parsed.password:
            raise DomainPolicyError("outbound URL must be absolute and contain no userinfo")
        if parsed.fragment:
            raise DomainPolicyError("outbound URL cannot contain a fragment")
        scheme = parsed.scheme.lower()
        hostname = parsed.hostname.lower().rstrip(".")
        is_loopback = hostname in {"localhost", "127.0.0.1", "::1"}
        if scheme == "http":
            if not (allow_insecure_local and is_loopback):
                raise DomainPolicyError("outbound URLs require TLS (https://)")
        elif scheme != "https":
            raise DomainPolicyError("outbound URLs require TLS (https://)")
        if not allowed_domains:
            raise DomainPolicyError("an explicit allowed_domains list is required")
        port = parsed.port
        for raw_pattern in allowed_domains:
            pattern = raw_pattern.strip().lower().rstrip(".")
            if not pattern:
                continue
            if pattern == "*":
                return url
            pattern_host, separator, pattern_port = pattern.partition(":")
            if separator and pattern_port.isdigit() and port != int(pattern_port):
                continue
            if pattern_host.startswith("*."):
                suffix = pattern_host[2:]
                if hostname == suffix or hostname.endswith(f".{suffix}"):
                    return url
            elif hostname == pattern_host:
                return url
        raise DomainPolicyError(f"URL host is not allowed: {hostname}")


class RateLimiter:
    """Non-blocking asynchronous token bucket, one bucket per registered server."""

    def __init__(self, config: RateLimitConfig) -> None:
        self.config = config
        self._tokens = float(config.burst)
        self._updated = time.monotonic()
        self._lock = asyncio.Lock()

    async def acquire(self) -> bool:
        async with self._lock:
            now = time.monotonic()
            elapsed = max(0.0, now - self._updated)
            self._tokens = min(
                float(self.config.burst),
                self._tokens + elapsed * self.config.requests_per_minute / 60.0,
            )
            self._updated = now
            if self._tokens < 1.0:
                return False
            self._tokens -= 1.0
            return True


class HeaderAuth(httpx2.Auth):
    """Minimal httpx2 auth flow for vault-provided API-key headers."""

    def __init__(self, name: str, value: str) -> None:
        self.name = name
        self.value = value

    async def async_auth_flow(self, request: httpx2.Request):
        request.headers[self.name] = self.value
        yield request


ClientFactory = Callable[[ServerConfig], Any]


class MCPClientManager:
    """Discover, cache, validate, and invoke tools from registered MCP servers."""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        registry: MCPRegistry | None = None,
        vault: SecretVault | None = None,
        client_factory: ClientFactory | None = None,
        project_root: str | Path | None = None,
    ) -> None:
        # Make .env values available to stdio children as well as to Settings.
        # Real environment variables take precedence (load_dotenv's default).
        load_dotenv()
        self.settings = settings or Settings()
        self.registry = registry
        self.vault = vault or default_vault(
            self.settings.vault_path, self.settings.vault_encryption_key
        )
        self.client_factory = client_factory
        self.project_root = (
            Path(project_root) if project_root else Path(__file__).resolve().parents[2]
        )
        self._specs: dict[str, ServerSpec] = {}
        self._configs: dict[str, ServerConfig] = {}
        self._schemas: dict[str, list[ToolSchema]] = {}
        self._cache_expires: dict[str, float] = {}
        self._limiters: dict[str, RateLimiter] = {}
        self._token_cache: dict[str, tuple[float, str]] = {}
        self._token_locks: dict[str, asyncio.Lock] = {}
        self._secrets: set[str] = set()

    @property
    def specs(self) -> dict[str, ServerSpec]:
        return dict(self._specs)

    def register(self, spec: ServerSpec) -> None:
        config = spec.to_config()
        if not config.enabled:
            raise PermissionError(f"MCP server is disabled: {spec.server_id}")
        if self.registry is None and spec.server_id not in self.settings.allowed_mcp_servers:
            raise PermissionError(f"MCP server not in allowlist: {spec.server_id}")
        if self.registry is not None:
            registered = self.registry.get(spec.server_id)
            if registered is not None and not registered.enabled:
                raise PermissionError(f"MCP server is disabled: {spec.server_id}")
            if registered is None and spec.server_id not in self.settings.allowed_mcp_servers:
                raise PermissionError(f"MCP server not in allowlist: {spec.server_id}")
        transport = (
            "streamable_http"
            if config.transport in {"http", "streamable-http"}
            else config.transport
        )
        config = replace(config, transport=transport)
        if transport == "streamable_http" and config.url:
            DomainPolicy.validate(
                config.url,
                config.allowed_domains,
                allow_insecure_local=config.allow_insecure_local,
            )
        if config.openapi_url and "://" in config.openapi_url:
            DomainPolicy.validate(
                config.openapi_url,
                config.allowed_domains,
                allow_insecure_local=config.allow_insecure_local,
            )
        if config.base_url:
            DomainPolicy.validate(
                config.base_url,
                config.allowed_domains,
                allow_insecure_local=config.allow_insecure_local,
            )
        self._specs[spec.server_id] = spec
        self._configs[spec.server_id] = config
        self._limiters[spec.server_id] = RateLimiter(config.rate_limit)
        self._token_locks.setdefault(spec.server_id, asyncio.Lock())
        self.invalidate(spec.server_id)

    def register_registry(self) -> None:
        if self.registry is None:
            return
        for config in self.registry.enabled():
            if config.openapi_url:
                command = (
                    sys.executable,
                    str(self.project_root / "mcp-servers" / "openapi-bridge" / "server.py"),
                )
                transport = "stdio"
                url = None
            else:
                command = config.command
                transport = config.transport
                url = config.url
            effective_config = replace(config, command=command, transport=transport, url=url)
            self.register(
                ServerSpec(
                    server_id=config.server_id,
                    transport=transport,
                    command=command,
                    url=url,
                    cwd=config.cwd,
                    env=dict(config.env),
                    allowed_domains=config.allowed_domains,
                    rate_limit=config.rate_limit,
                    consent_level=config.consent_level,
                    auth=config.auth,
                    ttl_seconds=config.ttl_seconds,
                    timeout_seconds=config.timeout_seconds,
                    allow_insecure_local=config.allow_insecure_local,
                    config=effective_config,
                )
            )

    def unregister(self, server_id: str) -> None:
        self._specs.pop(server_id, None)
        self._configs.pop(server_id, None)
        self._limiters.pop(server_id, None)
        self.invalidate(server_id)

    def invalidate(self, server_id: str) -> None:
        self._schemas.pop(server_id, None)
        self._cache_expires.pop(server_id, None)

    def _config(self, server_id: str) -> ServerConfig:
        config = self._configs.get(server_id)
        if config is None or not config.enabled:
            raise MCPClientError(
                f"MCP server is not enabled: {server_id}", code="UNKNOWN_SERVER", status="DENIED"
            )
        return config

    @staticmethod
    def _model_value(model: Any, name: str, alias: str, default: Any = None) -> Any:
        value = getattr(model, name, None)
        if value is not None:
            return value
        if isinstance(model, Mapping):
            return model.get(alias, model.get(name, default))
        return default

    @classmethod
    def _schema_from_tool(cls, server_id: str, tool: Any) -> ToolSchema:
        input_schema = cls._model_value(tool, "input_schema", "inputSchema", {})
        output_schema = cls._model_value(tool, "output_schema", "outputSchema")
        name = str(cls._model_value(tool, "name", "name", "") or "")
        if not name or len(name) > 128 or any(char.isspace() for char in name):
            raise MCPClientError(
                f"tool {server_id} returned an invalid tool name",
                code="INVALID_SCHEMA",
            )
        if not isinstance(input_schema, dict):
            raise MCPClientError(
                f"tool {server_id} returned a non-object input schema",
                code="INVALID_SCHEMA",
            )
        if output_schema is not None and not isinstance(output_schema, dict):
            raise MCPClientError(
                f"tool {server_id} returned a non-object output schema",
                code="INVALID_SCHEMA",
            )
        try:
            Draft202012Validator.check_schema(input_schema)
            if output_schema is not None:
                Draft202012Validator.check_schema(output_schema)
        except SchemaError as exc:
            raise MCPClientError(
                f"tool {server_id} returned an invalid JSON Schema",
                code="INVALID_SCHEMA",
            ) from exc
        return ToolSchema(
            server_id=server_id,
            name=name,
            input_schema=copy.deepcopy(input_schema),
            output_schema=copy.deepcopy(output_schema) if isinstance(output_schema, dict) else None,
            description=str(cls._model_value(tool, "description", "description", "") or ""),
        )

    @asynccontextmanager
    async def _client_context(self, config: ServerConfig) -> AsyncIterator[Any]:
        if self.client_factory is not None:
            created = self.client_factory(config)
            if hasattr(created, "__aenter__"):
                async with created as client:
                    yield client
            else:
                async with Client(
                    created,
                    mode=MCP_PROTOCOL_VERSION,
                    client_info=CLIENT_INFO,
                    read_timeout_seconds=config.timeout_seconds,
                    cache=None,
                ) as client:
                    yield client
            return
        if config.transport == "stdio":
            if not config.command:
                raise MCPClientError("stdio server has no command", code="INVALID_CONFIG")
            env = await self._environment(config)
            command = list(config.command)
            if command[0] == "{python}":
                command[0] = sys.executable
            cwd = config.cwd
            if self.registry is not None:
                cwd = str((self.project_root / (cwd or ".")).resolve())
            elif cwd and not Path(cwd).is_absolute():
                cwd = str((self.project_root / cwd).resolve())
            parameters = StdioServerParameters(
                command=command[0],
                args=command[1:],
                env=env,
                cwd=cwd,
            )
            async with Client(
                parameters,
                mode=MCP_PROTOCOL_VERSION,
                client_info=CLIENT_INFO,
                read_timeout_seconds=config.timeout_seconds,
                cache=None,
            ) as client:
                yield client
            return
        if not config.url:
            raise MCPClientError("HTTP server has no URL", code="INVALID_CONFIG")
        headers = await self.auth_headers(config)
        http_client = httpx2.AsyncClient(
            headers=headers,
            timeout=httpx2.Timeout(config.timeout_seconds, read=max(300.0, config.timeout_seconds)),
            trust_env=False,
            follow_redirects=False,
            verify=tls_verify(),
        )
        transport = streamable_http_client(
            config.url,
            http_client=http_client,
            terminate_on_close=False,
        )
        try:
            async with Client(
                transport,
                mode=MCP_PROTOCOL_VERSION,
                client_info=CLIENT_INFO,
                read_timeout_seconds=config.timeout_seconds,
                cache=None,
            ) as client:
                yield client
        finally:
            await http_client.aclose()

    async def _environment(self, config: ServerConfig) -> dict[str, str]:
        environment = dict(config.env)
        for name, key in config.env_vault.items():
            value = vault_value(self.vault, key)
            self._secrets.add(value)
            environment[name] = value
        if config.auth.type != "none":
            headers = await self.auth_headers(config)
            if headers:
                name, value = next(iter(headers.items()))
                environment["JARVIS_MCP_AUTH_HEADER"] = name
                environment["JARVIS_MCP_AUTH_VALUE"] = value
                environment["JARVIS_MCP_AUTH_PREFIX"] = config.auth.prefix
                if config.server_id == "home_assistant":
                    environment["JARVIS_HOMEASSISTANT_AUTH_HEADER"] = name
                    environment["JARVIS_HOMEASSISTANT_AUTH_VALUE"] = value
        if config.server_id == "home_assistant" and config.allowed_domains:
            environment["JARVIS_HOMEASSISTANT_ALLOWED_DOMAINS"] = ",".join(config.allowed_domains)
        if config.openapi_url:
            environment["JARVIS_OPENAPI_SPEC"] = config.openapi_url
            if config.base_url:
                environment["JARVIS_OPENAPI_BASE_URL"] = config.base_url
            environment["JARVIS_OPENAPI_ALLOWED_DOMAINS"] = ",".join(config.allowed_domains)
            if config.allowed_operations is None:
                environment["JARVIS_OPENAPI_ALLOWED_OPERATIONS"] = "*"
            elif config.allowed_operations:
                environment["JARVIS_OPENAPI_ALLOWED_OPERATIONS"] = ",".join(
                    config.allowed_operations
                )
            else:
                environment["JARVIS_OPENAPI_ALLOWED_OPERATIONS"] = ""
            environment["JARVIS_ALLOW_INSECURE_LOCAL"] = "1" if config.allow_insecure_local else "0"
        return environment

    async def _oauth_token(self, config: ServerConfig) -> str:
        auth = config.auth
        if not auth.token_url:
            value = vault_value(self.vault, auth.vault_key or "")
            self._secrets.add(value)
            return value
        lock = self._token_locks.setdefault(config.server_id, asyncio.Lock())
        async with lock:
            cached = self._token_cache.get(config.server_id)
            if cached and cached[0] > time.monotonic():
                return cached[1]
            client_id = vault_value(self.vault, auth.client_id_vault_key or "")
            client_secret = (
                vault_value(self.vault, auth.client_secret_vault_key)
                if auth.client_secret_vault_key
                else ""
            )
            self._secrets.update((client_id, client_secret))
            DomainPolicy.validate(
                auth.token_url,
                config.allowed_domains,
                allow_insecure_local=config.allow_insecure_local,
            )
            data = {"grant_type": "client_credentials"}
            if auth.scopes:
                data["scope"] = " ".join(auth.scopes)
            if auth.audience:
                data["audience"] = auth.audience
            request_auth = (client_id, client_secret) if client_secret else None
            if not client_secret:
                data["client_id"] = client_id
            try:
                async with httpx.AsyncClient(
                    timeout=config.timeout_seconds,
                    trust_env=False,
                    follow_redirects=False,
                    verify=tls_verify(),
                ) as client:
                    response = await client.post(
                        auth.token_url,
                        data=data,
                        auth=request_auth,
                    )
                    response.raise_for_status()
                    payload = response.json()
            except Exception as exc:
                raise MCPClientError(
                    "OAuth2 token exchange failed", code="AUTH_ERROR", status="DENIED"
                ) from exc
            token = payload.get("access_token") if isinstance(payload, dict) else None
            if not isinstance(token, str) or not token:
                raise MCPClientError(
                    "OAuth2 token response has no access token", code="AUTH_ERROR", status="DENIED"
                )
            self._secrets.add(token)
            try:
                expires_in = max(0, int(payload.get("expires_in", 300)))
            except (TypeError, ValueError):
                expires_in = 300
            self._token_cache[config.server_id] = (
                time.monotonic() + max(1, expires_in - 30),
                token,
            )
            return token

    async def auth_headers(self, config: ServerConfig) -> dict[str, str]:
        auth = config.auth
        if auth.type == "none":
            return {}
        if auth.type == "oauth2":
            token = await self._oauth_token(config)
            return {auth.header: f"Bearer {token}"}
        value = vault_value(self.vault, auth.vault_key or "")
        self._secrets.add(value)
        if auth.type == "bearer":
            return {auth.header: f"Bearer {value}"}
        if auth.type == "api_key":
            header_value = f"{auth.prefix} {value}" if auth.prefix else value
            return {auth.header: header_value}
        raise MCPClientError("unsupported authentication type", code="INVALID_CONFIG")

    async def _rate_limit(self, server_id: str) -> None:
        limiter = self._limiters.get(server_id)
        if limiter is None or not await limiter.acquire():
            raise MCPClientError(
                f"rate limit exceeded for {server_id}",
                code="RATE_LIMITED",
                status="RATE_LIMITED",
                retryable=True,
            )

    async def discover_tools(self, server_id: str, *, refresh: bool = False) -> list[ToolSchema]:
        config = self._config(server_id)
        now = time.monotonic()
        if not refresh and server_id in self._schemas:
            if now < self._cache_expires.get(server_id, 0):
                return copy.deepcopy(self._schemas[server_id])
        await self._rate_limit(server_id)
        try:
            async with asyncio.timeout(config.timeout_seconds):
                async with self._client_context(config) as client:
                    tools: list[ToolSchema] = []
                    cursor: str | None = None
                    pages = 0
                    while True:
                        pages += 1
                        if pages > 100:
                            raise MCPClientError(
                                "too many tool-list pages", code="INVALID_RESPONSE"
                            )
                        kwargs: dict[str, Any] = {}
                        if cursor is not None:
                            kwargs["cursor"] = cursor
                        result = await client.list_tools(**kwargs)
                        tools.extend(
                            self._schema_from_tool(server_id, tool)
                            for tool in self._model_value(result, "tools", "tools", [])
                        )
                        cursor = self._model_value(result, "next_cursor", "nextCursor")
                        if not cursor:
                            break
                    ttl_ms = self._model_value(result, "ttl_ms", "ttlMs", 0) or 0
                    ttl = (
                        config.ttl_seconds if not ttl_ms else min(config.ttl_seconds, ttl_ms / 1000)
                    )
                    if ttl <= 0:
                        self._schemas.pop(server_id, None)
                        self._cache_expires.pop(server_id, None)
                    else:
                        self._schemas[server_id] = copy.deepcopy(tools)
                        self._cache_expires[server_id] = time.monotonic() + ttl
                    return copy.deepcopy(tools)
        except MCPClientError:
            raise
        except Exception as exc:
            raise self._map_exception(exc) from exc

    async def get_tool_schema(self, tool_ref: str, *, refresh: bool = False) -> ToolSchema:
        server_id, separator, tool_name = tool_ref.rpartition(".")
        if not separator or not server_id or not tool_name:
            raise MCPClientError(
                "invalid canonical tool reference", code="UNKNOWN_TOOL", status="UNKNOWN"
            )
        if not refresh:
            for schema in self._schemas.get(server_id, []):
                if schema.name == tool_name and time.monotonic() < self._cache_expires.get(
                    server_id, 0
                ):
                    return copy.deepcopy(schema)
        tools = await self.discover_tools(server_id, refresh=refresh)
        for schema in tools:
            if schema.name == tool_name:
                return copy.deepcopy(schema)
        raise MCPClientError(f"unknown MCP tool: {tool_ref}", code="UNKNOWN_TOOL", status="UNKNOWN")

    async def tool_risk(self, tool_ref: str) -> RiskLevel | None:
        """Discover a dynamic tool's operator consent level for the policy gate."""
        try:
            schema = await self.get_tool_schema(tool_ref)
        except MCPClientError:
            return None
        config = self._config(schema.server_id)
        return config.tool_consent.get(schema.name, config.consent_level)

    @staticmethod
    def validate_arguments(
        schema: ToolSchema | Mapping[str, Any], arguments: Mapping[str, Any]
    ) -> None:
        input_schema = schema.input_schema if isinstance(schema, ToolSchema) else schema
        if not isinstance(arguments, Mapping):
            raise MCPClientError(
                "tool arguments must be an object",
                code="INVALID_ARGUMENTS",
                status="INVALID_ARGUMENTS",
            )
        try:
            Draft202012Validator(input_schema).validate(dict(arguments))
        except ValidationError as exc:
            location = ".".join(str(part) for part in exc.absolute_path) or "arguments"
            raise MCPClientError(
                f"invalid arguments at {location}: {exc.message}",
                code="INVALID_ARGUMENTS",
                status="INVALID_ARGUMENTS",
            ) from exc
        except SchemaError as exc:
            raise MCPClientError("invalid cached tool schema", code="INVALID_SCHEMA") from exc

    async def call_tool(
        self,
        tool_ref: str,
        arguments: dict[str, Any],
        *,
        input_responses: dict[str, Any] | None = None,
    ) -> ToolResult:
        try:
            server_id, _, tool_name = tool_ref.rpartition(".")
            if not server_id or not tool_name:
                raise MCPClientError(
                    "invalid canonical tool reference", code="UNKNOWN_TOOL", status="UNKNOWN"
                )
            config = self._config(server_id)
            schema = await self.get_tool_schema(tool_ref)
            self.validate_arguments(schema, arguments)
            await self._rate_limit(server_id)
            async with asyncio.timeout(config.timeout_seconds):
                async with self._client_context(config) as client:
                    kwargs: dict[str, Any] = {}
                    if input_responses is not None:
                        kwargs["input_responses"] = input_responses
                    result = await client.call_tool(tool_name, arguments, **kwargs)
            return self._result(tool_ref, result)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            return self._error_result(tool_ref, self._map_exception(exc))

    def _result(self, tool_ref: str, result: Any) -> ToolResult:
        is_error = bool(self._model_value(result, "is_error", "isError", False))
        content = self._model_value(result, "content", "content", []) or []
        content_dump = []
        for item in content:
            if hasattr(item, "model_dump"):
                content_dump.append(item.model_dump(by_alias=True, exclude_none=True))
            elif isinstance(item, Mapping):
                content_dump.append(dict(item))
            else:
                content_dump.append({"type": "text", "text": str(item)})
        structured = self._model_value(result, "structured_content", "structuredContent")
        payload: dict[str, Any] = {"content": content_dump}
        if structured is not None:
            payload["structuredContent"] = structured
        if is_error:
            payload["error"] = "MCP tool returned an error result"
        return ToolResult(
            tool_ref=tool_ref,
            ok=not is_error,
            status="ERROR" if is_error else "OK",
            payload=payload,
            retryable=False,
        )

    def _map_exception(self, exc: BaseException) -> MCPClientError:
        if isinstance(exc, MCPClientError):
            return exc
        if isinstance(exc, BaseExceptionGroup):
            for nested in exc.exceptions:
                mapped = self._map_exception(nested)
                if mapped.code != "ERROR":
                    return mapped
            return self._map_exception(exc.exceptions[0])
        if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
            return MCPClientError(
                "MCP request timed out", code="TIMEOUT", status="TIMEOUT", retryable=True
            )
        if isinstance(exc, VaultError):
            return MCPClientError("vault secret is unavailable", code="AUTH_ERROR", status="DENIED")
        if isinstance(exc, PermissionError):
            return MCPClientError(str(exc) or "permission denied", code="DENIED", status="DENIED")
        if isinstance(exc, ValidationError):
            return MCPClientError(
                "tool arguments failed validation",
                code="INVALID_ARGUMENTS",
                status="INVALID_ARGUMENTS",
            )
        if isinstance(exc, MCPError):
            code = str(getattr(exc, "code", "MCP_ERROR"))
            if getattr(exc, "code", None) == -32602 or "INVALID_PARAMS" in code:
                return MCPClientError(
                    "MCP rejected tool arguments",
                    code="INVALID_ARGUMENTS",
                    status="INVALID_ARGUMENTS",
                )
            return MCPClientError(self._safe_message(str(exc)), code="MCP_ERROR", status="ERROR")
        if isinstance(exc, (httpx.HTTPError, httpx2.HTTPError, ConnectionError, OSError)):
            return MCPClientError(
                "MCP transport connection failed",
                code="CONNECTION_ERROR",
                status="CONNECTION_ERROR",
                retryable=True,
            )
        return MCPClientError(
            self._safe_message(str(exc)) or type(exc).__name__,
            code="ERROR",
            status="ERROR",
        )

    def _safe_message(self, message: str) -> str:
        for secret in self._secrets:
            if secret:
                message = message.replace(secret, "[redacted]")
        message = re.sub(r"https?://[^\s/@]+:[^\s/@]+@", "https://[redacted]@", message)
        return message[:500]

    def _error_result(self, tool_ref: str, error: MCPClientError) -> ToolResult:
        return ToolResult(
            tool_ref=tool_ref,
            ok=False,
            status=error.status,
            payload={"error": self._safe_message(str(error)), "error_code": error.code},
            retryable=error.retryable,
        )


__all__ = [
    "DomainPolicy",
    "HeaderAuth",
    "MCPClientError",
    "MCPClientManager",
    "RateLimiter",
    "ServerSpec",
    "ToolSchema",
]
