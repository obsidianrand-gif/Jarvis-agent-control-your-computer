"""Filesystem MCP server confined to operator-allowlisted directories."""

from __future__ import annotations

import os
from pathlib import Path

from mcp.server.mcpserver import MCPServer

_DEFAULT_ROOT = Path(
    os.getenv("JARVIS_FILES_ROOT", str(Path.home() / ".local" / "share" / "jarvis" / "files"))
).expanduser()
ROOT = _DEFAULT_ROOT.resolve()
ROOT.mkdir(parents=True, exist_ok=True)
MAX_FILE_BYTES = 1024 * 1024

server = MCPServer(
    name="files",
    version="0.1.0",
    instructions=(
        "Read/write only beneath JARVIS_FILES_ROOT or JARVIS_FILES_ALLOWED_ROOTS; "
        "all writes require core HIGH-risk consent."
    ),
)


def _roots() -> tuple[Path, ...]:
    configured = os.getenv("JARVIS_FILES_ALLOWED_ROOTS", "")
    values = [item.strip() for item in configured.split(",") if item.strip()] or [str(ROOT)]
    return tuple(Path(value).expanduser().resolve() for value in values)


def _resolve(path: str) -> Path:
    if not path or "\x00" in path:
        raise ValueError("path must be a non-empty path without null bytes")
    supplied = Path(path).expanduser()
    if ".." in supplied.parts:
        raise PermissionError("path traversal is not allowed")
    candidate = supplied.resolve() if supplied.is_absolute() else (ROOT / supplied).resolve()
    if not any(candidate.is_relative_to(root) for root in _roots()):
        raise PermissionError("path is outside the allowlisted folders")
    return candidate


@server.tool()
def read_text(path: str, max_bytes: int = 65536) -> dict[str, str | int]:
    """Read a UTF-8 text file from an allowlisted folder."""
    if not 1 <= max_bytes <= MAX_FILE_BYTES:
        raise ValueError(f"max_bytes must be between 1 and {MAX_FILE_BYTES}")
    target = _resolve(path)
    if not target.is_file():
        raise FileNotFoundError(path)
    size = target.stat().st_size
    if size > max_bytes:
        raise ValueError("file exceeds max_bytes")
    return {"path": path, "text": target.read_text(encoding="utf-8"), "bytes": size}


@server.tool()
def write_text(path: str, content: str, overwrite: bool = False) -> dict[str, str | int | bool]:
    """Write text beneath an allowlisted folder; never follow an escaping symlink."""
    if len(content.encode("utf-8")) > MAX_FILE_BYTES:
        raise ValueError("content exceeds 1 MiB")
    target = _resolve(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    # Re-check after creating parent directories so a pre-existing symlink cannot
    # redirect the write outside the configured roots.
    target = _resolve(path)
    mode = "w" if overwrite else "x"
    with target.open(mode, encoding="utf-8") as handle:
        handle.write(content)
    return {"path": path, "bytes": target.stat().st_size, "overwrite": overwrite}


@server.tool()
def list_files(directory: str = ".", max_entries: int = 200) -> dict[str, object]:
    """List a bounded directory within an allowlisted folder (files only)."""
    if not 1 <= max_entries <= 1000:
        raise ValueError("max_entries must be between 1 and 1000")
    target = _resolve(directory)
    if not target.is_dir():
        raise NotADirectoryError(directory)
    entries = sorted(item for item in target.iterdir() if item.is_file())
    root = next(root for root in _roots() if target.is_relative_to(root))
    return {
        "directory": directory,
        "entries": [str(item.relative_to(root)) for item in entries[:max_entries]],
        "truncated": len(entries) > max_entries,
    }


if __name__ == "__main__":
    server.run(transport="stdio")
