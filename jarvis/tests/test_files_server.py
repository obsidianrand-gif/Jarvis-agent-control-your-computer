from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _load_files_server():
    path = PROJECT_ROOT / "mcp-servers" / "files" / "server.py"
    spec = importlib.util.spec_from_file_location("jarvis_files_server_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_files_server_confines_reads_and_writes(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("JARVIS_FILES_ROOT", str(tmp_path / "root"))
    server = _load_files_server()
    server.write_text("note.txt", "hello")
    assert server.read_text("note.txt")["text"] == "hello"
    with pytest.raises(PermissionError):
        server.read_text("../outside.txt")
