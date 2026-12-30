"""Small, privacy-bounded system telemetry collector."""

from __future__ import annotations

import ctypes
import os
import shutil
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


class TelemetryCollector:
    """Collect battery/CPU/disk/online values without collecting file contents."""

    def __init__(self) -> None:
        self._sequence = 0
        self._lock = threading.Lock()

    def collect(self, *, online: bool = True) -> dict[str, Any]:
        with self._lock:
            self._sequence += 1
            sequence = self._sequence
        metrics: dict[str, Any] = {
            "battery_percent": self._battery(),
            "cpu_percent": self._cpu(),
            "disk_percent": None,
            "disk_free_bytes": None,
            "online": online,
            "observed_at": datetime.now(UTC).isoformat(),
        }
        try:
            root = Path.home().anchor or os.path.abspath(os.sep)
            usage = shutil.disk_usage(root)
            metrics["disk_percent"] = round(usage.used / usage.total * 100, 2)
            metrics["disk_free_bytes"] = usage.free
        except (OSError, ValueError, ZeroDivisionError):
            # A missing metric is preferable to inventing a value.
            pass
        return {"sequence": sequence, "metrics": metrics}

    def offline(self, reason: str = "websocket_disconnected") -> dict[str, Any]:
        with self._lock:
            self._sequence += 1
            sequence = self._sequence
        return {
            "sequence": sequence,
            "metrics": {
                "online": False,
                "offline_reason": reason,
                "observed_at": datetime.now(UTC).isoformat(),
            },
        }

    @staticmethod
    def _battery() -> float | None:
        try:
            import psutil

            battery = psutil.sensors_battery()
            return round(battery.percent, 2) if battery is not None else None
        except (ImportError, AttributeError, OSError):
            pass
        if os.name != "nt":
            return None

        class SYSTEM_POWER_STATUS(ctypes.Structure):
            _fields_ = [
                ("ACESocketStatus", ctypes.c_byte),
                ("BatteryFlag", ctypes.c_byte),
                ("BatteryLifePercent", ctypes.c_byte),
                ("Reserved1", ctypes.c_byte),
                ("BatteryLifeTime", ctypes.c_uint32),
                ("BatteryFullLifeTime", ctypes.c_uint32),
            ]

        status = SYSTEM_POWER_STATUS()
        if ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(status)) == 0:
            return None
        # 255 means unknown; AC power does not imply a 100% battery charge.
        return float(status.BatteryLifePercent) if status.BatteryLifePercent != 255 else None

    @staticmethod
    def _cpu() -> float | None:
        try:
            import psutil

            return round(psutil.cpu_percent(interval=None), 2)
        except (ImportError, OSError):
            return None


__all__ = ["TelemetryCollector"]
