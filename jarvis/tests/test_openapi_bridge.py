from __future__ import annotations

import importlib.util
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest

from jarvis.config import Settings
from jarvis.core.mcp_bus import MCPBus
from jarvis.core.mcp_registry import MCPRegistry
from jarvis.core.openapi import OpenAPIBridge, OpenAPIError, OpenAPISpec

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _load_openapi_server():
    path = PROJECT_ROOT / "mcp-servers" / "openapi-bridge" / "server.py"
    spec = importlib.util.spec_from_file_location("jarvis_openapi_server_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _DemoHandler(BaseHTTPRequestHandler):
    def _send(self, value: Any) -> None:
        raw = json.dumps(value).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:  # noqa: N802 - HTTP handler API
        if self.path == "/openapi.json":
            self._send(self.server.document)
        else:
            self._send({"path": self.path, "ok": True})

    def do_POST(self) -> None:  # noqa: N802 - HTTP handler API
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length)
        content_type = self.headers.get("Content-Type", "")
        if content_type.startswith("application/json"):
            body: Any = json.loads(raw or b"{}")
        else:
            body = raw.decode("utf-8", errors="replace")
        self._send({"path": self.path, "received": body, "content_type": content_type})

    def log_message(self, *args: Any) -> None:
        return


@pytest.fixture
def demo_api():
    httpd = HTTPServer(("127.0.0.1", 0), _DemoHandler)
    httpd.document = {}
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    host = f"127.0.0.1:{httpd.server_port}"
    yield f"http://{host}", host, httpd
    httpd.shutdown()
    thread.join(timeout=2)
    httpd.server_close()


@pytest.mark.asyncio
async def test_openapi_bridge_denies_non_allowlisted_operation(tmp_path: Path, monkeypatch) -> None:
    spec_path = tmp_path / "openapi.json"
    spec_path.write_text(
        json.dumps(
            {
                "openapi": "3.1.0",
                "paths": {"/status": {"get": {"operationId": "getStatus"}}},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("JARVIS_OPENAPI_SPEC", str(spec_path))
    monkeypatch.setenv("JARVIS_OPENAPI_BASE_URL", "https://example.com")
    monkeypatch.setenv("JARVIS_OPENAPI_ALLOWED_OPERATIONS", "")
    server = _load_openapi_server()
    assert server.list_operations() == {"operations": ["getStatus"]}
    with pytest.raises(PermissionError, match="not allowlisted"):
        await server.request("getStatus")


@pytest.mark.asyncio
async def test_generated_tools_validate_and_execute_openapi_operations(demo_api) -> None:
    base_url, host, _ = demo_api
    document = {
        "openapi": "3.0.0",
        "servers": [{"url": base_url}],
        "paths": {
            "/users/{id}": {
                "get": {
                    "operationId": "getUser",
                    "parameters": [
                        {
                            "name": "id",
                            "in": "path",
                            "required": True,
                            "schema": {"type": "string"},
                        },
                        {"name": "verbose", "in": "query", "schema": {"type": "boolean"}},
                    ],
                }
            },
            "/users": {
                "post": {
                    "operationId": "createUser",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/UserInput"}
                            }
                        },
                    },
                }
            },
        },
        "components": {
            "schemas": {
                "UserInput": {
                    "type": "object",
                    "properties": {"name": {"type": "string"}},
                    "required": ["name"],
                    "additionalProperties": False,
                }
            }
        },
    }
    spec = await OpenAPISpec.from_source(
        document, allowed_domains=(host,), allow_insecure_local=True
    )
    bridge = OpenAPIBridge(
        spec,
        allowed_domains=(host,),
        allowed_operations=("getUser", "createUser"),
        allow_insecure_local=True,
    )
    assert set(spec.operations) == {"getUser", "createUser"}
    assert spec.operations["createUser"].input_schema["required"] == ["body"]
    result = await bridge.execute("getUser", {"id": "a b", "verbose": True})
    assert result["body"]["path"] == "/users/a%20b?verbose=true"
    created = await bridge.execute("createUser", {"body": {"name": "Ada"}})
    assert created["body"]["received"] == {"name": "Ada"}
    with pytest.raises(OpenAPIError, match="required"):
        await bridge.execute("getUser", {})
    with pytest.raises(OpenAPIError, match="required"):
        await bridge.execute("createUser", {"body": {}})


@pytest.mark.asyncio
async def test_remote_document_and_swagger_document_loading(demo_api) -> None:
    base_url, host, httpd = demo_api
    httpd.document = {
        "openapi": "3.0.0",
        "servers": [{"url": base_url}],
        "paths": {"/status": {"get": {"operationId": "getStatus"}}},
    }
    remote = await OpenAPISpec.from_source(
        f"{base_url}/openapi.json", allowed_domains=(host,), allow_insecure_local=True
    )
    assert "getStatus" in remote.operations

    swagger = await OpenAPISpec.from_source(
        {
            "swagger": "2.0",
            "schemes": ["http"],
            "host": host,
            "basePath": "/api",
            "paths": {"/status": {"get": {"operationId": "swaggerStatus"}}},
        },
        allowed_domains=(host,),
        allow_insecure_local=True,
    )
    assert swagger.base_url == f"{base_url}/api"
    assert "swaggerStatus" in swagger.operations


@pytest.mark.asyncio
async def test_registry_openapi_entry_needs_only_spec_and_domain(tmp_path: Path, demo_api) -> None:
    base_url, host, _ = demo_api
    document = {
        "openapi": "3.0.0",
        "paths": {"/status": {"get": {"operationId": "getStatus"}}},
    }
    spec_path = tmp_path / "demo-openapi.json"
    spec_path.write_text(json.dumps(document), encoding="utf-8")
    registry = MCPRegistry.from_dict(
        {
            "servers": {
                "demo": {
                    "enabled": True,
                    "openapi_url": str(spec_path),
                    "base_url": base_url,
                    "allowed_domains": [host],
                    "allow_insecure_local": True,
                    "allowed_operations": ["getStatus"],
                    "consent_level": "MEDIUM",
                }
            }
        }
    )
    bus = MCPBus(Settings(data_dir=tmp_path / "data"), registry=registry)
    bus.register_default_servers()
    tools = await bus.discover_tools("demo")
    assert [tool.name for tool in tools] == ["getStatus"]
    result = await bus.call_tool("demo.getStatus", {})
    assert result.ok is True
    assert result.payload["structuredContent"]["body"]["ok"] is True


@pytest.mark.asyncio
async def test_text_form_and_unschematized_json_bodies(demo_api) -> None:
    base_url, host, _ = demo_api
    document = {
        "openapi": "3.0.0",
        "servers": [{"url": base_url}],
        "paths": {
            "/text": {
                "post": {
                    "operationId": "sendText",
                    "requestBody": {
                        "required": True,
                        "content": {"text/plain": {}},
                    },
                }
            },
            "/form": {
                "post": {
                    "operationId": "sendForm",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/x-www-form-urlencoded": {
                                "schema": {
                                    "type": "object",
                                    "properties": {"name": {"type": "string"}},
                                    "required": ["name"],
                                }
                            }
                        },
                    },
                }
            },
            "/any": {
                "post": {
                    "operationId": "sendAny",
                    "requestBody": {
                        "required": True,
                        "content": {"application/json": {}},
                    },
                }
            },
        },
    }
    spec = await OpenAPISpec.from_source(
        document, allowed_domains=(host,), allow_insecure_local=True
    )
    bridge = OpenAPIBridge(
        spec,
        allowed_domains=(host,),
        allowed_operations=("*",),
        allow_insecure_local=True,
    )
    text = await bridge.execute("sendText", {"body": "hello"})
    assert text["body"]["received"] == "hello"
    form = await bridge.execute("sendForm", {"body": {"name": "Ada"}})
    assert "name=Ada" in form["body"]["received"]
    any_json = await bridge.execute("sendAny", {"body": {"arbitrary": [1, 2]}})
    assert any_json["body"]["received"] == {"arbitrary": [1, 2]}
