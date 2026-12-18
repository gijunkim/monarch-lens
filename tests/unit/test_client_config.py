from __future__ import annotations

import os
from pathlib import Path

import pytest

from monarch_lens.client_config import (
    ClientConfigError,
    configure_codex,
    render_codex_config,
)


def _make_project(root: Path) -> None:
    (root / "pyproject.toml").write_text(
        '[project]\nname = "monarch-lens"\n',
        encoding="utf-8",
    )
    command = root / ".venv" / "bin" / "monarch-lens-mcp"
    command.parent.mkdir(parents=True)
    command.write_text("#!/bin/sh\n", encoding="utf-8")
    command.chmod(0o700)


def test_configure_codex_renders_current_absolute_checkout(tmp_path: Path) -> None:
    _make_project(tmp_path)

    config_path = configure_codex(tmp_path)

    assert config_path == tmp_path / ".codex" / "config.toml"
    assert config_path.read_text(encoding="utf-8") == render_codex_config(tmp_path)
    assert str(tmp_path / ".venv" / "bin" / "monarch-lens-mcp") in (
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

    with pytest.raises(ClientConfigError, match="not managed"):
        configure_codex(tmp_path)

    assert config_path.read_text(encoding="utf-8") == "[unrelated]\nkeep = true\n"


def test_antigravity_workspace_matches_registry(tmp_path: Path) -> None:
    import json

    from monarch_lens.client_config import configure_antigravity
    from monarch_lens.mcp.registry import TOOL_REGISTRY

    _make_project(tmp_path)
    path = configure_antigravity(tmp_path)
    assert path == tmp_path / ".agents" / "mcp_config.json"
    server = json.loads(path.read_text())["mcpServers"]["monarch_lens"]
    assert server["enabledTools"] == list(TOOL_REGISTRY)
    assert server["cwd"] == str(tmp_path)
    assert server["command"] == str(tmp_path / ".venv" / "bin" / "monarch-lens-mcp")
    assert configure_antigravity(tmp_path) == path
    path.write_text("{}")
    with pytest.raises(ClientConfigError, match="not managed"):
        configure_antigravity(tmp_path)
    assert path.read_text() == "{}"


@pytest.mark.parametrize(
    ("client", "target"),
    [("codex", ".codex/config.toml"), ("antigravity", ".agents/mcp_config.json")],
)
def test_cli_generates_workspace_config_only(tmp_path: Path, client: str, target: str) -> None:
    from typer.testing import CliRunner

    from monarch_lens.cli import app

    _make_project(tmp_path)
    result = CliRunner().invoke(app, [f"configure-{client}"])
    assert result.exit_code == 0
    assert (tmp_path / target).is_file()
    assert (tmp_path / target).stat().st_mode & 0o777 == 0o600
    assert "monarch_lens" in (tmp_path / target).read_text()


def test_antigravity_upgrades_exact_previous_surface_only(tmp_path: Path) -> None:
    import json

    from monarch_lens.client_config import configure_antigravity
    from monarch_lens.mcp.registry import TOOLS

    _make_project(tmp_path)
    path = configure_antigravity(tmp_path)
    generated = json.loads(path.read_text())
    previous = generated["mcpServers"]["monarch_lens"]
    previous["enabledTools"] = [tool.name for tool in TOOLS[:16]]
    path.write_text(json.dumps(generated, indent=2) + "\n")
    configure_antigravity(tmp_path)
    assert json.loads(path.read_text())["mcpServers"]["monarch_lens"]["enabledTools"] == [
        t.name for t in TOOLS
    ]
    previous["enabledTools"] = previous["enabledTools"][:1]
    path.write_text(json.dumps(generated, indent=2) + "\n")
    with pytest.raises(ClientConfigError):
        configure_antigravity(tmp_path)
