from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _load(relative: str, name: str):
    path = PROJECT_ROOT / relative
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.asyncio
async def test_system_sample_exposes_time_battery_and_volume() -> None:
    module = _load("mcp-servers/system/server.py", "jarvis_system_sample_test")
    tools = {tool.name for tool in await module.server.list_tools()}
    assert {"get_time", "get_battery", "get_volume"} <= tools
    assert module.get_time()["timezone"]
    assert isinstance(module.get_battery()["available"], bool)
    assert isinstance(module.get_volume()["available"], bool)
    with pytest.raises(PermissionError):
        module.set_volume(50)


def test_files_server_rejects_symlink_and_absolute_escape(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "allowed"
    root.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    (root / "link.txt").symlink_to(outside)
    monkeypatch.setenv("JARVIS_FILES_ROOT", str(root))
    monkeypatch.delenv("JARVIS_FILES_ALLOWED_ROOTS", raising=False)
    module = _load("mcp-servers/files/server.py", "jarvis_files_symlink_test")
    with pytest.raises(PermissionError):
        module.read_text("link.txt")
    with pytest.raises(PermissionError):
        module.read_text(str(outside))


@pytest.mark.asyncio
async def test_home_assistant_switches_and_climate_use_official_services(monkeypatch) -> None:
    module = _load("mcp-servers/homeassistant/server.py", "jarvis_ha_sample_test")
    calls: list[tuple[str, dict]] = []

    async def fake_service(service: str, payload: dict) -> dict:
        calls.append((service, payload))
        return {"ok": True, "status": 200}

    monkeypatch.setattr(module, "_service", fake_service)
    await module.switch_turn_on(["switch.fan"])
    await module.switch_turn_off(["switch.fan"])
    await module.climate_set_temperature("climate.living", 22.5)
    await module.climate_set_hvac_mode("climate.living", "heat")
    assert [call[0] for call in calls] == [
        "switch/turn_on",
        "switch/turn_off",
        "climate/set_temperature",
        "climate/set_hvac_mode",
    ]
    assert calls[2][1]["temperature"] == 22.5
    with pytest.raises(ValueError):
        await module.climate_set_hvac_mode("climate.living", "invalid")
    with pytest.raises(ValueError):
        await module.switch_turn_on(["light.not_a_switch"])
