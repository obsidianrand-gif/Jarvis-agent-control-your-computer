from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest

_AGENT_ROOT = Path(__file__).resolve().parents[1] / "devices" / "windows-agent"
if str(_AGENT_ROOT) not in sys.path:
    sys.path.insert(0, str(_AGENT_ROOT))
_security = importlib.import_module("windows_agent.security")

AppAllowlist = _security.AppAllowlist
CommandAllowlist = _security.CommandAllowlist
PathSandbox = _security.PathSandbox


def test_command_allowlist_is_fixed_and_exact() -> None:
    commands = CommandAllowlist(
        {
            "list": {
                "executable": r"C:\Tools\list.exe",
                "args": ["--fixed"],
                "allowed_arguments": ["--safe"],
            },
            "sequence": {
                "executable": r"C:\Tools\list.exe",
                "allowed_argument_sets": [["--one", "--two"]],
            },
        }
    )
    assert commands.command("list").argv == (r"C:\Tools\list.exe", "--fixed")
    assert commands.command("list", ["--safe"]).argv == (
        r"C:\Tools\list.exe",
        "--fixed",
        "--safe",
    )
    with pytest.raises(PermissionError):
        commands.command("unknown")
    with pytest.raises(PermissionError):
        commands.command("list", ["--unsafe"])
    with pytest.raises(PermissionError):
        commands.command("list", ["--safe", ";calc"])
    with pytest.raises(PermissionError):
        commands.command("list", ["--safe", "--safe"])
    assert commands.command("sequence", ["--one", "--two"]).arguments == ("--one", "--two")
    with pytest.raises(PermissionError):
        commands.command("sequence", ["--one"])


def test_command_allowlist_rejects_shell_and_inline_powershell() -> None:
    with pytest.raises(ValueError, match="dynamic arguments"):
        CommandAllowlist(
            {
                "shell": {
                    "executable": r"C:\Windows\System32\cmd.exe",
                    "args": ["/c", "dir"],
                    "allowed_arguments": ["& calc"],
                }
            }
        )
    with pytest.raises(ValueError, match="inline or encoded"):
        CommandAllowlist(
            {
                "ps": {
                    "executable": r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
                    "args": ["-Command", "Get-Process"],
                }
            }
        )
    with pytest.raises(ValueError, match="absolute"):
        CommandAllowlist({"relative": {"executable": "calc.exe"}})


def test_powershell_allowlist_accepts_only_fixed_file_invocation() -> None:
    commands = CommandAllowlist(
        {
            "fixed": {
                "executable": r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
                "args": [
                    "-NoProfile",
                    "-NonInteractive",
                    "-ExecutionPolicy",
                    "Restricted",
                    "-File",
                    r"C:\Scripts\fixed.ps1",
                ],
            }
        }
    )
    assert commands.command("fixed").fixed_args[-1] == r"C:\Scripts\fixed.ps1"
    with pytest.raises(ValueError, match="unsupported PowerShell switch"):
        CommandAllowlist(
            {
                "bad": {
                    "executable": r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
                    "args": ["-WindowStyle", "Hidden", "-File", r"C:\Scripts\fixed.ps1"],
                }
            }
        )


def test_app_allowlist_requires_absolute_operator_paths() -> None:
    apps = AppAllowlist({"editor": r"C:\Tools\editor.exe"})
    assert apps.resolve("editor") == r"C:\Tools\editor.exe"
    with pytest.raises(PermissionError):
        apps.resolve("other")
    with pytest.raises(ValueError):
        AppAllowlist({"bad": "editor.exe"})


def test_path_sandbox_allows_only_resolved_descendants(tmp_path: Path) -> None:
    root = tmp_path / "allowed"
    root.mkdir()
    (root / "nested").mkdir()
    (root / "nested" / "note.txt").write_text("ok", encoding="utf-8")
    sandbox = PathSandbox([root])

    assert sandbox.resolve("nested/note.txt") == root / "nested" / "note.txt"
    assert sandbox.resolve(root / "nested" / "note.txt") == root / "nested" / "note.txt"
    assert sandbox.resolve(".") == root

    outside = tmp_path / "outside.txt"
    outside.write_text("no", encoding="utf-8")
    sibling = tmp_path / "allowed-evil"
    sibling.mkdir()
    (sibling / "secret.txt").write_text("no", encoding="utf-8")
    for candidate in (
        "../outside.txt",
        "nested/../../outside.txt",
        r"..\outside.txt",
        ".. /outside.txt",
        str(outside),
        str(sibling / "secret.txt"),
    ):
        with pytest.raises(PermissionError):
            sandbox.resolve(candidate)


def test_path_sandbox_rejects_symlink_escape(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("secret", encoding="utf-8")
    sandbox = PathSandbox([root])
    try:
        (root / "link").symlink_to(outside, target_is_directory=True)
        (root / "file-link").symlink_to(outside / "secret.txt")
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available to this test user")
    with pytest.raises(PermissionError):
        sandbox.resolve("link/secret.txt")
    with pytest.raises(PermissionError):
        sandbox.resolve("file-link")


def test_path_sandbox_rejects_windows_drive_escape_on_posix(tmp_path: Path) -> None:
    if sys.platform == "win32":
        pytest.skip("POSIX-only path semantics")
    sandbox = PathSandbox([tmp_path])
    with pytest.raises(PermissionError):
        sandbox.resolve(r"C:\outside\secret.txt")
