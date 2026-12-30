"""Validated ``mcp_servers.yaml`` registry.

The registry is operator-controlled configuration.  It deliberately has no inline
credential fields: authentication refers to keys in a :mod:`jarvis.core.vault` store.
"""

from __future__ import annotations

import math
import re
import shlex
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from jarvis.core.models import RiskLevel

DEFAULT_REGISTRY_PATH = Path(__file__).resolve().parents[2] / "mcp_servers.yaml"
_SERVER_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
_TRANSPORTS = {"stdio", "streamable_http", "streamable-http", "http"}


class RegistryError(ValueError):
    """Raised for an unsafe or malformed registry document."""


@dataclass(frozen=True)
class AuthConfig:
    """Vault-backed authentication for one MCP/API server."""

    type: str = "none"
    vault_key: str | None = None
    header: str = "Authorization"
    prefix: str = "Bearer"
    token_url: str | None = None
    client_id_vault_key: str | None = None
    client_secret_vault_key: str | None = None
    scopes: tuple[str, ...] = ()
    audience: str | None = None

    @classmethod
    def from_dict(cls, value: Any) -> AuthConfig:
        if value is None:
            return cls()
        if isinstance(value, str):
            value = {"type": value}
        if not isinstance(value, dict):
            raise RegistryError("auth must be a mapping or auth type string")
        kind = str(value.get("type", "none")).lower()
        if kind in {"bearer", "oauth", "oauth2"}:
            kind = "oauth2" if kind == "oauth2" or kind == "oauth" else "bearer"
        if kind not in {"none", "api_key", "bearer", "oauth2"}:
            raise RegistryError(f"unsupported auth type: {kind}")
        for field_name in ("token", "api_key", "client_id", "client_secret", "access_token"):
            if field_name in value:
                raise RegistryError(f"inline auth field is forbidden; use vault_key: {field_name}")
        if kind in {"api_key", "bearer"} and not value.get("vault_key"):
            raise RegistryError(f"{kind} auth requires vault_key")
        if kind == "oauth2" and not value.get("token_url") and not value.get("vault_key"):
            raise RegistryError("OAuth2 requires a vault access token or token_url")
        if kind == "oauth2" and value.get("token_url") and not value.get("client_id_vault_key"):
            raise RegistryError("OAuth2 client-credentials flow requires client_id_vault_key")
        header = str(value.get("header", "Authorization"))
        if not re.fullmatch(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+", header):
            raise RegistryError("auth header must be a valid header name")
        prefix = str(value.get("prefix", "Bearer" if kind != "api_key" else ""))
        if any(ord(char) < 32 or ord(char) == 127 for char in prefix):
            raise RegistryError("auth prefix contains control characters")
        scopes = value.get("scopes", ())
        if isinstance(scopes, str):
            scopes = tuple(item for item in scopes.split() if item)
        if not isinstance(scopes, (list, tuple)) or not all(
            isinstance(item, str) for item in scopes
        ):
            raise RegistryError("auth scopes must be a list of strings")
        token_url = value.get("token_url")
        return cls(
            type=kind,
            vault_key=str(value["vault_key"]) if value.get("vault_key") else None,
            header=header,
            prefix=prefix,
            token_url=str(token_url) if token_url else None,
            client_id_vault_key=(
                str(value["client_id_vault_key"]) if value.get("client_id_vault_key") else None
            ),
            client_secret_vault_key=(
                str(value["client_secret_vault_key"])
                if value.get("client_secret_vault_key")
                else None
            ),
            scopes=tuple(scopes),
            audience=str(value["audience"]) if value.get("audience") else None,
        )


@dataclass(frozen=True)
class RateLimitConfig:
    requests_per_minute: int = 60
    burst: int = 10

    def __post_init__(self) -> None:
        if self.requests_per_minute < 1 or self.burst < 1:
            raise RegistryError("rate limits must be positive")
        if self.burst > self.requests_per_minute:
            # A burst larger than a full minute is allowed, but cap it to avoid an
            # accidental unbounded configuration.
            if self.burst > 1000:
                raise RegistryError("rate-limit burst is too large")

    @classmethod
    def from_value(cls, value: Any) -> RateLimitConfig:
        if value is None:
            return cls()
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if value <= 0 or int(value) != value:
                raise RegistryError("rate limits must be positive integers")
            return cls(requests_per_minute=int(value), burst=int(value))
        if isinstance(value, str):
            match = re.fullmatch(r"\s*(\d+)\s*(?:/\s*(minute|min|second|sec|s|m))?\s*", value)
            if not match:
                raise RegistryError("rate_limit must be a number or e.g. '60/min'")
            amount = int(match.group(1))
            if amount < 1:
                raise RegistryError("rate limits must be positive")
            unit = match.group(2) or "minute"
            if unit in {"second", "sec", "s"}:
                return cls(requests_per_minute=max(1, amount * 60), burst=max(1, amount))
            return cls(requests_per_minute=amount, burst=amount)
        if not isinstance(value, dict):
            raise RegistryError("rate_limit must be a number, string, or mapping")
        rpm = value.get("requests_per_minute", value.get("rpm", 60))
        burst = value.get("burst", rpm)
        if isinstance(rpm, bool) or isinstance(burst, bool):
            raise RegistryError("rate limits must be integers")
        try:
            if (
                isinstance(rpm, float)
                and not math.isfinite(rpm)
                or isinstance(burst, float)
                and not math.isfinite(burst)
                or int(rpm) != rpm
                or int(burst) != burst
            ):
                raise ValueError("fractional or non-finite rate limit")
            return cls(requests_per_minute=int(rpm), burst=int(burst))
        except (TypeError, ValueError) as exc:
            raise RegistryError("rate limits must be integers") from exc


@dataclass(frozen=True)
class ServerConfig:
    server_id: str
    enabled: bool = True
    transport: str = "stdio"
    command: tuple[str, ...] = ()
    url: str | None = None
    cwd: str | None = None
    env: dict[str, str] = field(default_factory=dict)
    env_vault: dict[str, str] = field(default_factory=dict)
    auth: AuthConfig = field(default_factory=AuthConfig)
    allowed_domains: tuple[str, ...] = ()
    rate_limit: RateLimitConfig = field(default_factory=RateLimitConfig)
    consent_level: RiskLevel = RiskLevel.MEDIUM
    ttl_seconds: float = 300.0
    timeout_seconds: float = 30.0
    allow_insecure_local: bool = False
    openapi_url: str | None = None
    base_url: str | None = None
    allowed_operations: tuple[str, ...] | None = None
    tool_consent: dict[str, RiskLevel] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not _SERVER_ID.fullmatch(self.server_id):
            raise RegistryError(f"invalid server_id: {self.server_id!r}")
        if self.transport not in _TRANSPORTS:
            raise RegistryError(f"unsupported transport: {self.transport}")
        if self.enabled and self.transport == "stdio" and not self.command and not self.openapi_url:
            raise RegistryError(f"stdio server {self.server_id} requires command")
        if self.enabled and self.transport != "stdio" and not self.url:
            raise RegistryError(f"HTTP server {self.server_id} requires url")
        if (
            not math.isfinite(self.ttl_seconds)
            or not math.isfinite(self.timeout_seconds)
            or self.ttl_seconds < 0
            or self.timeout_seconds <= 0
        ):
            raise RegistryError("MCP cache TTLs and timeouts must be finite and valid")
        if self.allowed_operations is not None and not self.allowed_operations:
            # An explicitly empty operation list is a valid deny-all configuration.
            object.__setattr__(self, "allowed_operations", ())

    @classmethod
    def from_dict(cls, server_id: str, value: Any) -> ServerConfig:
        if not isinstance(value, dict):
            raise RegistryError(f"server {server_id} must be a mapping")
        known = {
            "enabled",
            "transport",
            "command",
            "url",
            "cwd",
            "env",
            "auth",
            "allowed_domains",
            "rate_limit",
            "consent_level",
            "ttl_seconds",
            "timeout_seconds",
            "allow_insecure_local",
            "openapi_url",
            "base_url",
            "allowed_operations",
            "env_vault",
            "tool_consent",
        }
        unknown = set(value) - known
        if unknown:
            raise RegistryError(f"unknown server fields for {server_id}: {sorted(unknown)}")
        transport = str(value.get("transport", "stdio")).lower()
        if transport in {"streamable-http", "http"}:
            transport = "streamable_http"
        command_value = value.get("command", ())
        if isinstance(command_value, str):
            command = tuple(shlex.split(command_value))
        elif isinstance(command_value, (list, tuple)) and all(
            isinstance(item, str) for item in command_value
        ):
            command = tuple(command_value)
        else:
            raise RegistryError(f"command for {server_id} must be a string or string list")
        env = value.get("env", {})
        if not isinstance(env, dict) or not all(
            isinstance(key, str) and isinstance(item, (str, int, float, bool))
            for key, item in env.items()
        ):
            raise RegistryError(f"env for {server_id} must be a scalar mapping")
        env_vault = value.get("env_vault", {})
        if not isinstance(env_vault, dict) or not all(
            isinstance(key, str) and isinstance(item, str) for key, item in env_vault.items()
        ):
            raise RegistryError(
                f"env_vault for {server_id} must map environment names to vault keys"
            )
        domains = value.get("allowed_domains", ())
        if isinstance(domains, str):
            domains = tuple(item.strip() for item in domains.split(",") if item.strip())
        if not isinstance(domains, (list, tuple)) or not all(
            isinstance(item, str) and item.strip() for item in domains
        ):
            raise RegistryError(f"allowed_domains for {server_id} must be a string list")
        operations = value.get("allowed_operations")
        if operations is not None:
            if isinstance(operations, str):
                operations = tuple(item.strip() for item in operations.split(",") if item.strip())
            if not isinstance(operations, (list, tuple)) or not all(
                isinstance(item, str) for item in operations
            ):
                raise RegistryError("allowed_operations must be a string list")
            operations = tuple(operations)
        try:
            consent = RiskLevel(str(value.get("consent_level", "MEDIUM")).upper())
            raw_tool_consent = value.get("tool_consent", {})
            if not isinstance(raw_tool_consent, dict):
                raise RegistryError("tool_consent must be a mapping")
            tool_consent = {
                str(tool_name): RiskLevel(str(level).upper())
                for tool_name, level in raw_tool_consent.items()
            }
        except ValueError as exc:
            raise RegistryError(f"invalid consent_level for {server_id}") from exc
        enabled = value.get("enabled", True)
        allow_insecure_local = value.get("allow_insecure_local", False)
        if not isinstance(enabled, bool) or not isinstance(allow_insecure_local, bool):
            raise RegistryError(
                f"enabled and allow_insecure_local for {server_id} must be booleans"
            )
        return cls(
            server_id=server_id,
            enabled=enabled,
            transport=transport,
            command=command,
            url=str(value["url"]) if value.get("url") else None,
            cwd=str(value["cwd"]) if value.get("cwd") else None,
            env={key: str(item) for key, item in env.items()},
            env_vault=dict(env_vault),
            auth=AuthConfig.from_dict(value.get("auth")),
            allowed_domains=tuple(item.strip().lower() for item in domains),
            rate_limit=RateLimitConfig.from_value(value.get("rate_limit")),
            consent_level=consent,
            ttl_seconds=float(value.get("ttl_seconds", 300)),
            timeout_seconds=float(value.get("timeout_seconds", 30)),
            allow_insecure_local=allow_insecure_local,
            openapi_url=str(value["openapi_url"]) if value.get("openapi_url") else None,
            base_url=str(value["base_url"]) if value.get("base_url") else None,
            allowed_operations=operations,
            tool_consent=tool_consent,
        )


class MCPRegistry:
    """In-memory, reloadable view of the operator registry."""

    def __init__(self, servers: dict[str, ServerConfig] | None = None) -> None:
        self.servers = dict(servers or {})

    @classmethod
    def from_dict(cls, document: Any) -> MCPRegistry:
        if not isinstance(document, dict):
            raise RegistryError("registry root must be a mapping")
        raw_servers = document.get("servers", document)
        if not isinstance(raw_servers, dict):
            raise RegistryError("servers must be a mapping")
        # Permit a top-level ``version`` alongside ``servers`` but not a loose
        # metadata key being mistaken for a server.
        if "servers" not in document:
            raw_servers = {key: value for key, value in document.items() if key != "version"}
        servers: dict[str, ServerConfig] = {}
        for server_id, value in raw_servers.items():
            if not isinstance(server_id, str):
                raise RegistryError("server IDs must be strings")
            servers[server_id] = ServerConfig.from_dict(server_id, value)
        return cls(servers)

    @classmethod
    def load(cls, path: str | Path = DEFAULT_REGISTRY_PATH) -> MCPRegistry:
        registry_path = Path(path)
        try:
            document = yaml.safe_load(registry_path.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError) as exc:
            raise RegistryError(f"cannot read MCP registry: {registry_path}") from exc
        return cls.from_dict(document)

    @classmethod
    def load_default(cls) -> MCPRegistry:
        return cls.load(DEFAULT_REGISTRY_PATH)

    def get(self, server_id: str) -> ServerConfig | None:
        return self.servers.get(server_id)

    def enabled(self) -> list[ServerConfig]:
        return [config for config in self.servers.values() if config.enabled]

    def reload(self, path: str | Path = DEFAULT_REGISTRY_PATH) -> None:
        self.servers = self.load(path).servers
