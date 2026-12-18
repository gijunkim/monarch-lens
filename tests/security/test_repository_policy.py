from __future__ import annotations

import subprocess
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _load_toml(path: Path) -> dict[str, object]:
    return tomllib.loads(path.read_text(encoding="utf-8"))


def test_codex_exposes_only_the_registry(tmp_path: Path) -> None:
    from monarch_lens.client_config import render_codex_config
    from monarch_lens.mcp.registry import TOOLS, Effect

    config = tomllib.loads(render_codex_config(tmp_path))
    server = config["mcp_servers"]["monarch_lens"]
    assert server["required"] is True
    assert server["default_tools_approval_mode"] == "prompt"
    assert server["enabled_tools"] == [tool.name for tool in TOOLS]
    assert server["tools"] == {tool.name: {"approval_mode": tool.approval_mode} for tool in TOOLS}
    assert all(t.approval_mode == "prompt" for t in TOOLS if t.effect == Effect.LOCAL_WRITE)


def test_private_state_is_git_ignored(tmp_path: Path) -> None:
    # Exercise Git's actual rules, including negations, without inspecting local data.
    (tmp_path / ".gitignore").write_bytes((ROOT / ".gitignore").read_bytes())
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)  # noqa: S607
    private = [
        ".env",
        ".env.local",
        ".private/money.db",
        ".private/policies/custom.json",
        ".codex/config.toml",
        ".agents/mcp_config.json",
        "session.pickle",
        "ledger.sqlite3-wal",
        "money.db-journal",
        "transactions.csv",
        "reports/monthly.html",
        "exports/statement.json",
        "config/goals.json",
        "scope_policy.json",
        "brief_policy.json",
        "card_benefits.json",
    ]
    public = ["config/goals.example.json", "src/monarch_lens/reports/service.py"]
    ignored = subprocess.run(
        ["git", "-c", "core.excludesFile=/dev/null", "check-ignore", "--stdin"],  # noqa: S607
        cwd=tmp_path,
        input="\n".join(private + public) + "\n",
        capture_output=True,
        text=True,
        check=True,
    )
    assert set(ignored.stdout.splitlines()) == set(private)


def test_monarch_community_client_is_exactly_pinned() -> None:
    pyproject = _load_toml(ROOT / "pyproject.toml")
    project = pyproject["project"]
    assert isinstance(project, dict)
    dependencies = project["dependencies"]
    assert isinstance(dependencies, list)
    assert "monarchmoneycommunity==1.7.1" in dependencies


def test_legacy_keychain_identities_and_path_domain(tmp_path: Path) -> None:
    import hashlib
    import os

    from monarch_lens.auth.keychain import KEYCHAIN_SERVICE, KEYCHAIN_USERNAME
    from monarch_lens.storage.keychain import (
        DATABASE_KEYCHAIN_SERVICE,
        DEFAULT_DATABASE_RELATIVE_PATH,
        database_keychain_username,
    )

    assert KEYCHAIN_SERVICE == "com.openai.local-money-agent.monarch"
    assert KEYCHAIN_USERNAME == "cookie-session-v1"
    assert DATABASE_KEYCHAIN_SERVICE == "com.openai.local-money-agent.database"
    assert DEFAULT_DATABASE_RELATIVE_PATH == Path(".private") / "money.db"
    synthetic = tmp_path / "ledger.db"
    digest = hashlib.sha256(
        b"local-money-agent/sqlcipher-key-path/v1\x00" + os.fsencode(synthetic)
    ).hexdigest()
    assert database_keychain_username(synthetic) == f"sqlcipher-database-key-path-v1:{digest}"


def test_package_metadata_and_console_scripts() -> None:
    from importlib.metadata import distribution

    project = distribution("monarch-lens")
    assert project.version == "0.3.0"
    assert {e.name: e.value for e in project.entry_points if e.group == "console_scripts"} == {
        "monarch-lens": "monarch_lens.cli:app",
        "monarch-lens-mcp": "monarch_lens.mcp.server:main",
    }
    assert not any(dep.startswith("cryptography") for dep in project.requires or [])
