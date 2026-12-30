from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from cryptography.fernet import Fernet
from mcp_types import CallToolResult, ListToolsResult, TextContent, Tool

from jarvis.config import Settings
from jarvis.core.mcp_client import DomainPolicy, MCPClientManager, ServerSpec
from jarvis.core.mcp_registry import MCPRegistry, RateLimitConfig, RegistryError
from jarvis.core.vault import EncryptedVault


class FakeVault:
    def __init__(self, values: dict[str, str] | None = None) -> None:
        self.values = values or {}

    def get(self, key: str) -> str | None:
        return self.values.get(key)

    def require(self, key: str) -> str:
        value = self.get(key)
        if value is None:
            raise KeyError(key)
        return value


class FakeClient:
    def __init__(self) -> None:
        self.list_calls = 0
        self.call_calls = 0
        self.failure: Exception | None = None

    async def list_tools(self, **kwargs: Any) -> ListToolsResult:
        self.list_calls += 1
        return ListToolsResult(
            tools=[
                Tool(
                    name="echo",
                    description="Echo a message",
                    input_schema={
                        "type": "object",
                        "properties": {"message": {"type": "string"}},
                        "required": ["message"],
                        "additionalProperties": False,
                    },
                )
            ]
        )

    async def call_tool(
        self, name: str, arguments: dict[str, Any], **kwargs: Any
    ) -> CallToolResult:
        self.call_calls += 1
        if self.failure:
            raise self.failure
        return CallToolResult(
            content=[TextContent(type="text", text=arguments["message"])],
            structured_content={"echo": arguments["message"]},
        )


def _manager(tmp_path: Path, client: FakeClient, **spec_kwargs: Any) -> MCPClientManager:
    settings = Settings(data_dir=tmp_path / "data", allowed_mcp_servers=("system",))

    @asynccontextmanager
    async def factory(config: Any):
        yield client

    manager = MCPClientManager(settings, vault=FakeVault(), client_factory=factory)
    manager.register(
        ServerSpec(
            server_id="system",
            transport="stdio",
            command=("unused",),
            **spec_kwargs,
        )
    )
    return manager


@pytest.mark.asyncio
async def test_discovery_cache_validation_and_call(tmp_path: Path) -> None:
    client = FakeClient()
    manager = _manager(tmp_path, client)
    first = await manager.discover_tools("system")
    second = await manager.discover_tools("system")
    assert first[0].tool_ref == "system.echo"
    assert second[0].input_schema == first[0].input_schema
    assert client.list_calls == 1

    invalid = await manager.call_tool("system.echo", {})
    assert invalid.status == "INVALID_ARGUMENTS"
    assert invalid.payload["error_code"] == "INVALID_ARGUMENTS"
    assert client.call_calls == 0

    valid = await manager.call_tool("system.echo", {"message": "hello"})
    assert valid.ok is True
    assert valid.payload["structuredContent"] == {"echo": "hello"}
    assert client.call_calls == 1


@pytest.mark.asyncio
async def test_unknown_tool_and_timeout_are_mapped(tmp_path: Path) -> None:
    client = FakeClient()
    manager = _manager(tmp_path, client)
    unknown = await manager.call_tool("system.missing", {})
    assert unknown.status == "UNKNOWN"
    assert unknown.payload["error_code"] == "UNKNOWN_TOOL"

    client.failure = TimeoutError("too slow")
    timed_out = await manager.call_tool("system.echo", {"message": "hello"})
    assert timed_out.status == "TIMEOUT"
    assert timed_out.retryable is True


@pytest.mark.asyncio
async def test_rate_limit_is_enforced_before_dispatch(tmp_path: Path) -> None:
    client = FakeClient()
    manager = _manager(
        tmp_path,
        client,
        rate_limit=RateLimitConfig(requests_per_minute=1, burst=1),
    )
    await manager.discover_tools("system")
    limited = await manager.call_tool("system.echo", {"message": "hello"})
    assert limited.status == "RATE_LIMITED"
    assert client.call_calls == 0


def test_registry_enable_disable_and_inline_secret_rejection() -> None:
    registry = MCPRegistry.from_dict(
        {
            "servers": {
                "system": {
                    "enabled": False,
                    "command": ["python", "server.py"],
                },
                "remote": {
                    "enabled": True,
                    "transport": "streamable_http",
                    "url": "https://api.example.com/mcp",
                    "allowed_domains": ["api.example.com"],
                    "auth": {"type": "api_key", "vault_key": "remote.key"},
                },
            }
        }
    )
    assert [item.server_id for item in registry.enabled()] == ["remote"]
    with pytest.raises(RegistryError, match="inline auth"):
        MCPRegistry.from_dict(
            {
                "servers": {
                    "bad": {
                        "command": ["python", "server.py"],
                        "auth": {"type": "api_key", "api_key": "do-not-commit"},
                    }
                }
            }
        )


@pytest.mark.asyncio
async def test_vault_api_key_and_domain_policy(tmp_path: Path) -> None:
    registry = MCPRegistry.from_dict(
        {
            "servers": {
                "remote": {
                    "transport": "streamable_http",
                    "url": "https://api.example.com/mcp",
                    "allowed_domains": ["api.example.com"],
                    "auth": {
                        "type": "api_key",
                        "vault_key": "remote.key",
                        "header": "X-API-Key",
                        "prefix": "",
                    },
                }
            }
        }
    )
    manager = MCPClientManager(
        Settings(data_dir=tmp_path / "data"),
        registry=registry,
        vault=FakeVault({"remote.key": "secret-value"}),
    )
    manager.register_registry()
    config = registry.get("remote")
    assert config is not None
    assert await manager.auth_headers(config) == {"X-API-Key": "secret-value"}
    DomainPolicy.validate("https://api.example.com/mcp", ("api.example.com",))
    with pytest.raises(PermissionError):
        DomainPolicy.validate("https://evil.example.net/mcp", ("api.example.com",))
    with pytest.raises(ValueError, match="TLS"):
        DomainPolicy.validate("http://api.example.com/mcp", ("api.example.com",))


def test_encrypted_vault_round_trip_does_not_store_plaintext(tmp_path: Path) -> None:
    path = tmp_path / "vault.json"
    vault = EncryptedVault(path, Fernet.generate_key().decode("ascii"))
    vault.set("remote.key", "secret-value")
    assert vault.require("remote.key") == "secret-value"
    assert "secret-value" not in path.read_text(encoding="utf-8")
