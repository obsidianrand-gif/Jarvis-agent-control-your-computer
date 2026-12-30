"""Pure security primitives for the Windows companion.

This module intentionally has no Windows or third-party imports so its allowlist and path
boundary behavior can be unit-tested on any development host.
"""

from __future__ import annotations

import copy
import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

_COMMAND_ID = re.compile(r"^[A-Za-z0-9_.-]+$")
_CONTROL_CHARACTERS = re.compile(r"[\x00-\x1f\x7f]")
_POWERSHELL_EXECUTABLES = {"powershell.exe", "pwsh.exe"}
_SHELL_EXECUTABLES = {
    "cmd.exe",
    "command.com",
    "powershell.exe",
    "pwsh.exe",
    "bash.exe",
    "sh.exe",
    "wscript.exe",
    "cscript.exe",
    "mshta.exe",
    "regsvr32.exe",
    "rundll32.exe",
}
_POWERSHELL_INLINE_SWITCHES = {"-command", "-encodedcommand", "-scriptblock", "-enc"}


def _absolute_executable(value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("executable must be a non-empty string")
    if _CONTROL_CHARACTERS.search(value):
        raise ValueError("executable contains control characters")
    windows = PureWindowsPath(value)
    posix = PurePosixPath(value)
    if not windows.is_absolute() and not posix.is_absolute():
        raise ValueError("executable must be an absolute path")
    if ".." in windows.parts or ".." in posix.parts:
        raise ValueError("executable cannot contain traversal segments")
    return value


def _string_list(value: Any, label: str) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)) or not all(isinstance(item, str) for item in value):
        raise ValueError(f"{label} must be a list of strings")
    if any(_CONTROL_CHARACTERS.search(item) for item in value):
        raise ValueError(f"{label} contains control characters")
    return tuple(value)


@dataclass(frozen=True)
class CommandSpec:
    """A fixed executable and fixed arguments plus explicitly allowed exact arguments."""

    command_id: str
    executable: str
    fixed_args: tuple[str, ...]
    arguments: tuple[str, ...] = ()
    timeout_seconds: float = 30.0
    max_output_bytes: int = 4000

    @property
    def argv(self) -> tuple[str, ...]:
        return (self.executable, *self.fixed_args, *self.arguments)


class CommandAllowlist:
    """Deny-by-default fixed-command registry.

    Dynamic arguments are disabled unless one exact value appears in ``allowed_arguments``
    or a complete sequence appears in ``allowed_argument_sets``. PowerShell is restricted to
    fixed ``-File`` scripts; inline/encoded command switches and
    dynamic PowerShell arguments are rejected during configuration loading.
    """

    _ALLOWED_KEYS = {
        "executable",
        "args",
        "allowed_arguments",
        "allowed_argument_sets",
        "timeout_seconds",
        "max_output_bytes",
        "description",
    }

    def __init__(self, entries: Mapping[str, Any]) -> None:
        if not isinstance(entries, Mapping):
            raise ValueError("command allowlist must be a JSON object")
        self._entries: dict[str, dict[str, Any]] = {}
        self._specs: dict[str, CommandSpec] = {}
        self._argument_sets: dict[str, tuple[tuple[str, ...], ...]] = {}
        for command_id, raw_entry in entries.items():
            if not isinstance(command_id, str) or not _COMMAND_ID.fullmatch(command_id):
                raise ValueError(f"invalid command ID: {command_id!r}")
            if not isinstance(raw_entry, Mapping):
                raise ValueError(f"invalid command allowlist entry: {command_id}")
            unknown = set(raw_entry) - self._ALLOWED_KEYS
            if unknown:
                raise ValueError(f"unknown command allowlist fields for {command_id}: {unknown}")
            if "executable" not in raw_entry:
                raise ValueError(f"command executable is required: {command_id}")
            executable = _absolute_executable(raw_entry["executable"])
            fixed_args = _string_list(raw_entry.get("args", []), "args")
            allowed_arguments = _string_list(
                raw_entry.get("allowed_arguments", []), "allowed_arguments"
            )
            raw_argument_sets = raw_entry.get("allowed_argument_sets", [])
            if not isinstance(raw_argument_sets, (list, tuple)) or not all(
                isinstance(item, (list, tuple)) for item in raw_argument_sets
            ):
                raise ValueError("allowed_argument_sets must be a list of string lists")
            argument_sets = tuple(
                _string_list(item, "allowed_argument_sets") for item in raw_argument_sets
            )
            if allowed_arguments and argument_sets:
                raise ValueError("configure allowed_arguments or allowed_argument_sets, not both")
            timeout = raw_entry.get("timeout_seconds", 30.0)
            if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
                raise ValueError("timeout_seconds must be numeric")
            if not 1 <= float(timeout) <= 60:
                raise ValueError("timeout_seconds must be between 1 and 60")
            max_output = raw_entry.get("max_output_bytes", 4000)
            if isinstance(max_output, bool) or not isinstance(max_output, int):
                raise ValueError("max_output_bytes must be an integer")
            if not 1 <= max_output <= 64_000:
                raise ValueError("max_output_bytes must be between 1 and 64000")
            self._validate_powershell(executable, fixed_args, allowed_arguments, argument_sets)
            if PureWindowsPath(executable).name.lower() in _SHELL_EXECUTABLES and (
                allowed_arguments or argument_sets
            ):
                raise ValueError("shell/interpreter dynamic arguments are not allowlisted")
            entry = copy.deepcopy(dict(raw_entry))
            entry["executable"] = executable
            entry["args"] = list(fixed_args)
            entry["allowed_arguments"] = list(allowed_arguments)
            entry["allowed_argument_sets"] = [list(item) for item in argument_sets]
            self._entries[command_id] = entry
            self._argument_sets[command_id] = argument_sets
            self._specs[command_id] = CommandSpec(
                command_id=command_id,
                executable=executable,
                fixed_args=fixed_args,
                timeout_seconds=float(timeout),
                max_output_bytes=max_output,
            )

    @staticmethod
    def _validate_powershell(
        executable: str,
        fixed_args: tuple[str, ...],
        allowed_arguments: tuple[str, ...],
        argument_sets: tuple[tuple[str, ...], ...],
    ) -> None:
        if PureWindowsPath(executable).name.lower() not in _POWERSHELL_EXECUTABLES:
            return
        if allowed_arguments or argument_sets:
            raise ValueError("dynamic PowerShell arguments are not allowlisted")
        lowered = [item.lower() for item in fixed_args]
        safe_flags = {"-nologo", "-noprofile", "-noninteractive"}
        safe_value_switches = {"-executionpolicy"}
        index = 0
        while index < len(lowered):
            item = lowered[index]
            if item in _POWERSHELL_INLINE_SWITCHES or any(
                item.startswith(f"{switch}=") for switch in _POWERSHELL_INLINE_SWITCHES
            ):
                raise ValueError("inline or encoded PowerShell commands are not allowlisted")
            if item in safe_flags:
                index += 1
                continue
            if item in safe_value_switches:
                if index + 1 >= len(fixed_args):
                    raise ValueError(f"PowerShell switch requires a value: {item}")
                index += 2
                continue
            if item == "-file" or item.startswith("-file="):
                script = (
                    fixed_args[index + 1]
                    if item == "-file" and index + 1 < len(fixed_args)
                    else item.split("=", 1)[-1]
                )
                if (
                    not _is_absolute(script)
                    or ".." in PureWindowsPath(script).parts
                    or ".." in PurePosixPath(script).parts
                ):
                    raise ValueError("PowerShell -File requires an absolute script path")
                index += 2 if item == "-file" else 1
                continue
            raise ValueError(f"unsupported PowerShell switch: {item}")

    @classmethod
    def from_env(cls, variable: str = "JARVIS_WINDOWS_COMMAND_ALLOWLIST") -> CommandAllowlist:
        raw = os.getenv(variable, "")
        if not raw.strip():
            raise RuntimeError(
                f"Set {variable} to a JSON object of fixed commands; arbitrary shell commands "
                "are not permitted"
            )
        try:
            value = json.loads(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError("command allowlist must be valid JSON") from exc
        return cls(value)

    def command(self, command_id: str, arguments: list[str] | None = None) -> CommandSpec:
        spec = self._specs.get(command_id)
        if spec is None:
            raise PermissionError(f"command is not allowlisted: {command_id}")
        if arguments is not None and not isinstance(arguments, (list, tuple)):
            raise ValueError("command arguments must be a list of strings")
        dynamic = list(arguments or [])
        if any(not isinstance(item, str) for item in dynamic):
            raise ValueError("command arguments must be strings")
        allowed = set(self._entries[command_id].get("allowed_arguments", []))
        allowed_sets = self._argument_sets.get(command_id, ())
        if dynamic:
            exact_sequence = tuple(dynamic) in allowed_sets
            exact_single_value = len(dynamic) == 1 and dynamic[0] in allowed
            if not exact_sequence and not exact_single_value:
                raise PermissionError("command argument sequence is not exactly allowlisted")
        return CommandSpec(
            command_id=spec.command_id,
            executable=spec.executable,
            fixed_args=spec.fixed_args,
            arguments=tuple(dynamic),
            timeout_seconds=spec.timeout_seconds,
            max_output_bytes=spec.max_output_bytes,
        )

    def as_dict(self) -> dict[str, dict[str, Any]]:
        return copy.deepcopy(self._entries)


def _is_absolute(value: str) -> bool:
    return PureWindowsPath(value).is_absolute() or PurePosixPath(value).is_absolute()


class AppAllowlist:
    """Absolute executable mapping for launch_app; no user-supplied command line is accepted."""

    def __init__(self, entries: Mapping[str, str]) -> None:
        if not isinstance(entries, Mapping):
            raise ValueError("app allowlist must be a JSON object")
        self._entries: dict[str, str] = {}
        for app_id, executable in entries.items():
            if not isinstance(app_id, str) or not _COMMAND_ID.fullmatch(app_id):
                raise ValueError(f"invalid app ID: {app_id!r}")
            self._entries[app_id] = _absolute_executable(executable)

    @classmethod
    def from_env(cls, variable: str = "JARVIS_WINDOWS_APP_ALLOWLIST") -> AppAllowlist:
        raw = os.getenv(variable, "")
        if not raw.strip():
            raise RuntimeError(f"Set {variable} to a JSON object of app IDs and absolute paths")
        try:
            value = json.loads(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError("app allowlist must be valid JSON") from exc
        return cls(value)

    def resolve(self, app_id: str) -> str:
        try:
            return self._entries[app_id]
        except KeyError as exc:
            raise PermissionError(f"application is not allowlisted: {app_id}") from exc


class PathSandbox:
    """Resolve paths only beneath operator-approved roots.

    Traversal segments are rejected even when they would remain inside a root. Resolution follows
    existing symlinks before the containment check, so a link to an outside file is rejected.
    """

    def __init__(self, roots: list[str | Path] | tuple[str | Path, ...]) -> None:
        if isinstance(roots, (str, Path)):
            roots = [roots]
        resolved = tuple(Path(item).expanduser().resolve() for item in roots)
        if not resolved:
            raise ValueError("at least one path root is required")
        self.roots = resolved

    @classmethod
    def from_env(
        cls,
        root_variable: str = "JARVIS_WINDOWS_FILE_ROOT",
        roots_variable: str = "JARVIS_WINDOWS_FILE_ALLOWED_ROOTS",
    ) -> PathSandbox:
        configured = os.getenv(roots_variable, "")
        values = [item.strip() for item in configured.split(",") if item.strip()]
        if not values:
            default = os.getenv(root_variable, "")
            if not default.strip():
                raise RuntimeError(f"Set {root_variable} or {roots_variable}")
            values = [default]
        return cls(values)

    def resolve(self, path: str | Path, *, base: str | Path | None = None) -> Path:
        if not isinstance(path, (str, Path)):
            raise ValueError("path must be a string or Path")
        raw = str(path)
        if not raw.strip() or "\x00" in raw:
            raise ValueError("path must be a non-empty string without null bytes")
        # Check both separator styles on every host so Windows traversal cannot slip through a
        # POSIX test/development host (or vice versa).
        normalized = raw.replace("\\", "/")
        if any(
            part == ".." or (bool(part) and not part.strip(" .") and part.count(".") >= 2)
            for part in normalized.split("/")
        ):
            raise PermissionError("path traversal is not allowed")
        if raw.startswith(("\\\\?\\", "\\\\.\\")):
            raise PermissionError("Windows device paths are not allowed")
        windows = PureWindowsPath(raw)
        if os.name != "nt" and (windows.drive or raw.startswith("\\\\")):
            raise PermissionError("Windows paths are only valid on Windows")
        supplied = Path(raw).expanduser()
        if supplied.is_absolute():
            candidate = supplied.resolve()
        else:
            base_path = Path(base).expanduser().resolve() if base is not None else self.roots[0]
            candidate = (base_path / supplied).resolve()
        if not any(candidate.is_relative_to(root) for root in self.roots):
            raise PermissionError("path is outside the allowlisted folders")
        return candidate

    def relative(self, path: str | Path) -> str:
        candidate = self.resolve(path)
        root = next(root for root in self.roots if candidate.is_relative_to(root))
        return str(candidate.relative_to(root))


__all__ = [
    "AppAllowlist",
    "CommandAllowlist",
    "CommandSpec",
    "PathSandbox",
]
