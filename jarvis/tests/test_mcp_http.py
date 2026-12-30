from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from jarvis.config import Settings
from jarvis.core.mcp_bus import MCPBus, ServerSpec

PROJECT_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def mcp_http_url() -> Iterator[str]:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    program = (
        "import runpy; "
        f"ns=runpy.run_path({str(PROJECT_ROOT / 'mcp-servers/system/server.py')!r}, "
        "run_name='http_test'); "
        f"ns['server'].run(transport='streamable-http', host='127.0.0.1', port={port}, "
        "stateless_http=True)"
    )
    environment = os.environ.copy()
    environment["PYTHONPATH"] = str(PROJECT_ROOT)
    process = subprocess.Popen(  # noqa: S603 - test-controlled interpreter and script
        [sys.executable, "-c", program],
        cwd=PROJECT_ROOT,
        env=environment,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise RuntimeError("MCP HTTP test server exited during startup")
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                    break
            except OSError:
                time.sleep(0.05)
        else:
            raise RuntimeError("MCP HTTP test server did not start")
        yield f"http://127.0.0.1:{port}/mcp"
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)


@pytest.mark.asyncio
async def test_streamable_http_discovery_and_call(mcp_http_url: str, tmp_path: Path) -> None:
    bus = MCPBus(Settings(data_dir=tmp_path / "data"))
    host = mcp_http_url.removeprefix("http://").removesuffix("/mcp")
    bus.register(
        ServerSpec(
            server_id="system",
            transport="streamable_http",
            url=mcp_http_url,
            allowed_domains=(host,),
            allow_insecure_local=True,
        )
    )
    tools = await bus.discover_tools("system")
    assert "ping" in {tool.name for tool in tools}
    result = await bus.call_tool("system.ping", {"message": "http"})
    assert result.ok is True
    assert result.payload["structuredContent"]["message"] == "http"
