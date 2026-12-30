"""Normal-user Windows operations behind the companion's strict tool boundary."""

from __future__ import annotations

import ctypes
import os
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any

from .security import CommandSpec
from .settings import DeviceSettings

_TOOL_NAMES = {
    "windows_agent.launch_app",
    "windows_agent.close_app",
    "windows_agent.focus_window",
    "windows_agent.send_hotkey",
    "windows_agent.type_text",
    "windows_agent.clipboard_read",
    "windows_agent.clipboard_write",
    "windows_agent.file_read",
    "windows_agent.file_write",
    "windows_agent.file_delete",
    "windows_agent.file_list",
    "windows_agent.screenshot",
    "windows_agent.ocr",
    "windows_agent.set_volume",
    "windows_agent.set_brightness",
    "windows_agent.set_sleep_state",
    "windows_agent.lock_workstation",
    "windows_agent.run_command",
    "windows_agent.run_powershell",
}


def _require_windows() -> None:
    if os.name != "nt":
        raise NotImplementedError("Windows operations require a Windows host")


def _args(arguments: Any, required: set[str], optional: set[str] | None = None) -> dict[str, Any]:
    if not isinstance(arguments, dict):
        raise ValueError("arguments must be an object")
    optional = optional or set()
    unknown = set(arguments) - required - optional
    missing = required - set(arguments)
    if unknown or missing:
        raise ValueError(f"invalid arguments; unknown={sorted(unknown)}, missing={sorted(missing)}")
    if "auth_verified" in arguments:
        raise PermissionError("device-supplied auth_verified is forbidden")
    return dict(arguments)


def _text(value: Any, label: str, *, maximum: int = 10_000, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or (not value and not allow_empty) or len(value) > maximum:
        raise ValueError(f"{label} must be a string of at most {maximum} characters")
    if "\x00" in value or any(ord(char) < 32 and char not in "\n\r\t" for char in value):
        raise ValueError(f"{label} contains forbidden control characters")
    return value


def _number(value: Any, label: str, minimum: float, maximum: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be numeric")
    if not minimum <= float(value) <= maximum:
        raise ValueError(f"{label} must be between {minimum} and {maximum}")
    return float(value)


def _output(data: bytes, limit: int) -> str:
    return data[:limit].decode("utf-8", errors="replace")


class WindowsBackend:
    """Dispatch one validated tool invocation; no method accepts a raw shell command."""

    def __init__(self, settings: DeviceSettings) -> None:
        self.settings = settings

    def execute(self, tool_ref: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if tool_ref not in _TOOL_NAMES:
            raise PermissionError(f"Windows tool is not implemented or allowed: {tool_ref}")
        method = getattr(self, tool_ref.removeprefix("windows_agent."))
        return method(arguments)

    def launch_app(self, arguments: dict[str, Any]) -> dict[str, Any]:
        _require_windows()
        values = _args(arguments, {"app_id"}, set())
        executable = self.settings.apps.resolve(_text(values["app_id"], "app_id", maximum=80))
        process = subprocess.Popen(  # noqa: S603
            [executable], shell=False, close_fds=True
        )
        return {"ok": True, "app_id": values["app_id"], "pid": process.pid}

    def close_app(self, arguments: dict[str, Any]) -> dict[str, Any]:
        _require_windows()
        values = _args(arguments, {"app_id"}, set())
        app_id = _text(values["app_id"], "app_id", maximum=80)
        executable = self.settings.apps.resolve(app_id)
        try:
            import psutil
        except ImportError as exc:
            raise RuntimeError("close_app requires the psutil Windows extra") from exc
        target = os.path.normcase(os.path.realpath(executable))
        closed = 0
        for process in psutil.process_iter(["pid", "exe"]):
            try:
                process_executable = process.info.get("exe")
                if (
                    not process_executable
                    or os.path.normcase(os.path.realpath(process_executable)) != target
                ):
                    continue
                process.terminate()
                process.wait(timeout=5)
                closed += 1
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.TimeoutExpired):
                continue
        return {"ok": True, "app_id": app_id, "closed": closed}

    def focus_window(self, arguments: dict[str, Any]) -> dict[str, Any]:
        _require_windows()
        values = _args(arguments, {"window_title"}, set())
        title = self.settings.windows.resolve(_text(values["window_title"], "window_title", 512))
        user32 = ctypes.windll.user32
        hwnd = user32.FindWindowW(None, title)
        if not hwnd:
            raise RuntimeError("allowlisted window was not found")
        user32.ShowWindowAsync(hwnd, 9)
        if not user32.SetForegroundWindow(hwnd):
            raise RuntimeError("Windows refused to focus the window")
        return {"ok": True, "window_title": title, "hwnd": hwnd}

    def send_hotkey(self, arguments: dict[str, Any]) -> dict[str, Any]:
        _require_windows()
        values = _args(arguments, {"hotkey_id"}, set())
        hotkey_id = _text(values["hotkey_id"], "hotkey_id", maximum=80)
        keys = self.settings.hotkeys.resolve(hotkey_id)
        lowered = [key.lower() for key in keys]
        if (
            "delete" in lowered
            and ("ctrl" in lowered or "control" in lowered)
            and ("alt" in lowered or "menu" in lowered)
        ):
            raise PermissionError("secure attention key combinations are forbidden")
        self._key_sequence(keys)
        return {"ok": True, "hotkey_id": hotkey_id}

    def type_text(self, arguments: dict[str, Any]) -> dict[str, Any]:
        _require_windows()
        values = _args(arguments, {"text"}, set())
        text = _text(values["text"], "text", maximum=10_000)
        self._send_unicode(text)
        return {"ok": True, "characters": len(text)}

    def clipboard_read(self, arguments: dict[str, Any]) -> dict[str, Any]:
        _require_windows()
        _args(arguments, set(), set())
        try:
            import win32clipboard
            import win32con
        except ImportError as exc:
            raise RuntimeError("clipboard requires pywin32") from exc
        win32clipboard.OpenClipboard()
        try:
            value = win32clipboard.GetClipboardData(win32con.CF_UNICODETEXT)
        finally:
            win32clipboard.CloseClipboard()
        if not isinstance(value, str):
            raise RuntimeError("clipboard does not contain text")
        return {"ok": True, "text": value[:100_000]}

    def clipboard_write(self, arguments: dict[str, Any]) -> dict[str, Any]:
        _require_windows()
        values = _args(arguments, {"text"}, set())
        text = _text(values["text"], "text", maximum=100_000, allow_empty=True)
        try:
            import win32clipboard
            import win32con
        except ImportError as exc:
            raise RuntimeError("clipboard requires pywin32") from exc
        win32clipboard.OpenClipboard()
        try:
            win32clipboard.EmptyClipboard()
            win32clipboard.SetClipboardText(text, win32con.CF_UNICODETEXT)
        finally:
            win32clipboard.CloseClipboard()
        return {"ok": True, "characters": len(text)}

    def file_read(self, arguments: dict[str, Any]) -> dict[str, Any]:
        _require_windows()
        values = _args(arguments, {"path"}, set())
        path = self.settings.sandbox.resolve(_text(values["path"], "path", maximum=4096))
        if not path.is_file():
            raise ValueError("file does not exist or is not a regular file")
        if path.stat().st_size > 1_000_000:
            raise ValueError("file exceeds the 1 MB read limit")
        return {"ok": True, "path": str(path), "text": path.read_text(encoding="utf-8")}

    def file_write(self, arguments: dict[str, Any]) -> dict[str, Any]:
        _require_windows()
        values = _args(arguments, {"path", "text"}, set())
        path = self.settings.sandbox.resolve(_text(values["path"], "path", maximum=4096))
        text = _text(values["text"], "text", maximum=1_000_000, allow_empty=True)
        parent = self.settings.sandbox.resolve(path.parent)
        parent.mkdir(parents=True, exist_ok=True)
        # Re-resolve after creating parents to catch a symlink introduced during setup.
        path = self.settings.sandbox.resolve(path)
        path.write_text(text, encoding="utf-8")
        return {"ok": True, "path": str(path), "bytes": len(text.encode("utf-8"))}

    def file_delete(self, arguments: dict[str, Any]) -> dict[str, Any]:
        _require_windows()
        values = _args(arguments, {"path"}, set())
        path = self.settings.sandbox.resolve(_text(values["path"], "path", maximum=4096))
        if not path.is_file() or path.is_symlink():
            raise ValueError("only regular files inside the sandbox can be deleted")
        path.unlink()
        return {"ok": True, "path": str(path)}

    def file_list(self, arguments: dict[str, Any]) -> dict[str, Any]:
        _require_windows()
        values = _args(arguments, {"path"}, set())
        path = self.settings.sandbox.resolve(_text(values["path"], "path", maximum=4096))
        if not path.is_dir():
            raise ValueError("directory does not exist")
        entries = sorted(path.iterdir(), key=lambda item: item.name.casefold())[:1000]
        return {
            "ok": True,
            "path": str(path),
            "entries": [{"name": item.name, "directory": item.is_dir()} for item in entries],
        }

    def screenshot(self, arguments: dict[str, Any]) -> dict[str, Any]:
        _require_windows()
        values = _args(arguments, set(), {"path"})
        image = self._capture_image()
        path = self._save_image(image, values.get("path"))
        return {
            "ok": True,
            "path": str(path),
            "relative_path": self.settings.sandbox.relative(path),
            "width": image.width,
            "height": image.height,
        }

    def ocr(self, arguments: dict[str, Any]) -> dict[str, Any]:
        _require_windows()
        values = _args(arguments, set(), {"path"})
        try:
            import pytesseract
            from PIL import Image
        except ImportError as exc:
            raise RuntimeError("OCR requires the Windows OCR extra and Tesseract") from exc
        if values.get("path"):
            path = self.settings.sandbox.resolve(_text(values["path"], "path", 4096))
            if not path.is_file():
                raise ValueError("image does not exist")
        else:
            path = self._save_image(self._capture_image(), None)
        with Image.open(path) as image:
            text = pytesseract.image_to_string(image)
        return {"ok": True, "path": str(path), "text": text[:100_000]}

    def set_volume(self, arguments: dict[str, Any]) -> dict[str, Any]:
        _require_windows()
        values = _args(arguments, {"level"}, set())
        level = _number(values["level"], "level", 0.0, 1.0)
        try:
            from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume
        except ImportError as exc:
            raise RuntimeError("volume control requires pycaw") from exc
        speakers = AudioUtilities.GetSpeakers()
        interface = speakers.Activate(IAudioEndpointVolume._iid_, None, None)
        volume = ctypes.cast(interface, ctypes.POINTER(IAudioEndpointVolume))
        volume.SetMasterVolumeLevelScalar(level, None)
        return {"ok": True, "level": level}

    def set_brightness(self, arguments: dict[str, Any]) -> dict[str, Any]:
        _require_windows()
        values = _args(arguments, {"level"}, set())
        level = int(_number(values["level"], "level", 0, 100))
        try:
            import win32com.client
        except ImportError as exc:
            raise RuntimeError("brightness control requires pywin32 and WMI support") from exc
        service = win32com.client.GetObject("winmgmts://./root/WMI")
        methods = list(service.InstancesOf("WmiMonitorBrightnessMethods"))
        if not methods:
            raise RuntimeError("no WMI brightness-capable monitor was found")
        for method in methods:
            method.WmiSetBrightness(0, level)
        return {"ok": True, "level": level}

    def set_sleep_state(self, arguments: dict[str, Any]) -> dict[str, Any]:
        _require_windows()
        values = _args(arguments, set(), {"action", "grace_seconds"})
        action = values.get("action", "sleep")
        grace = values.get("grace_seconds", 0)
        if action != "sleep" or isinstance(grace, bool) or not isinstance(grace, int):
            raise ValueError("only sleep with an integer grace_seconds is supported")
        if not 0 <= grace <= 300 or not self.settings.allow_power:
            raise PermissionError("power control requires explicit operator opt-in")
        if grace:
            time.sleep(grace)
        result = ctypes.windll.powrprof.SetSuspendState(0, 0, 0)
        if result == 0:
            raise RuntimeError("Windows declined the sleep request")
        return {"ok": True, "action": action}

    def lock_workstation(self, arguments: dict[str, Any]) -> dict[str, Any]:
        _require_windows()
        _args(arguments, set(), set())
        if not self.settings.allow_power:
            raise PermissionError("lock requires explicit operator power opt-in")
        if ctypes.windll.user32.LockWorkStation() == 0:
            raise RuntimeError("Windows declined to lock the workstation")
        return {"ok": True, "action": "lock"}

    def run_command(self, arguments: dict[str, Any]) -> dict[str, Any]:
        _require_windows()
        values = _args(arguments, {"command_id"}, {"arguments"})
        command_id = _text(values["command_id"], "command_id", maximum=80)
        dynamic = values.get("arguments", [])
        if not isinstance(dynamic, list) or not all(isinstance(item, str) for item in dynamic):
            raise ValueError("arguments must be a list of exact allowed strings")
        spec = self.settings.commands.command(command_id, dynamic)
        return self._run_spec(spec, command_id)

    def run_powershell(self, arguments: dict[str, Any]) -> dict[str, Any]:
        _require_windows()
        values = _args(arguments, {"script_id"}, set())
        script_id = _text(values["script_id"], "script_id", maximum=80)
        script = self.settings.powershell.resolve(script_id)
        executable = str(
            Path(os.getenv("SystemRoot", r"C:\Windows"))
            / "System32"
            / "WindowsPowerShell"
            / "v1.0"
            / "powershell.exe"
        )
        spec = CommandSpec(
            command_id=f"powershell:{script_id}",
            executable=executable,
            fixed_args=(
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Restricted",
                "-File",
                script,
            ),
            timeout_seconds=60,
            max_output_bytes=4000,
        )
        return self._run_spec(spec, script_id)

    def _run_spec(self, spec: CommandSpec, command_id: str) -> dict[str, Any]:
        try:
            result = subprocess.run(  # noqa: S603
                list(spec.argv),
                shell=False,
                capture_output=True,
                timeout=spec.timeout_seconds,
                check=False,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
        except subprocess.TimeoutExpired as exc:
            raise TimeoutError(f"allowlisted command timed out: {command_id}") from exc
        return {
            "ok": result.returncode == 0,
            "command_id": command_id,
            "exit_code": result.returncode,
            "stdout": _output(result.stdout, spec.max_output_bytes),
            "stderr": _output(result.stderr, spec.max_output_bytes),
        }

    @staticmethod
    def _capture_image() -> Any:
        try:
            from PIL import ImageGrab
        except ImportError as exc:
            raise RuntimeError("screenshots require Pillow") from exc
        return ImageGrab.grab(all_screens=True)

    def _save_image(self, image: Any, requested: Any) -> Path:
        if requested is None:
            relative = Path("screenshots") / f"{uuid.uuid4().hex}.png"
        else:
            relative = _text(requested, "path", maximum=4096)
            if Path(relative).suffix.lower() != ".png":
                raise ValueError("screenshot path must end in .png")
        path = self.settings.sandbox.resolve(relative)
        path.parent.mkdir(parents=True, exist_ok=True)
        path = self.settings.sandbox.resolve(path)
        image.save(path, format="PNG")
        return path

    @staticmethod
    def _key_code(key: str) -> int:
        lowered = key.lower()
        if len(lowered) == 1 and lowered.isalnum():
            return ord(lowered.upper())
        names = {
            "ctrl": 0x11,
            "control": 0x11,
            "shift": 0x10,
            "alt": 0x12,
            "menu": 0x12,
            "win": 0x5B,
            "enter": 0x0D,
            "tab": 0x09,
            "escape": 0x1B,
            "esc": 0x1B,
            "space": 0x20,
            "backspace": 0x08,
            "delete": 0x2E,
            "home": 0x24,
            "end": 0x23,
            "pageup": 0x21,
            "pagedown": 0x22,
        }
        if lowered in names:
            return names[lowered]
        if lowered.startswith("f") and lowered[1:].isdigit() and 1 <= int(lowered[1:]) <= 24:
            return 0x70 + int(lowered[1:]) - 1
        raise ValueError(f"unsupported hotkey key: {key}")

    @classmethod
    def _key_sequence(cls, keys: tuple[str, ...]) -> None:
        user32 = ctypes.windll.user32
        codes = [cls._key_code(key) for key in keys]
        for code in codes:
            user32.keybd_event(code, 0, 0, 0)
        for code in reversed(codes):
            user32.keybd_event(code, 0, 2, 0)

    @staticmethod
    def _send_unicode(text: str) -> None:
        class KEYBDINPUT(ctypes.Structure):
            _fields_ = [
                ("wV", ctypes.c_uint16),
                ("wScan", ctypes.c_uint16),
                ("dwFlags", ctypes.c_uint32),
                ("time", ctypes.c_uint32),
                ("dwExtraInfo", ctypes.c_size_t),
            ]

        class MOUSEINPUT(ctypes.Structure):
            _fields_ = [
                ("dx", ctypes.c_long),
                ("dy", ctypes.c_long),
                ("mouseData", ctypes.c_uint32),
                ("dwFlags", ctypes.c_uint32),
                ("time", ctypes.c_uint32),
                ("dwExtraInfo", ctypes.c_size_t),
            ]

        class HARDWAREINPUT(ctypes.Structure):
            _fields_ = [
                ("uMsg", ctypes.c_uint32),
                ("wParamL", ctypes.c_uint16),
                ("wParamH", ctypes.c_uint16),
            ]

        class INPUT_UNION(ctypes.Union):
            _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]

        class INPUT(ctypes.Structure):
            _fields_ = [("type", ctypes.c_uint32), ("union", INPUT_UNION)]

        # SendInput expects UTF-16 code units, including surrogate pairs for non-BMP
        # characters. The union must include MOUSEINPUT so INPUT has the Win32 size.
        encoded = text.encode("utf-16-le")
        inputs = (INPUT * (len(encoded) // 2 * 2))()
        index = 0
        for offset in range(0, len(encoded), 2):
            code_unit = int.from_bytes(encoded[offset : offset + 2], "little")
            for flags in (0x0004, 0x0004 | 0x0002):  # KEYEVENTF_UNICODE, then key up
                inputs[index].type = 1
                inputs[index].union.ki.wScan = code_unit
                inputs[index].union.ki.dwFlags = flags
                index += 1
        send_input = ctypes.windll.user32.SendInput
        send_input.argtypes = [ctypes.c_uint, ctypes.POINTER(INPUT), ctypes.c_int]
        send_input.restype = ctypes.c_uint
        sent = send_input(len(inputs), inputs, ctypes.sizeof(INPUT))
        if sent != len(inputs):
            raise RuntimeError("Windows did not inject the complete text sequence")


__all__ = ["WindowsBackend"]
