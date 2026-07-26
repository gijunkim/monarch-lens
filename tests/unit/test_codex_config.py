from __future__ import annotations

import os
from pathlib import Path

import pytest

from money_agent.codex_config import (
    GENERATED_MARKER,
    CodexConfigError,
    configure_codex,
    render_codex_config,
)


def _make_project(root: Path) -> None:
    (root / "pyproject.toml").write_text(
        '[project]\nname = "local-money-agent"\n',
        encoding="utf-8",
    )
    command = root / ".venv" / "bin" / "money-agent-mcp"
    command.parent.mkdir(parents=True)
    command.write_text("#!/bin/sh\n", encoding="utf-8")
    command.chmod(0o700)


def test_configure_codex_renders_current_absolute_checkout(tmp_path: Path) -> None:
    _make_project(tmp_path)

    config_path = configure_codex(tmp_path)

    assert config_path == tmp_path / ".codex" / "config.toml"
    assert config_path.read_text(encoding="utf-8") == render_codex_config(tmp_path)
    assert str(tmp_path / ".venv" / "bin" / "money-agent-mcp") in (
        config_path.read_text(encoding="utf-8")
    )
    assert os.stat(config_path).st_mode & 0o777 == 0o600


def test_configure_codex_refuses_to_overwrite_unmanaged_config(
    tmp_path: Path,
) -> None:
    _make_project(tmp_path)
    config_path = tmp_path / ".codex" / "config.toml"
    config_path.parent.mkdir()
    config_path.write_text("[unrelated]\nkeep = true\n", encoding="utf-8")

    with pytest.raises(CodexConfigError, match="not managed"):
        configure_codex(tmp_path)

    assert config_path.read_text(encoding="utf-8") == "[unrelated]\nkeep = true\n"


def test_checked_in_config_matches_generator() -> None:
    root = Path(__file__).resolve().parents[2]
    config_path = root / ".codex" / "config.toml"

    assert config_path.read_text(encoding="utf-8").startswith(GENERATED_MARKER)
    assert config_path.read_text(encoding="utf-8") == render_codex_config(root)
