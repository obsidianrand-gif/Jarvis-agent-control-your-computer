from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

import jarvis.core.mcp_client as client_module
from jarvis.config import Settings
from jarvis.core.mcp_client import MCPClientManager
from jarvis.core.mcp_registry import MCPRegistry


class _Vault:
    def get(self, key: str) -> str | None:
        return {
            "remote.client_id": "client-id",
            "remote.client_secret": "client-secret",
        }.get(key)

    def require(self, key: str) -> str:
        value = self.get(key)
        if value is None:
            raise KeyError(key)
        return value


class _Response:
    def raise_for_status(self) -> None:
        return

    def json(self) -> dict[str, Any]:
        return {"access_token": "oauth-access-token", "expires_in": 3600}


class _Client:
    calls: list[dict[str, Any]] = []

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args: Any) -> None:
        return

    async def post(self, url: str, **kwargs: Any) -> _Response:
        self.calls.append({"url": url, **kwargs})
        return _Response()


@pytest.mark.asyncio
async def test_oauth2_client_credentials_uses_vault_and_caches_token(
    tmp_path: Path, monkeypatch
) -> None:
    _Client.calls = []
    monkeypatch.setattr(client_module.httpx, "AsyncClient", _Client)
    registry = MCPRegistry.from_dict(
        {
            "servers": {
                "remote": {
                    "transport": "streamable_http",
                    "url": "https://api.example.com/mcp",
                    "allowed_domains": ["api.example.com", "auth.example.com"],
                    "auth": {
                        "type": "oauth2",
                        "token_url": "https://auth.example.com/token",
                        "client_id_vault_key": "remote.client_id",
                        "client_secret_vault_key": "remote.client_secret",
                        "scopes": ["tools.read"],
                    },
                }
            }
        }
    )
    manager = MCPClientManager(
        Settings(data_dir=tmp_path / "data"), registry=registry, vault=_Vault()
    )
    manager.register_registry()
    config = registry.get("remote")
    assert config is not None
    first = await manager.auth_headers(config)
    second = await manager.auth_headers(config)
    assert first == second == {"Authorization": "Bearer oauth-access-token"}
    assert len(_Client.calls) == 1
    assert _Client.calls[0]["data"]["grant_type"] == "client_credentials"
    assert _Client.calls[0]["data"]["scope"] == "tools.read"
