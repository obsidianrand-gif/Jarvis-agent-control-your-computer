from __future__ import annotations

from pathlib import Path

import pytest

from jarvis.config import Settings


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        data_dir=tmp_path / "data",
        vault_path=tmp_path / "vault.age",
        timezone="UTC",
        default_kill_switch=False,
    )
