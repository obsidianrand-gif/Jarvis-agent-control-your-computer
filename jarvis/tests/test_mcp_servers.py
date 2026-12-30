from __future__ import annotations

import sys
from pathlib import Path

import pytest

from jarvis.config import Settings
from jarvis.core.mcp_bus import MCPBus, ServerSpec

PROJECT_ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.asyncio
async def test_system_server_stdio_round_trip() -> None:
    settings = Settings()
    bus = MCPBus(settings)
    bus.register(
        ServerSpec(
            server_id="system",
            transport="stdio",
            command=(sys.executable, str(PROJECT_ROOT / "mcp-servers" / "system" / "server.py")),
        )
    )
    tools = await bus.list_tools("system")
    assert "ping" in tools
    result = await bus.call_tool("system.ping", {"message": "hello"})
    assert result.ok is True
    assert result.status == "OK"


def test_remote_mcp_requires_tls() -> None:
    bus = MCPBus(Settings())
    with pytest.raises(ValueError, match="TLS"):
        bus.register(
            ServerSpec(
                server_id="system", transport="streamable_http", url="http://example.com/mcp"
            )
        )
