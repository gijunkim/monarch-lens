import json
import os
from pathlib import Path

import pytest
from typer.testing import CliRunner

from monarch_lens import cli
from monarch_lens.analytics.repository import AnalyticsDataError
from monarch_lens.app_context import AppContext
from monarch_lens.mcp.server import create_server
from monarch_lens.policies import MAX_POLICY_BYTES, load_policy
from monarch_lens.policies.models import BriefPolicy, GoalsPolicy
from tests.unit.test_mcp_facade import call


@pytest.mark.parametrize(
    "unsafe",
    ["symlink", "broken", "parent", "ancestor", "hardlink", "directory", "fifo", "oversize"],
)
def test_policy_requires_bounded_single_link_regular_file(tmp_path, unsafe):
    original = tmp_path / "data"
    original.mkdir()
    source = original / "goals.json"
    source.write_text('{"version":1,"goals":[{"label":"Synthetic"}]}')
    path = tmp_path / "candidate"
    if unsafe == "symlink":
        path.symlink_to(source)
    elif unsafe == "broken":
        path.symlink_to(tmp_path / "absent")
    elif unsafe == "parent":
        path.symlink_to(original)
        path = path / source.name
    elif unsafe == "ancestor":
        path.symlink_to(tmp_path)
        path = path / original.name / source.name
    elif unsafe == "hardlink":
        path.hardlink_to(source)
    elif unsafe == "directory":
        path.mkdir()
    elif unsafe == "fifo":
        os.mkfifo(path)
    else:
        path.write_text(source.read_text() + " " * MAX_POLICY_BYTES)
    with pytest.raises(AnalyticsDataError):
        load_policy(path, GoalsPolicy)


@pytest.mark.parametrize(
    "invalid",
    [
        b'{"version":true,"goals":[]}',
        b'{"version":1,"version":1,"goals":[{"label":"Example"}]}',
        b'{"version":1,"goals":[{"label":"Example","unknown":"discard"}]}',
        b'{"version":1,"goals":[{"label":"Example","target_usd":"NaN"}]}',
        b'{"version":1,"goals":[{"label":"Example","target_usd":-1}]}',
        b'{"version":1,"goals":[{"label":"Example","target_usd":"1.001"}]}',
        b'{"version":1,"goals":[{"label":"Example","due_date":"2026-02-30"}]}',
        b'{"version":1,"goals":[{"label":"Example","target_usd":true}]}',
        b"\xff",
        b'{"discard":',
        b"[]",
    ],
)
def test_invalid_policy_has_no_reflected_payload(tmp_path, invalid):
    path = tmp_path / "policy.json"
    assert load_policy(path, GoalsPolicy) is None
    path.write_bytes(invalid)
    with pytest.raises(AnalyticsDataError) as caught:
        load_policy(path, GoalsPolicy)
    assert "discard" not in str(caught.value)


def test_overlapping_categories_fail_closed(tmp_path):
    policy = tmp_path / "demo.json"
    config = json.loads(
        (Path(__file__).resolve().parents[2] / "config/brief_policy.example.json").read_text()
    )
    config["categories"][0]["monarch"].append("DINING")
    policy.write_text(json.dumps(config))
    with pytest.raises(AnalyticsDataError):
        load_policy(policy, BriefPolicy)


async def test_policy_failures_are_sanitized_offline(tmp_path, monkeypatch):
    app = AppContext(tmp_path / "synthetic.db")
    monkeypatch.setattr(cli, "AppContext", lambda _: app)
    app.policies.mkdir()
    path = app.policies / "brief_policy.json"
    path.write_text('{"discard":"discard"}')
    server = create_server(
        context=app, adapter_factory=lambda: pytest.fail("unexpected upstream read")
    )
    report = await call(server, "monarch_get_brief", {})
    result = CliRunner().invoke(cli.app, ["brief-page-data"])
    assert not report["ok"] and result.exit_code == 1 and not result.stdout
    assert "discard" not in result.output + repr(report)
    assert "database" not in vars(app)
