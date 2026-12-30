"""Operator-supplied, deny-by-default configuration for the Windows companion."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import PureWindowsPath
from typing import Any
from urllib.parse import urlsplit

from .security import AppAllowlist, CommandAllowlist, PathSandbox

_DEVICE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_COMMAND_ID = re.compile(r"^[A-Za-z0-9_.-]+$")


def _json(value: str, label: str) -> Any:
    try:
        return json.loads(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} must be valid JSON") from exc


def _absolute_script(value: Any, script_id: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"PowerShell script path is required: {script_id}")
    path = PureWindowsPath(value)
    if not path.is_absolute() or path.suffix.lower() != ".ps1" or ".." in path.parts:
        raise ValueError(f"PowerShell script must be an absolute .ps1 path: {script_id}")
    return value


@dataclass(frozen=True)
class WindowAllowlist:
    titles: tuple[str, ...] = ()

    @classmethod
    def from_env(cls, variable: str = "JARVIS_WINDOWS_WINDOW_ALLOWLIST") -> WindowAllowlist:
        raw = os.getenv(variable, "")
        if not raw.strip():
            return cls()
        value = _json(raw, variable)
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            raise ValueError(f"{variable} must be a JSON list of exact window titles")
        if any(not item or any(ord(char) < 32 for char in item) for item in value):
            raise ValueError("window titles must be non-empty and contain no control characters")
        return cls(tuple(value))

    def resolve(self, title: str) -> str:
        if title not in self.titles:
            raise PermissionError("window title is not allowlisted")
        return title


@dataclass(frozen=True)
class HotkeyAllowlist:
    # Values are fixed key names such as ["ctrl", "shift", "l"]. No caller-supplied
    # key combination is accepted by the backend.
    hotkeys: dict[str, tuple[str, ...]] = field(default_factory=dict)

    @classmethod
    def from_env(cls, variable: str = "JARVIS_WINDOWS_HOTKEY_ALLOWLIST") -> HotkeyAllowlist:
        raw = os.getenv(variable, "")
        if not raw.strip():
            return cls()
        value = _json(raw, variable)
        if not isinstance(value, dict):
            raise ValueError(f"{variable} must be a JSON object")
        result: dict[str, tuple[str, ...]] = {}
        for hotkey_id, keys in value.items():
            if not isinstance(hotkey_id, str) or not _COMMAND_ID.fullmatch(hotkey_id):
                raise ValueError("invalid hotkey ID")
            if (
                not isinstance(keys, list)
                or not keys
                or not all(
                    isinstance(key, str) and key and not any(ord(c) < 32 for c in key)
                    for key in keys
                )
            ):
                raise ValueError(f"invalid fixed hotkey: {hotkey_id}")
            if len(keys) > 4 or len(set(key.lower() for key in keys)) != len(keys):
                raise ValueError("hotkeys need at most four distinct keys")
            result[hotkey_id] = tuple(keys)
        return cls(result)

    def resolve(self, hotkey_id: str) -> tuple[str, ...]:
        try:
            return self.hotkeys[hotkey_id]
        except KeyError as exc:
            raise PermissionError("hotkey is not allowlisted") from exc


@dataclass(frozen=True)
class PowerShellAllowlist:
    scripts: dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_env(cls, variable: str = "JARVIS_WINDOWS_POWERSHELL_ALLOWLIST") -> PowerShellAllowlist:
        raw = os.getenv(variable, "")
        if not raw.strip():
            return cls()
        value = _json(raw, variable)
        if not isinstance(value, dict):
            raise ValueError(f"{variable} must be a JSON object")
        scripts: dict[str, str] = {}
        for script_id, path in value.items():
            if not isinstance(script_id, str) or not _COMMAND_ID.fullmatch(script_id):
                raise ValueError("invalid PowerShell script ID")
            scripts[script_id] = _absolute_script(path, script_id)
        return cls(scripts)

    def resolve(self, script_id: str) -> str:
        try:
            return self.scripts[script_id]
        except KeyError as exc:
            raise PermissionError("PowerShell script is not allowlisted") from exc


@dataclass(frozen=True)
class DeviceSettings:
    device_id: str
    orchestrator_url: str
    api_token: str = field(repr=False)
    commands: CommandAllowlist
    apps: AppAllowlist
    sandbox: PathSandbox
    windows: WindowAllowlist = field(default_factory=WindowAllowlist)
    hotkeys: HotkeyAllowlist = field(default_factory=HotkeyAllowlist)
    powershell: PowerShellAllowlist = field(default_factory=PowerShellAllowlist)
    allow_power: bool = False
    allow_insecure_websocket: bool = False

    @classmethod
    def from_env(cls) -> DeviceSettings:
        device_id = os.getenv("JARVIS_DEVICE_ID", "").strip()
        if not _DEVICE_ID.fullmatch(device_id):
            raise RuntimeError("Set JARVIS_DEVICE_ID to a stable device identifier")
        url = os.getenv("JARVIS_ORCHESTRATOR_WS_URL", "").strip()
        try:
            parsed = urlsplit(url)
            hostname = parsed.hostname
            _ = parsed.port  # Validate a configured port without including it in errors.
        except (TypeError, ValueError) as exc:
            raise RuntimeError("JARVIS_ORCHESTRATOR_WS_URL must be a valid WebSocket URL") from exc
        insecure = os.getenv("JARVIS_ALLOW_INSECURE_DEVICE_WS") == "1"
        if (
            not hostname
            or parsed.username
            or parsed.password
            or parsed.fragment
            or parsed.query
            or parsed.scheme not in ({"wss", "ws"} if insecure else {"wss"})
        ):
            raise RuntimeError(
                "Set JARVIS_ORCHESTRATOR_WS_URL to a wss:// URL without "
                "userinfo, query, or fragment"
            )
        token = os.getenv("JARVIS_DEVICE_API_TOKEN", "")
        if not token:
            raise RuntimeError("Set JARVIS_DEVICE_API_TOKEN; anonymous device sockets are disabled")
        return cls(
            device_id=device_id,
            orchestrator_url=url,
            api_token=token,
            commands=CommandAllowlist.from_env(),
            apps=AppAllowlist.from_env(),
            sandbox=PathSandbox.from_env(),
            windows=WindowAllowlist.from_env(),
            hotkeys=HotkeyAllowlist.from_env(),
            powershell=PowerShellAllowlist.from_env(),
            allow_power=os.getenv("JARVIS_WINDOWS_ALLOW_POWER") == "1",
            allow_insecure_websocket=insecure,
        )


__all__ = [
    "DeviceSettings",
    "HotkeyAllowlist",
    "PowerShellAllowlist",
    "WindowAllowlist",
]
