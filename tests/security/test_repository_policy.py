from __future__ import annotations

import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _load_toml(path: Path) -> dict[str, object]:
    return tomllib.loads(path.read_text(encoding="utf-8"))


def test_codex_exposes_only_the_safety_gated_surface() -> None:
    config = _load_toml(ROOT / ".codex" / "config.toml")
    servers = config["mcp_servers"]
    assert isinstance(servers, dict)
    server = servers["monarch_money"]
    assert isinstance(server, dict)

    assert server["required"] is True
    assert server["default_tools_approval_mode"] == "prompt"
    assert set(server["enabled_tools"]) == {
        "money_check_auth",
        "money_get_accounts",
        "money_get_baseline",
        "money_get_investment_snapshot",
        "money_get_weekly_review",
        "money_get_monthly_close",
        "money_get_proposal",
        "money_get_metric_details",
        "money_get_spending_details",
        "money_get_subscription_review",
        "money_get_sync_status",
        "money_get_status",
        "money_get_transactions",
        "money_list_proposals",
        "money_prepare_budget_proposal",
        "money_sync",
    }

    tools = server["tools"]
    assert isinstance(tools, dict)
    assert set(tools) == set(server["enabled_tools"])
    assert all(tool["approval_mode"] == "approve" for tool in tools.values())


def test_private_state_is_git_ignored() -> None:
    patterns = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert ".private/" in patterns
    assert ".env" in patterns
    assert "*.pickle" in patterns


def test_vendor_provenance_is_pinned_and_not_runtime_enabled() -> None:
    provenance = _load_toml(ROOT / "vendor" / "monarch-mcp-server" / "UPSTREAM.toml")
    commit = provenance["commit"]
    assert isinstance(commit, str)
    assert len(commit) == 40

    policy = provenance["local_policy"]
    assert isinstance(policy, dict)
    assert policy == {
        "runtime_import_allowed": False,
        "plaintext_session_fallback_allowed": False,
        "fastmcp_tool_registration_allowed": False,
        "destructive_tools_allowed": False,
    }


def test_monarch_community_client_is_exactly_pinned() -> None:
    pyproject = _load_toml(ROOT / "pyproject.toml")
    project = pyproject["project"]
    assert isinstance(project, dict)
    dependencies = project["dependencies"]
    assert isinstance(dependencies, list)
    assert "monarchmoneycommunity==1.5.1" in dependencies
