"""Generic OpenAPI/Swagger-to-MCP server.

Each operation in the configured document becomes an MCP tool with its own input
schema.  The planner never supplies a URL: only the operator-configured document,
base URL, domains, and operation allowlist are used.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp_types import CallToolResult, TextContent, Tool

# Source-checkout execution does not require an editable install.  Installed
# deployments use the package normally; this only adds the repository root.
_PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from jarvis.core.openapi import OpenAPIBridge  # noqa: E402


class OpenAPIMCPServer(MCPServer):
    def __init__(self) -> None:
        super().__init__(
            name="openapi_bridge",
            version="0.1.0",
            instructions=(
                "Spec-driven OpenAPI/Swagger operations with per-operation schemas and allowlists."
            ),
        )
        self._bridge: OpenAPIBridge | None = None
        self._bridge_lock = asyncio.Lock()

    async def _ensure_bridge(self) -> OpenAPIBridge:
        if self._bridge is None:
            async with self._bridge_lock:
                if self._bridge is None:
                    self._bridge = await OpenAPIBridge.from_env()
        return self._bridge

    async def list_tools(self) -> list[Tool]:
        bridge = await self._ensure_bridge()
        return [
            Tool(
                name=operation.name,
                description=operation.operation.get("summary")
                or operation.operation.get("description")
                or f"{operation.method} {operation.path}",
                input_schema=operation.input_schema,
                _meta={
                    "openapi": {
                        "operationId": operation.operation_id,
                        "method": operation.method,
                        "path": operation.path,
                    }
                },
            )
            for operation in bridge.spec.operations.values()
            if bridge.allowed(operation)
        ]

    async def call_tool(
        self, name: str, arguments: dict[str, Any], context: Any = None
    ) -> CallToolResult:
        bridge = await self._ensure_bridge()
        result = await bridge.execute(name, arguments)
        return CallToolResult(
            content=[TextContent(type="text", text=json.dumps(result, default=str))],
            structured_content=result,
            is_error=False,
        )

    def list_operations(self) -> dict[str, list[str]]:
        """Compatibility helper for local operator tooling.

        Remote documents are loaded asynchronously by ``list_tools``/``call_tool``.
        This synchronous helper is intended for local files and non-async CLIs.
        """
        if self._bridge is None:
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                asyncio.run(self._ensure_bridge())
            else:
                # Compatibility only: older operator code calls this synchronous
                # helper from async tests.  Run the local loader in a short-lived
                # worker thread; normal MCP requests never use this path.
                with ThreadPoolExecutor(max_workers=1) as executor:
                    executor.submit(asyncio.run, self._ensure_bridge()).result()
        assert self._bridge is not None
        return self._bridge.list_operations()

    async def request(
        self,
        operation_id: str,
        path_params: dict[str, str] | None = None,
        query: dict[str, Any] | None = None,
        body: Any = None,
    ) -> dict[str, Any]:
        """Compatibility wrapper for the original generic bridge operation."""
        bridge = await self._ensure_bridge()
        return await bridge.request(operation_id, path_params, query, body)


server = OpenAPIMCPServer()


def list_operations() -> dict[str, list[str]]:
    return server.list_operations()


async def request(
    operation_id: str,
    path_params: dict[str, str] | None = None,
    query: dict[str, Any] | None = None,
    body: Any = None,
) -> dict[str, Any]:
    return await server.request(operation_id, path_params, query, body)


if __name__ == "__main__":
    transport = os.getenv("JARVIS_OPENAPI_TRANSPORT", "stdio").lower()
    if transport in {"streamable-http", "streamable_http", "http"}:
        server.run(
            transport="streamable-http",
            host=os.getenv("JARVIS_OPENAPI_HOST", "127.0.0.1"),
            port=int(os.getenv("JARVIS_OPENAPI_PORT", "8766")),
            stateless_http=True,
        )
    elif transport == "stdio":
        server.run(transport="stdio")
    else:
        raise SystemExit(f"unsupported OpenAPI transport: {transport}")
