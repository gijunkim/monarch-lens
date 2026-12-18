import json
from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path
from unittest.mock import Mock

import pytest
from typer.testing import CliRunner

from monarch_lens import cli
from monarch_lens.app_context import AppContext
from monarch_lens.brief.personal import benefits, goals
from monarch_lens.brief.service import build_page
from monarch_lens.mcp.server import create_server
from monarch_lens.monarch.sync_adapter import SyncTransactionTag
from monarch_lens.policies.models import BriefPolicy, CardBenefitsPolicy, GoalsPolicy
from monarch_lens.storage import StorageRepository
from tests.unit.test_analytics import _account, _category, _counts, _entry, _transaction
from tests.unit.test_analytics import analytics as analytics
from tests.unit.test_mcp_facade import call

EXAMPLES = Path(__file__).resolve().parents[2] / "config"


def template(name):
    return json.loads((EXAMPLES / f"{name}.example.json").read_text())


@pytest.fixture
def local(analytics):
    db = analytics._repository._database
    context = AppContext(db.path)
    context.database = db
    return context


def offline(local):
    return create_server(
        context=local, adapter_factory=lambda: pytest.fail("local read used Monarch")
    )


def assert_redacted(result):
    for marker in (
        "cash-account",
        "loan-account",
        "expense-category",
        "expense-mar",
        "subscription-jan",
        "tag-internal",
        "transaction_id",
        "account_id",
        "merchant_id",
        "hidden-source",
    ):
        assert marker not in repr(result)


async def test_search_one_snapshot_tags_and_filters(local, monkeypatch):
    store = StorageRepository(local.database)
    run = store.begin_run(
        kind="full",
        range_start=date(2026, 4, 1),
        range_end=date(2026, 4, 5),
        snapshot_at=datetime(2026, 4, 5, 12, tzinfo=UTC),
    )
    transaction = _transaction(
        identifier="hidden-source",
        day="2026-04-03",
        amount="-2.50",
        category_id="expense-category",
        category_name="Dining",
        merchant="Demo Shop",
    )
    store.publish(
        run.run_id,
        accounts=(_account(identifier="cash-account", is_asset=True, balance="50"),),
        categories=(
            _category(
                identifier="expense-category",
                name="Dining",
                group_identifier="expense-group",
                group_name="Living",
                group_type="expense",
            ),
        ),
        transactions=(
            replace(
                transaction,
                statement_name="SPECIAL",
                needs_review=True,
                tags=(SyncTransactionTag(id="tag-internal", name="Demo Tag"),),
            ),
        ),
        reconciliation=_counts(accounts=1, categories=1, transactions=1),
    )
    read = Mock(wraps=local.database.read_transaction)
    monkeypatch.setattr(local.database, "read_transaction", read)
    server = offline(local)
    params = dict(
        search="pecia",
        account="CASH",
        category="dIn",
        tag="tag",
        is_pending=False,
        needs_review=True,
        is_recurring=False,
        start_date="2026-04-03",
        end_date="2026-04-03",
    )
    filtered = await call(server, "monarch_search_transactions", params)
    read.assert_called_once()
    assert filtered["count"] == 1 and filtered["items"][0]["tags"] == ["Demo Tag"]
    assert filtered["items"][0]["amount"] == "-2.50"
    assert_redacted(filtered)
    for name, new in (
        ("is_pending", True),
        ("is_recurring", True),
        ("needs_review", False),
        ("category", "not here"),
        ("tag", "none"),
        ("account", "none"),
        ("search", "other"),
    ):
        result = await call(server, "monarch_search_transactions", {**params, name: new})
        assert result["count"] == 0
    page = await call(server, "monarch_search_transactions", {"limit": 1})
    assert page["truncated"] and page["next_offset"] == 1 and page["total_count"] > 1
    assert page["items"][0]["reference"] == filtered["items"][0]["reference"]
    last = await call(server, "monarch_search_transactions", {"offset": 1})
    assert not last["truncated"] and last["next_offset"] is None
    assert last["count"] == page["total_count"] - 1
    tags = await call(server, "monarch_get_tags", {})
    assert tags["report"]["items"] == [{"name": "Demo Tag", "transaction_count": 1}]
    assert_redacted(tags)


async def test_diagnostics_and_exact_cashflow(analytics, local, monkeypatch):
    rows = [_entry(day, "-10") for day in range(1, 5)]
    rows.extend(
        [
            _entry(5, "-31"),
            _entry(5, "-31", transaction_id="hidden-source"),
            _entry(5, "31"),
            _entry(6, "-3", "unknown"),
            _entry(7, "-30", is_pending=True),
        ]
    )
    snap = replace(local.source.load_snapshot(months=3), transactions=tuple(rows))
    monkeypatch.setattr(type(local.source), "load_snapshot", lambda self, *, months: snap)
    server = offline(local)
    diagnostics = (await call(server, "monarch_get_diagnostics", {"limit": 1}))["report"]
    assert diagnostics["counts"] == {
        "possible_duplicates": 2,
        "spending_anomalies": 2,
        "expense_offsets": 1,
        "unclassified": 1,
    }
    for key in diagnostics["counts"]:
        assert len(diagnostics[key]) == 1
        assert set(diagnostics[key][0]) == {
            "reference",
            "merchant",
            "date",
            "category",
            "account",
            "amount",
            "detail",
        }
    assert diagnostics["expense_offsets"][0]["amount"] == "31"
    assert diagnostics["duplicate_group_count"] == 1
    assert_redacted(diagnostics)
    period = {"start_date": "2026-03-05", "end_date": "2026-03-05"}
    cash = (await call(server, "monarch_get_cashflow", period))["report"]
    assert cash["gross_expenses"] == "62.00" and cash["expenses"] == "31.00"
    assert cash["expense_offsets"] == "31.00" and cash["savings"] == "-31.00"
    assert "transactions_unclassified" not in repr(cash)
    for args in (
        dict(period, months=1),
        {"start_date": "2026-03-05"},
        dict(period, start_date="2025-01-01"),
    ):
        assert not (await call(server, "monarch_get_cashflow", args))["ok"]


async def test_local_reports_and_absent_policy(local):
    server = offline(local)
    for tool in ("get_brief", "get_goals", "get_card_benefits"):
        assert (await call(server, "monarch_" + tool, {}))["report"] == {"status": "unconfigured"}
    cash = await call(server, "monarch_get_cashflow", {"months": 1})
    assert cash["report"]["savings"] == "590.00"
    recurring = await call(server, "monarch_get_recurring", {})
    first = recurring["report"]["candidates"][0]
    assert first["cadence"] == "monthly" and first["annualized_amount"] == "120.00"
    assert not first["price_changed"]
    local.policies.mkdir()
    for name in ("brief_policy", "goals", "card_benefits"):
        (local.policies / f"{name}.json").write_text(json.dumps(template(name)))
    for tool in ("get_brief", "get_goals", "get_card_benefits"):
        response = await call(server, "monarch_" + tool, {})
        assert response["ok"] and response["report"].get("status") != "unconfigured"
        assert_redacted(response)
    for group, expected in (
        ("merchant", "Synthetic Restaurant"),
        ("brief_bucket", "food"),
        ("category", "Dining"),
    ):
        result = await call(
            server, "monarch_get_spending_details", {"group_by": group, "months": 1}
        )
        assert result["report"]["categories"][0]["category"] == expected
        assert_redacted(result)
    assert (await call(server, "monarch_get_brief", {"month": "2026-02"}))["report"][
        "spent"
    ] == "310.00"


def test_price_change_uses_prior_median(analytics, monkeypatch):
    repo = analytics._repository
    snap = repo.load_snapshot(months=3)
    txs = tuple(
        replace(tx, amount=tx.amount * 2)
        if tx.is_recurring and tx.transaction_date.month == 3
        else tx
        for tx in snap.transactions
    )
    monkeypatch.setattr(repo, "load_snapshot", lambda **kwargs: replace(snap, transactions=txs))
    record = analytics.subscription_review().candidates[0].to_payload()
    assert record["price_changed"] and record["price_change"] == "10.00"
    assert record["last_charge"] == "20.00" and record["prior_median"] == "10.00"


def test_brief_pace_renewals_exclusions_and_gaps(local):
    config = template("brief_policy")
    config["emergency_fund"].update(account="Synthetic Cash", floor="2100", target="3000")
    config["renewals"][0].update(decision_date="2026-03-18")
    policy = BriefPolicy.model_validate_json(json.dumps(config))
    snap = local.source.load_snapshot(months=3)
    snap = replace(
        snap,
        range_end=date(2026, 3, 15),
        transactions=(
            _entry(1, "-600", merchant="Demo Properties", category="Demo Housing"),
            _entry(2, "50", merchant="Venmo", category="Demo Housing"),
            _entry(2, "-160"),
            _entry(3, "20"),
            _entry(4, "-5", category="Unmapped"),
            _entry(5, "-200", category="Demo Excluded"),
            _entry(6, "-200", is_pending=True),
            _entry(7, "-300", hide_from_reports=True),
            _entry(11, "500", "transfer", merchant="Zelle"),
        ),
    )
    page = build_page(snap, policy)
    assert page.reconciled()
    report = page.report()
    assert report["spent"] == "695.00" and report["core_spend"] == "690.00"
    assert report["remaining"] == report["safe_to_spend"] == "205.00"
    assert report["projected_total"] == "1436.33" and report["unallocated_spend"] == "5.00"
    assert set(report["alerts"]) == {
        "category_pace_home",
        "total_projected_overage",
        "rent_reimbursement_partial",
        "emergency_fund_below_floor",
    }
    assert report["rent_payment"]["status"] == "seen"
    assert report["rent_reimbursement"]["gap"] == "150.00"
    assert report["rent_reimbursement"]["gap_status"] == "not_seen_in_monarch"
    assert report["renewals"]["upcoming"][0]["next_date"] == "2026-03-18"
    config["excluded_accounts"] = ["synthetic cash"]
    missing = build_page(snap, BriefPolicy.model_validate_json(json.dumps(config))).report()
    assert missing["spent"] == "0.00"
    assert missing["rent_payment"]["status"] == "not_seen_in_monarch"
    assert {"rent_payment_missing", "rent_reimbursement_missing"} <= set(missing["alerts"])
    assert "unpaid" not in repr(missing)
    assert_redacted(report)


def test_goal_funding_currency_and_benefit_evidence(local):
    snap = replace(
        local.source.load_snapshot(months=3),
        transactions=(
            _entry(1, "-20", tags=("Project",)),
            _entry(2, "5", merchant="Demo Refund"),
            _entry(3, "-200", "transfer", tags=("Project",)),
            _entry(4, "300", "income", tags=("Project",)),
            _entry(5, "-60", is_pending=True, tags=("Project",)),
            _entry(6, "-90", account_id="loan-account"),
        ),
    )
    config = template("goals")
    goal = config["goals"][0]
    goal.update(
        account="Synthetic Cash",
        target_usd="2400",
        tags=["project"],
        merchants=["Market", "refund"],
        start_date="2026-03-01",
        due_date="2026-06-01",
    )
    config["goals"].extend(
        [
            {**goal, "account": "Synthetic Loan"},
            {"label": "Incomplete", "items": [{"label": "Demo", "currency": "USD"}]},
        ]
    )
    report = goals(snap, GoalsPolicy.model_validate_json(json.dumps(config)))
    funded, foreign, liability, missing = report["goals"]
    assert funded["paid_usd"] == "105.00" and funded["matched_transactions"] == 3
    assert funded["remaining_usd"] == "295.00" and funded["required_monthly_usd"] == "98.34"
    assert foreign["status"] == "partial" and foreign["paid_usd"] == "15.00"
    assert foreign["target_usd"] is None and foreign["required_monthly_usd"] is None
    assert liability["remaining_usd"] is None and missing["status"] == "unknown"
    config = template("card_benefits")
    rule = config["benefits"][0]
    rule.update(
        account="Synthetic Cash",
        credit_keywords=["refund"],
        charge_keywords=["market"],
        start_date="2026-03-01",
        end_date="2026-03-02",
    )
    config["benefits"].append({**rule, "account": "Absent"})
    cards = benefits(snap, CardBenefitsPolicy.model_validate_json(json.dumps(config)))
    observed, absent = cards["benefits"]
    assert observed["verified_from_transactions"]["credits"] == "5.00"
    assert observed["verified_from_transactions"]["charges"] == "20.00"
    assert absent["verified_from_transactions"]["count"] == 0 and absent["manual_attestation"]
    assert_redacted((report, cards))


@pytest.mark.parametrize("pretty", [True, False])
def test_page_cli_blocks_and_mismatch_exit(local, monkeypatch, pretty):
    monkeypatch.setattr(cli, "AppContext", lambda _: local)
    path = EXAMPLES / "brief_policy.example.json"
    args = ["brief-page-data", "--month", "2026-03", "--policy", str(path)]
    if pretty:
        args.append("--pretty")
    result = CliRunner().invoke(cli.app, args)
    assert result.exit_code == 0
    lines = result.stdout.splitlines()
    assert len(lines) == 4
    blocks = []
    for line, prefix in zip(
        lines,
        [
            "const CFO: Cfo = ",
            "const RENEWALS: Renewals = ",
            "const TXNS: Txns = ",
            "const BRIEF: Brief | null = ",
        ],
        strict=True,
    ):
        assert line.startswith(prefix) and line.endswith(";")
        blocks.append(json.loads(line[len(prefix) : -1]))
    cfo, renewals, txns, brief = blocks
    assert set(cfo) == set(
        "alerts budget_mapping categories core_spend created_at data_quality "
        "emergency_fund investment mode monthly_close policy_hash policy_id policy_version "
        "projected_total rent_payment rent_reimbursement report_date report_id safe_to_spend "
        "source_as_of spending_status stale status sync_status unallocated_spend".split()
    )
    assert set(renewals) == {"as_of", "through", "upcoming"}
    assert (
        cfo["categories"][1]["spent"]
        == txns["categories"][1]["total"]
        == brief["total"]
        == "410.00"
    )
    assert set(brief["categories"][1]["items"][0]) == {"d", "m", "a", "acct", "c"}
    assert_redacted(blocks)
    page = local.brief_page(None, path)
    monkeypatch.setattr(local, "brief_page", lambda *args: page)
    for data, key in ((page.txns, "total"), (page.cfo, "spent"), (page.brief, "spent")):
        row = data["categories"][0]
        old = row[key]
        row[key] = "999.00"
        assert CliRunner().invoke(cli.app, args).exit_code == 3
        row[key] = old


def test_goal_quote_totals_unknown_and_missing_coverage(local):
    snapshot = local.source.load_snapshot(months=3)
    config = {
        "version": 1,
        "goals": [
            {
                "label": "Complete",
                "items": [
                    {"label": "Part A", "currency": "USD", "quote": "100.25", "paid_usd": "30"},
                    {"label": "Part B", "currency": "USD", "quote": "9.75"},
                ],
            },
            {
                "label": "Incomplete",
                "items": [
                    {"label": "Part A", "currency": "USD", "quote": "100.25"},
                    {"label": "Pending", "currency": "USD"},
                ],
            },
            {
                "label": "Coverage",
                "target_usd": "200",
                "tags": ["demo"],
                "start_date": "2025-01-01",
            },
        ],
    }
    complete, partial, short = goals(snapshot, GoalsPolicy.model_validate_json(json.dumps(config)))[
        "goals"
    ]
    assert complete["target_usd"] == "110.00" and complete["remaining_usd"] == "80.00"
    assert partial["status"] == "partial" and partial["target_usd"] is None
    assert short["status"] == "partial" and short["coverage_complete"] is False


def test_reserve_liability_and_closed_rent_windows(local):
    snap = replace(local.source.load_snapshot(months=3), range_end=date(2026, 3, 3))
    config = template("brief_policy")
    config["emergency_fund"]["account"] = "Synthetic Loan"
    policy = BriefPolicy.model_validate_json(json.dumps(config))
    report = build_page(snap, policy).report()
    assert report["emergency_fund"]["status"] == "unknown"
    assert report["rent_payment"]["window_closed"] is False
    assert "rent_payment_missing" not in report["alerts"]
    assert "rent_reimbursement_missing" not in report["alerts"]
    with pytest.raises(ValueError):
        build_page(snap, policy, "2026-04")
