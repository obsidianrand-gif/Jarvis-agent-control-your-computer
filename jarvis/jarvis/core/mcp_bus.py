"""Compatibility facade for the schema-aware MCP client manager.

The agent still depends on ``MCPBus.call_tool``; new integrations can use
``MCPClientManager.discover_tools`` for cached JSON Schemas.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

from mcp import Client, Implementation
from mcp.client.stdio import StdioServerParameters

from jarvis.config import MCP_PROTOCOL_VERSION, Settings
from jarvis.core.mcp_client import MCPClientManager, ServerSpec, ToolSchema
from jarvis.core.mcp_registry import MCPRegistry
from jarvis.core.models import RiskLevel, ToolResult
from jarvis.core.vault import SecretVault

CLIENT_INFO = Implementation(name="jarvis-core", version="0.0.1")


class MCPBus:
    def __init__(
        self,
        settings: Settings | None = None,
        *,
        registry: MCPRegistry | str | Path | None = None,
        vault: SecretVault | None = None,
        manager: MCPClientManager | None = None,
        client_factory: Any = None,
    ) -> None:
        self.settings = settings or Settings()
        if isinstance(registry, (str, Path)):
            registry = MCPRegistry.load(registry)
        self.registry = registry
        self.manager = manager or MCPClientManager(
            self.settings,
            registry=registry,
            vault=vault,
            client_factory=client_factory,
        )
        self._servers: dict[str, ServerSpec] = {}

    def _sync_specs(self) -> None:
        self._servers = self.manager.specs

    def register(self, spec: ServerSpec) -> None:
        self.manager.register(spec)
        self._sync_specs()

    def register_registry(self) -> None:
        self.manager.register_registry()
        self._sync_specs()

    def register_default_servers(self) -> None:
        """Register enabled registry entries, or source-checkout legacy servers."""
        if self.registry is not None:
            self.register_registry()
            return
        project_root = Path(__file__).resolve().parents[2]
        scripts = {
            "system": "mcp-servers/system/server.py",
            "files": "mcp-servers/files/server.py",
            "home_assistant": "mcp-servers/homeassistant/server.py",
            "openapi_bridge": "mcp-servers/openapi-bridge/server.py",
            "jarvis.notification_hub": "mcp-servers/notification-hub/server.py",
            # windows_agent is a normal-user tray/WebSocket companion, not a stdio
            # subprocess. It is attached by DeviceConnectionManager after authentication.
        }
        for server_id, relative_path in scripts.items():
            script = project_root / relative_path
            if script.is_file():
                self.register(
                    ServerSpec(
                        server_id=server_id,
                        transport="stdio",
                        command=(sys.executable, str(script)),
                    )
                )

    def _client(self, spec: ServerSpec) -> Client:
        """Return an SDK client for legacy callers; dispatch uses the manager."""
        if spec.transport == "stdio":
            source: StdioServerParameters | str = StdioServerParameters(
                command=spec.command[0], args=list(spec.command[1:])
            )
        else:
            if not spec.url:
                raise ValueError("missing remote MCP URL")
            source = spec.url
        return Client(
            source,
            mode=MCP_PROTOCOL_VERSION,
            client_info=CLIENT_INFO,
            read_timeout_seconds=spec.timeout_seconds,
            cache=None,
        )

    async def discover_tools(self, server_id: str, *, refresh: bool = False) -> list[ToolSchema]:
        self._sync_specs()
        return await self.manager.discover_tools(server_id, refresh=refresh)

    async def list_tools(self, server_id: str) -> list[str]:
        return [tool.name for tool in await self.discover_tools(server_id)]

    async def tool_risk(self, tool_ref: str) -> RiskLevel | None:
        return await self.manager.tool_risk(tool_ref)

    async def call_tool(
        self,
        tool_ref: str,
        arguments: dict[str, Any],
        *,
        input_responses: dict[str, Any] | None = None,
    ) -> ToolResult:
        self._sync_specs()
        return await self.manager.call_tool(tool_ref, arguments, input_responses=input_responses)


__all__ = ["MCPBus", "MCPClientManager", "ServerSpec", "ToolSchema"]
