"""Normal-user Windows tray/WebSocket companion service.

Run with Python 3.12 on Windows after installing the project's ``windows`` extra.
There is no unauthenticated LAN listener and no arbitrary shell-command tool.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

from dotenv import load_dotenv
from windows_agent.client import DeviceClient
from windows_agent.settings import DeviceSettings
from windows_agent.tray import TrayConfirmationApp


def main() -> None:
    # A per-user .env is optional and is ignored by Git. Real environment variables
    # take precedence; no secret is written by the startup installer.
    load_dotenv(Path(__file__).with_name(".env"))
    settings = DeviceSettings.from_env()
    tray = TrayConfirmationApp()
    tray.start()
    client = DeviceClient(
        settings,
        confirmation_handler=tray.confirm,
        telemetry_interval=float(os.getenv("JARVIS_WINDOWS_TELEMETRY_INTERVAL", "60")),
    )
    tray.set_status(f"Connected identity: {settings.device_id}")
    try:
        asyncio.run(client.run())
    except KeyboardInterrupt:
        pass
    finally:
        tray.stop()


if __name__ == "__main__":
    main()
