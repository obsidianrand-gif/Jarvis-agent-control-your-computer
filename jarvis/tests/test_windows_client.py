from __future__ import annotations

import importlib
import json
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

_AGENT_ROOT = Path(__file__).resolve().parents[1] / "devices" / "windows-agent"
if str(_AGENT_ROOT) not in sys.path:
    sys.path.insert(0, str(_AGENT_ROOT))
_settings_module = importlib.import_module("windows_agent.settings")
_client_module = importlib.import_module("windows_agent.client")
_security = importlib.import_module("windows_agent.security")

DeviceSettings = _settings_module.DeviceSettings
ConfirmationChoice = _client_module.ConfirmationChoice
DeviceClient = _client_module.DeviceClient
DeviceClientConfigurationError = _client_module.DeviceClientConfigurationError


class FakeSocket:
    def __init__(self) -> None:
        self.messages: list[dict[str, Any]] = []

    async def send(self, raw: str) -> None:
        self.messages.append(json.loads(raw))


def _settings(tmp_path: Path) -> Any:
    return DeviceSettings(
        device_id="windows-test",
        orchestrator_url="wss://orchestrator.example.test/v1/devices/ws",
        api_token="not-for-urls",  # noqa: S106 - deterministic test credential
        commands=_security.CommandAllowlist({}),
        apps=_security.AppAllowlist({}),
        sandbox=_security.PathSandbox([tmp_path]),
    )


@pytest.mark.asyncio
async def test_high_confirmation_contains_proof_but_never_asserted_verification(
    tmp_path: Path,
) -> None:
    client = DeviceClient(
        _settings(tmp_path),
        confirmation_handler=lambda _: ConfirmationChoice(True, "pin", "1234"),
    )
    socket = FakeSocket()
    client._websocket = socket
    await client._confirm({"confirmation_id": "confirmation", "risk": "HIGH"})
    assert socket.messages == [
        {
            "type": "confirmation_response",
            "confirmation_id": "confirmation",
            "confirmed": True,
            "auth_method": "pin",
            "credential": "1234",
        }
    ]
    assert "auth_verified" not in socket.messages[0]


@pytest.mark.asyncio
async def test_medium_confirmation_does_not_forward_credentials(tmp_path: Path) -> None:
    client = DeviceClient(
        _settings(tmp_path),
        confirmation_handler=lambda _: ConfirmationChoice(True, "pin", "do-not-send"),
    )
    socket = FakeSocket()
    client._websocket = socket
    await client._confirm({"confirmation_id": "confirmation", "risk": "MEDIUM"})
    assert socket.messages[0]["confirmed"] is True
    assert "credential" not in socket.messages[0]
    assert "auth_method" not in socket.messages[0]


@pytest.mark.asyncio
async def test_execution_result_is_correlated_and_errors_are_redacted(tmp_path: Path) -> None:
    class Backend:
        def execute(self, tool_ref: str, arguments: dict[str, Any]) -> dict[str, Any]:
            raise RuntimeError("private local path and secret")

    client = DeviceClient(_settings(tmp_path), backend=Backend())
    socket = FakeSocket()
    client._websocket = socket
    await client._execute(
        {
            "execution_id": "execution",
            "request_id": "request",
            "tool_ref": "windows_agent.file_read",
            "arguments": {"path": "private.txt"},
        }
    )
    result = socket.messages[0]
    assert result["type"] == "action_result"
    assert result["execution_id"] == "execution"
    assert result["request_id"] == "request"
    assert result["ok"] is False
    assert "private local path" not in json.dumps(result)
    assert result["payload"] == {"error_type": "RuntimeError"}


def test_device_url_contains_identity_but_not_token(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    client = DeviceClient(settings)
    assert "device_id=windows-test" in client.url
    assert "not-for-urls" not in client.url
    configured_with_query = replace(
        settings, orchestrator_url="wss://orchestrator.example.test/ws?token=do-not-propagate"
    )
    assert "do-not-propagate" not in DeviceClient(configured_with_query).url


def test_malformed_device_urls_raise_configuration_errors(tmp_path: Path) -> None:
    for url in ("wss://[::1", "wss://orchestrator.example.test:not-a-port/ws"):
        client = DeviceClient(replace(_settings(tmp_path), orchestrator_url=url))
        with pytest.raises(DeviceClientConfigurationError):
            _ = client.url


def test_settings_wrap_malformed_url_errors(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("JARVIS_DEVICE_ID", "windows-test")
    monkeypatch.setenv("JARVIS_ORCHESTRATOR_WS_URL", "wss://[::1")
    monkeypatch.setenv("JARVIS_DEVICE_API_TOKEN", "not-for-errors")
    monkeypatch.delenv("JARVIS_ALLOW_INSECURE_DEVICE_WS", raising=False)
    with pytest.raises(RuntimeError, match="valid WebSocket URL") as error:
        DeviceSettings.from_env()
    assert "not-for-errors" not in str(error.value)
