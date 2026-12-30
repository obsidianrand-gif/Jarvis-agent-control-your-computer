"""Safe system information MCP server (stdio).

Only local, read-only probes are enabled by default.  Volume writes require an
operator opt-in and invoke ``pactl`` directly, never through a shell.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from mcp.server.mcpserver import MCPServer

server = MCPServer(
    name="system",
    version="0.1.0",
    instructions="Local time, battery, and audio-volume information; no shell access.",
)


def _timezone() -> ZoneInfo:
    try:
        return ZoneInfo(os.getenv("JARVIS_TIMEZONE", "UTC"))
    except ZoneInfoNotFoundError as exc:
        raise ValueError("JARVIS_TIMEZONE is not a valid IANA timezone") from exc


@server.tool()
def ping(message: str = "pong") -> dict[str, str]:
    """Return a harmless health response."""
    return {"status": "ok", "message": message}


@server.tool()
def policy_status() -> dict[str, str]:
    """Describe the core policy without exposing local state or credentials."""
    return {
        "risk_levels": "LOW,MEDIUM,HIGH",
        "unknown_tools": "DENY",
        "high_risk": "SINGLE_INVOCATION_CONFIRMATION",
        "kill_switch": "MANAGED_BY_CORE",
    }


@server.tool(name="get_time")
def get_time() -> dict[str, str]:
    """Return the current local time and its IANA timezone."""
    timezone = _timezone()
    now = datetime.now(timezone)
    return {
        "local": now.isoformat(),
        "utc": now.astimezone(ZoneInfo("UTC")).isoformat(),
        "timezone": str(timezone),
    }


@server.tool(name="time")
def time_tool() -> dict[str, str]:
    """Alias for get_time."""
    return get_time()


def _battery() -> dict[str, str | int | bool]:
    supplies = Path("/sys/class/power_supply")
    if not supplies.is_dir():
        return {"available": False, "status": "unavailable"}
    for supply in sorted(supplies.iterdir()):
        try:
            if (supply / "type").read_text(encoding="utf-8").strip().lower() != "battery":
                continue
            capacity = int((supply / "capacity").read_text(encoding="utf-8").strip())
            status_path = supply / "status"
            status = (
                status_path.read_text(encoding="utf-8").strip()
                if status_path.exists()
                else "unknown"
            )
            return {"available": True, "percent": max(0, min(100, capacity)), "status": status}
        except (OSError, ValueError):
            continue
    return {"available": False, "status": "unavailable"}


@server.tool(name="get_battery")
def get_battery() -> dict[str, str | int | bool]:
    """Return battery percentage when the host exposes a battery; otherwise unavailable."""
    return _battery()


@server.tool(name="battery")
def battery() -> dict[str, str | int | bool]:
    """Alias for get_battery."""
    return _battery()


def _pactl(*arguments: str) -> subprocess.CompletedProcess[str] | None:
    executable = shutil.which("pactl")
    if not executable:
        return None
    try:
        return subprocess.run(  # noqa: S603 - fixed executable and argument vector
            [executable, *arguments],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


def _volume() -> dict[str, str | int | bool]:
    result = _pactl("get-sink-volume", "@DEFAULT_SINK@")
    if result is None or result.returncode != 0:
        return {"available": False, "status": "unavailable"}
    match = re.search(r"(\d+)%", result.stdout)
    if not match:
        return {"available": False, "status": "unavailable"}
    return {"available": True, "percent": int(match.group(1)), "source": "pactl"}


@server.tool(name="get_volume")
def get_volume() -> dict[str, str | int | bool]:
    """Return default audio sink volume when PulseAudio/PipeWire is available."""
    return _volume()


@server.tool(name="volume")
def volume() -> dict[str, str | int | bool]:
    """Alias for get_volume."""
    return _volume()


@server.tool()
def set_volume(percent: int) -> dict[str, str | int | bool]:
    """Set default sink volume (0–100); requires JARVIS_SYSTEM_ALLOW_VOLUME_CONTROL=1."""
    if not 0 <= percent <= 100:
        raise ValueError("percent must be between 0 and 100")
    if os.getenv("JARVIS_SYSTEM_ALLOW_VOLUME_CONTROL") != "1":
        raise PermissionError("volume control is disabled by operator policy")
    result = _pactl("set-sink-volume", "@DEFAULT_SINK@", f"{percent}%")
    if result is None or result.returncode != 0:
        return {"ok": False, "status": "unavailable"}
    return {"ok": True, "percent": percent}


if __name__ == "__main__":
    server.run(transport="stdio")
