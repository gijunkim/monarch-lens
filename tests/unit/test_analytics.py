from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

from monarch_lens.analytics import AnalyticsRepository, AnalyticsService
from monarch_lens.analytics.context import build_scope
from monarch_lens.analytics.policy import ScopePolicy, load_scope_policy
from monarch_lens.analytics.repository import AccountInput, AnalyticsSnapshot, TransactionInput
from monarch_lens.budgeting import BudgetService
from monarch_lens.monarch.sync_adapter import (
    SyncAccountRecord,
    SyncCategoryRecord,
    SyncTransactionRecord,
)
from monarch_lens.proposals import ProposalRepository
from monarch_lens.reports import ReviewService
from monarch_lens.storage import EncryptedDatabase, StorageRepository, SyncEntityCounts


class _SyntheticKeyStore:
    def __init__(self) -> None:
        self._key = b"\x9d" * 32

    def load_existing_key(self) -> bytes:
        return self._key

    def get_or_create_key(self) -> bytes:
        return self._key


def _account(*, identifier: str, is_asset: bool, balance: str) -> SyncAccountRecord:
    return SyncAccountRecord(
        id=identifier,
        name="Synthetic Cash" if is_asset else "Synthetic Loan",
        type_name="depository" if is_asset else "loan",
        type_display="Depository" if is_asset else "Loan",
        subtype_name="checking" if is_asset else "personal loan",
        subtype_display="Checking" if is_asset else "Personal loan",
        institution_name="Synthetic Institution",
        current_balance=balance,
        display_balance=balance,
        is_asset=is_asset,
        is_hidden=False,
        hide_from_list=False,
        hide_transactions_from_reports=False,
        include_in_net_worth=True,
        include_balance_in_net_worth=True,
        is_manual=False,
        is_active=True,
        deactivated_at=None,
        created_at="2025-01-01T00:00:00Z",
        updated_at="2026-03-31T00:00:00Z",
        display_last_updated_at="2026-03-31T12:00:00Z",
    )


def _category(
    *,
    identifier: str,
    name: str,
    group_identifier: str,
    group_name: str,
    group_type: str,
) -> SyncCategoryRecord:
    return SyncCategoryRecord(
        id=identifier,
        name=name,
        order=1,
        system_category=None,
        is_system_category=False,
        is_disabled=False,
        group_id=group_identifier,
        group_name=group_name,
        group_type=group_type,
        created_at="2025-01-01T00:00:00Z",
        updated_at="2026-03-31T00:00:00Z",
    )


def _transaction(
    *,
    identifier: str,
    day: str,
    amount: str,
    category_id: str,
    category_name: str,
    merchant: str,
    recurring: bool = False,
    pending: bool = False,
) -> SyncTransactionRecord:
    return SyncTransactionRecord(
        id=identifier,
        date=day,
        amount=amount,
        account_id="cash-account",
        account_name="Synthetic Cash",
        merchant_id=f"merchant-{identifier}",
        merchant_name=merchant,
        statement_name=merchant.upper(),
        category_id=category_id,
        category_name=category_name,
        is_pending=pending,
        is_recurring=recurring,
        is_split_transaction=False,
        hide_from_reports=False,
        needs_review=False,
        review_status=None,
        created_at=f"{day}T12:00:00Z",
        updated_at=f"{day}T12:00:00Z",
        tags=(),
    )


def _counts(*, accounts: int, categories: int, transactions: int) -> tuple[SyncEntityCounts, ...]:
    return (
        SyncEntityCounts(
            entity_kind="account",
            reported_count=accounts,
            fetched_count=accounts,
            unique_count=accounts,
            page_count=1,
            reconciled=True,
        ),
        SyncEntityCounts(
            entity_kind="category",
            reported_count=categories,
            fetched_count=categories,
            unique_count=categories,
            page_count=1,
            reconciled=True,
        ),
        SyncEntityCounts(
            entity_kind="holding",
            reported_count=0,
            fetched_count=0,
            unique_count=0,
            reconciled=True,
        ),
        SyncEntityCounts(
            entity_kind="transaction",
            reported_count=transactions,
            fetched_count=transactions,
            unique_count=transactions,
            page_count=1,
            reconciled=True,
        ),
    )


@pytest.fixture
def analytics(tmp_path: Path) -> AnalyticsService:
    database = EncryptedDatabase(
        tmp_path / "private" / "money.db",
        key_store=_SyntheticKeyStore(),
    )
    database.initialize()
    store = StorageRepository(database)
    run = store.begin_run(
        kind="full",
        range_start=date(2026, 1, 1),
        range_end=date(2026, 3, 31),
        snapshot_at=datetime(2026, 3, 31, 12, tzinfo=UTC),
    )
    categories = (
        _category(
            identifier="income-category",
            name="Salary",
            group_identifier="income-group",
            group_name="Income",
            group_type="income",
        ),
        _category(
            identifier="expense-category",
            name="Dining",
            group_identifier="expense-group",
            group_name="Living",
            group_type="expense",
        ),
        _category(
            identifier="transfer-category",
            name="Transfer",
            group_identifier="transfer-group",
            group_name="Transfers",
            group_type="transfer",
        ),
    )
    transactions = (
        _transaction(
            identifier="income-jan",
            day="2026-01-01",
            amount="1000.00",
            category_id="income-category",
            category_name="Salary",
            merchant="Synthetic Employer",
        ),
        _transaction(
            identifier="income-feb",
            day="2026-02-01",
            amount="1000.00",
            category_id="income-category",
            category_name="Salary",
            merchant="Synthetic Employer",
        ),
        _transaction(
            identifier="income-mar",
            day="2026-03-01",
            amount="1000.00",
            category_id="income-category",
            category_name="Salary",
            merchant="Synthetic Employer",
        ),
        _transaction(
            identifier="expense-jan",
            day="2026-01-02",
            amount="-200.00",
            category_id="expense-category",
            category_name="Dining",
            merchant="Synthetic Restaurant",
        ),
        _transaction(
            identifier="expense-feb",
            day="2026-02-02",
            amount="-300.00",
            category_id="expense-category",
            category_name="Dining",
            merchant="Synthetic Restaurant",
        ),
        _transaction(
            identifier="expense-mar",
            day="2026-03-02",
            amount="-400.00",
            category_id="expense-category",
            category_name="Dining",
            merchant="Synthetic Restaurant",
        ),
        _transaction(
            identifier="subscription-jan",
            day="2026-01-15",
            amount="-10.00",
            category_id="expense-category",
            category_name="Dining",
            merchant="Synthetic Stream",
            recurring=True,
        ),
        _transaction(
            identifier="subscription-feb",
            day="2026-02-15",
            amount="-10.00",
            category_id="expense-category",
            category_name="Dining",
            merchant="Synthetic Stream",
            recurring=True,
        ),
        _transaction(
            identifier="subscription-mar",
            day="2026-03-15",
            amount="-10.00",
            category_id="expense-category",
            category_name="Dining",
            merchant="Synthetic Stream",
            recurring=True,
        ),
        _transaction(
            identifier="transfer-jan",
            day="2026-01-20",
            amount="-150.00",
            category_id="transfer-category",
            category_name="Transfer",
            merchant="Synthetic Transfer",
        ),
        _transaction(
            identifier="pending-mar",
            day="2026-03-30",
            amount="-25.00",
            category_id="expense-category",
            category_name="Dining",
            merchant="Synthetic Pending",
            pending=True,
        ),
    )
    store.publish(
        run.run_id,
        accounts=(
            _account(identifier="cash-account", is_asset=True, balance="2000.00"),
            _account(identifier="loan-account", is_asset=False, balance="500.00"),
        ),
        categories=categories,
        transactions=transactions,
        reconciliation=_counts(accounts=2, categories=3, transactions=len(transactions)),
    )
    return AnalyticsService(AnalyticsRepository(database))


def test_baseline_uses_deterministic_flow_classification_and_safe_scope(
    analytics: AnalyticsService,
) -> None:
    report = analytics.baseline(months=3)
    metrics = {metric.name: metric for metric in report.metrics}

    assert report.range_start == date(2026, 1, 1)
    assert report.range_end == date(2026, 3, 31)
    assert report.scope_review_required is True
    assert metrics["cash_flow_savings_rate"].status == "provisional"
    assert metrics["cash_flow_savings_rate"].value == Decimal("0.69")
    assert metrics["wealth_building_rate"].status == "unknown"
    assert metrics["net_worth"].value == Decimal("1500.00")
    assert metrics["net_worth"].status == "provisional"
    assert [month.month for month in report.monthly_cash_flow] == [
        "2026-01-01",
        "2026-02-01",
        "2026-03-01",
    ]
    assert report.monthly_cash_flow[0].transfers_excluded == Decimal("150.00")
    assert report.monthly_cash_flow[-1].pending_excluded == Decimal("25.00")
    payload = report.to_payload()
    assert "cash-account" not in repr(payload)
    assert "income-jan" not in repr(payload)
    assert any(item["code"] == "account_scope_review_required" for item in payload["data_quality"])


def test_spending_and_subscription_reports_are_bounded_and_deterministic(
    analytics: AnalyticsService,
) -> None:
    spending = analytics.spending_details(months=3, limit=1)
    subscriptions = analytics.subscription_review(months=3, limit=1)

    assert spending.status == "provisional"
    assert len(spending.categories) == 1
    assert spending.categories[0].category == "Dining"
    assert spending.categories[0].amount == Decimal("930.00")
    assert subscriptions.status == "provisional"
    assert len(subscriptions.candidates) == 1
    candidate = subscriptions.candidates[0]
    assert candidate.merchant == "Synthetic Stream"
    assert candidate.cadence == "monthly"
    assert candidate.confidence == "high"
    assert candidate.annualized_amount == Decimal("120.00")
    assert "subscription-jan" not in repr(subscriptions.to_payload())


def test_metric_details_withholds_unsupported_wealth_building_rate(
    analytics: AnalyticsService,
) -> None:
    details = analytics.metric_details(metric="wealth_building_rate", months=3)

    assert details["metric"] == {
        "name": "wealth_building_rate",
        "status": "unknown",
        "unit": "ratio",
        "value": None,
        "reason_code": "investment_contributions_and_debt_principal_not_classified",
        "components": {},
    }


@pytest.mark.parametrize("amount", ["10.00", "1000.00"])
def test_expense_offsets_are_netted_even_when_larger_than_purchases(
    analytics: AnalyticsService, monkeypatch: pytest.MonkeyPatch, amount: str
) -> None:
    repository = analytics._repository
    snapshot = repository.load_snapshot(months=3)
    opposite_sign_expense = _transaction(
        identifier="expense-opposite-sign",
        day="2026-03-20",
        amount=amount,
        category_id="expense-category",
        category_name="Dining",
        merchant="Synthetic Refund Candidate",
    )
    snapshot = replace(
        snapshot,
        transactions=(
            *snapshot.transactions,
            TransactionInput(
                transaction_id=opposite_sign_expense.id,
                account_id=opposite_sign_expense.account_id,
                transaction_date=date.fromisoformat(opposite_sign_expense.date),
                amount=Decimal(opposite_sign_expense.amount),
                merchant=opposite_sign_expense.merchant_name,
                category=opposite_sign_expense.category_name,
                category_group="Living",
                category_group_type="expense",
                is_pending=False,
                is_recurring=False,
                is_split=False,
                hide_from_reports=False,
            ),
        ),
    )
    monkeypatch.setattr(repository, "load_snapshot", lambda *, months: snapshot)

    metric = next(
        value
        for value in analytics.baseline(months=3).metrics
        if value.name == "cash_flow_savings_rate"
    )

    assert metric.status == "provisional"
    components = dict(metric.components)
    assert components["unexpected_direction_amount"] == 0
    assert components["gross_expenses"] == 930
    assert components["expense_offsets"] == Decimal(amount)
    assert components["net_consumption"] == 930 - Decimal(amount)
    assert metric.value == (2070 + Decimal(amount)) / 3000
    spending = analytics.spending_details(months=3)
    assert spending.categories[0].amount == 930 - Decimal(amount)
    assert any(
        w.code == "expense_offsets_netted" and w.severity == "info" for w in spending.data_quality
    )
    assert analytics.baseline(months=3).monthly_cash_flow[-1].consumption == 410 - Decimal(amount)


def test_investment_accounts_stay_in_net_worth_but_not_default_cash_flow() -> None:
    investment_account = AccountInput(
        account_id="investment-account",
        label="Synthetic Brokerage",
        account_type="Investments",
        is_asset=True,
        is_active=True,
        is_hidden=False,
        hide_transactions_from_reports=False,
        include_in_net_worth=True,
        include_balance_in_net_worth=True,
        balance=Decimal("1000.00"),
    )
    snapshot = cast(AnalyticsSnapshot, SimpleNamespace(accounts=(investment_account,)))

    scope = build_scope(snapshot)

    assert scope.cash_flow_account_ids == frozenset()
    assert scope.net_worth_account_ids == frozenset({"investment-account"})
    assert (
        scope.account_items[0].reason
        == "investment_account_excluded_from_cash_flow_review_required"
    )


def test_local_scope_policy_excludes_named_account_from_both_metrics(tmp_path: Path) -> None:
    policy_path = tmp_path / "scope_policy.json"
    policy_path.write_text(
        '{"version": 1, "exclude_account_labels": ["Synthetic HYSA"]}',
        encoding="utf-8",
    )

    policy = load_scope_policy(policy_path)
    account = AccountInput(
        account_id="hysa-account",
        label="Synthetic HYSA",
        account_type="Cash",
        is_asset=True,
        is_active=True,
        is_hidden=False,
        hide_transactions_from_reports=False,
        include_in_net_worth=True,
        include_balance_in_net_worth=True,
        balance=Decimal("1000.00"),
    )
    snapshot = cast(AnalyticsSnapshot, SimpleNamespace(accounts=(account,)))

    scope = build_scope(snapshot, policy)

    assert policy == ScopePolicy(excluded_account_labels=frozenset({"synthetic hysa"}))
    assert scope.cash_flow_account_ids == frozenset()
    assert scope.net_worth_account_ids == frozenset()
    assert scope.account_items[0].reason == "excluded_by_local_scope_policy"


def test_baseline_surfaces_potential_investment_transfer(
    analytics: AnalyticsService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = analytics._repository
    snapshot = repository.load_snapshot(months=3)
    investment_account = AccountInput(
        account_id="brokerage-account",
        label="Synthetic Fidelity Brokerage",
        account_type="Investments",
        is_asset=True,
        is_active=True,
        is_hidden=False,
        hide_transactions_from_reports=False,
        include_in_net_worth=True,
        include_balance_in_net_worth=True,
        balance=Decimal("5000.00"),
    )
    transfer = TransactionInput(
        transaction_id="brokerage-transfer",
        account_id="brokerage-account",
        transaction_date=date(2026, 3, 25),
        amount=Decimal("500.00"),
        merchant="Synthetic Fidelity Brokerage",
        category="Transfer",
        category_group="Transfers",
        category_group_type="transfer",
        is_pending=False,
        is_recurring=True,
        is_split=False,
        hide_from_reports=False,
    )
    snapshot = replace(
        snapshot,
        accounts=(*snapshot.accounts, investment_account),
        transactions=(*snapshot.transactions, transfer),
    )
    monkeypatch.setattr(repository, "load_snapshot", lambda *, months: snapshot)

    report = analytics.baseline(months=3)

    assert report.potential_investment_contribution_count == 1
    assert report.potential_investment_contribution_amount == Decimal("500.00")


def test_cash_side_brokerage_hint_is_only_a_potential_candidate(
    analytics: AnalyticsService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = analytics._repository
    snapshot = repository.load_snapshot(months=3)
    transfer = TransactionInput(
        transaction_id="cash-side-brokerage-transfer",
        account_id="cash-account",
        transaction_date=date(2026, 3, 26),
        amount=Decimal("-500.00"),
        merchant="Synthetic Fidelity Auto Transfer",
        category="Transfer",
        category_group="Transfers",
        category_group_type="transfer",
        is_pending=False,
        is_recurring=True,
        is_split=False,
        hide_from_reports=False,
    )
    snapshot = replace(snapshot, transactions=(*snapshot.transactions, transfer))
    monkeypatch.setattr(repository, "load_snapshot", lambda *, months: snapshot)
    analytics._scope_policy = ScopePolicy(investment_merchant_hints=frozenset({"fidelity"}))

    report = analytics.baseline(months=3)

    assert report.potential_investment_contribution_count == 1
    assert report.potential_investment_contribution_amount == Decimal("500.00")
    assert (
        next(metric for metric in report.metrics if metric.name == "wealth_building_rate").status
        == "unknown"
    )


def test_budget_proposal_is_bounded_and_stateful(analytics: AnalyticsService) -> None:
    proposal_repository = ProposalRepository(analytics._repository._database)
    budget = BudgetService(analytics._repository, proposal_repository)

    report = budget.build(months=3)
    prepared, record = budget.prepare(months=3)

    assert report.status == "provisional"
    assert report.target_period_start == date(2026, 4, 1)
    assert report.target_period_end == date(2026, 6, 30)
    assert report.lines
    assert all(line.proposed_monthly_amount >= 0 for line in report.lines)
    assert prepared.proposal_id == record.proposal_id
    assert prepared.proposal_state == "draft"
    assert proposal_repository.get(record.proposal_id) == record

    presented = proposal_repository.transition(
        record.proposal_id,
        to_state="presented",
        actor="test",
        details={"reason": "synthetic_review"},
    )
    approved = proposal_repository.transition(
        record.proposal_id,
        to_state="approved",
        actor="test",
        details={"reason": "synthetic_approval"},
    )
    assert presented.state == "presented"
    assert approved.state == "approved"


def test_weekly_and_monthly_reviews_are_bounded_and_deterministic(
    analytics: AnalyticsService,
) -> None:
    proposal_repository = ProposalRepository(analytics._repository._database)
    service = ReviewService(analytics._repository, proposal_repository)

    weekly = service.weekly()
    monthly = service.monthly_close()

    assert weekly.review_type == "weekly"
    assert weekly.range_start == date(2026, 3, 25)
    assert weekly.range_end == date(2026, 3, 31)
    assert monthly.review_type == "monthly_close"
    assert monthly.range_start == date(2026, 2, 1)
    assert monthly.range_end == date(2026, 2, 28)
    assert len(weekly.actions) <= 3
    assert len(monthly.actions) <= 3
    assert weekly.to_payload()["review_type"] == "weekly"


def _replace_transactions(
    analytics: AnalyticsService,
    monkeypatch: pytest.MonkeyPatch,
    *transactions: TransactionInput,
    **changes: object,
) -> None:
    repo = analytics._repository
    snapshot = replace(repo.load_snapshot(months=3), transactions=transactions, **changes)
    monkeypatch.setattr(repo, "load_snapshot", lambda *, months: snapshot)


def _entry(day: int, amount: str, kind: str = "expense", **overrides: object) -> TransactionInput:
    tx = TransactionInput(
        transaction_id=f"synthetic-{day}-{amount}",
        account_id="cash-account",
        transaction_date=date(2026, 3, day),
        amount=Decimal(amount),
        merchant="Synthetic Market",
        category="Dining",
        category_group="Living",
        category_group_type=kind,
        is_pending=False,
        is_recurring=False,
        is_split=False,
        hide_from_reports=False,
    )
    return replace(tx, **overrides)


def test_reviews_use_one_read_and_exact_inclusive_dates(
    analytics: AnalyticsService, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository = analytics._repository
    snapshot = repository.load_snapshot(months=3)
    # Deliberately distinct from the trailing savings rate.
    snapshot = replace(
        snapshot,
        transactions=(
            replace(_entry(1, "1000", "income"), transaction_date=date(2026, 2, 1)),
            replace(_entry(1, "-180"), transaction_date=date(2026, 2, 28)),
            _entry(1, "-320"),
            _entry(24, "-500"),
            _entry(25, "200", "income"),
            _entry(26, "-100"),
            _entry(31, "30"),
            _entry(31, "80", is_pending=True),
        ),
    )
    reads = []

    def load(*, months: int) -> AnalyticsSnapshot:
        reads.append(months)
        return snapshot

    monkeypatch.setattr(repository, "load_snapshot", load)
    reviews = ReviewService(repository, ProposalRepository(repository._database))
    for review, expected in [(reviews.weekly, "0.6500"), (reviews.monthly_close, "0.8200")]:
        reads.clear()
        report = review()
        rate = next(item for item in report.observations if item.code == "cash_flow_savings_rate")
        assert rate.value == expected
        assert report.status == rate.status == "provisional"
        assert len(reads) == 1


@pytest.mark.parametrize(
    ("method", "start"), [("monthly_close", date(2026, 2, 2)), ("weekly", date(2026, 3, 26))]
)
def test_partial_period_withholds_rate_and_period_totals(
    analytics: AnalyticsService, monkeypatch: pytest.MonkeyPatch, method: str, start: date
) -> None:
    _replace_transactions(analytics, monkeypatch, _entry(27, "400", "income"), range_start=start)
    service = ReviewService(
        analytics._repository, ProposalRepository(analytics._repository._database)
    )
    result = getattr(service, method)()
    assert result.status == "unknown"
    assert result.reason_code == "period_not_covered"
    assert all(
        obs.value is None and obs.status == "unknown"
        for obs in result.observations
        if obs.code != "budget_target"
    )


@pytest.mark.parametrize(("liability", "net"), [("80", "-105"), ("-80", "55")])
def test_overdraft_and_signed_debt(
    analytics: AnalyticsService, monkeypatch: pytest.MonkeyPatch, liability: str, net: str
) -> None:
    snapshot = analytics._repository.load_snapshot(months=3)
    accounts = tuple(
        replace(a, balance=Decimal("-25" if a.is_asset else liability)) for a in snapshot.accounts
    )
    _replace_transactions(analytics, monkeypatch, accounts=accounts)
    result = next(x for x in analytics.baseline().metrics if x.name == "net_worth")
    assert result.value == Decimal(net)
    assert dict(result.components) == {"assets": Decimal("-25"), "liabilities": Decimal(liability)}


@pytest.mark.parametrize(("second", "duplicates"), [("40", 0), ("-40", 1)])
def test_duplicate_detection_is_signed(
    analytics: AnalyticsService, monkeypatch: pytest.MonkeyPatch, second: str, duplicates: int
) -> None:
    _replace_transactions(
        analytics, monkeypatch, _entry(4, "-40"), _entry(4, second, transaction_id="second")
    )
    assert analytics.baseline().possible_duplicate_group_count == duplicates


@pytest.mark.parametrize(("day", "expected"), [(1, 2), (2, 2), (3, 2), (4, 3)])
def test_investment_legs_pair_once_per_amount_and_adjacent_day(
    analytics: AnalyticsService, monkeypatch: pytest.MonkeyPatch, day: int, expected: int
) -> None:
    from monarch_lens.investments import InvestmentService

    snapshot = analytics._repository.load_snapshot(months=3)
    investment = replace(snapshot.accounts[0], account_id="broker", account_type="Brokerage")
    _replace_transactions(
        analytics,
        monkeypatch,
        _entry(2, "100", "transfer", account_id="broker"),
        _entry(day, "-100", "transfer"),
        _entry(day, "-100", "transfer", transaction_id="another"),
        accounts=(*snapshot.accounts, investment),
    )
    policy = ScopePolicy(investment_merchant_hints=frozenset({"synthetic market"}))
    report = AnalyticsService(analytics._repository, scope_policy=policy).baseline()
    holdings = InvestmentService(analytics._repository, scope_policy=policy).snapshot()
    assert (
        report.potential_investment_contribution_count
        == holdings.potential_contribution_count
        == expected
    )
    assert (
        report.potential_investment_contribution_amount
        == holdings.potential_contribution_amount
        == 100 * expected
    )


def test_budget_rounding_uses_multiples() -> None:
    from decimal import ROUND_CEILING, ROUND_DOWN

    from monarch_lens.budgeting.service import _round_to_step

    value = Decimal("127.80")
    assert _round_to_step(value, Decimal(10), ROUND_CEILING) == 130
    assert _round_to_step(value, Decimal(10), ROUND_DOWN) == 120
    assert _round_to_step(value, Decimal(50), ROUND_DOWN) == 100
    assert _round_to_step(Decimal(150), Decimal(50), ROUND_DOWN) == 150


def test_budget_rolls_up_all_categories_after_individual_rounding(
    analytics: AnalyticsService, monkeypatch: pytest.MonkeyPatch
) -> None:
    from monarch_lens.budgeting.service import MAX_BUDGET_LINES

    count = MAX_BUDGET_LINES + 3
    _replace_transactions(
        analytics,
        monkeypatch,
        _entry(1, "10000", "income"),
        *(
            _entry(2, "-127.80", category=f"Group {i}", transaction_id=f"tx-{i}")
            for i in range(count)
        ),
        range_start=date(2026, 3, 1),
    )
    result = BudgetService(
        analytics._repository, ProposalRepository(analytics._repository._database)
    ).build()
    assert len(result.lines) == MAX_BUDGET_LINES
    assert result.lines[-1].category == "Other categories"
    assert result.lines[-1].proposed_monthly_amount == 480
    assert sum(line.proposed_monthly_amount for line in result.lines) == 120 * count
    assert result.proposed_monthly_expense_budget == 120 * count
    assert result.projected_monthly_savings_improvement == Decimal("7.80") * count


@pytest.mark.parametrize(("unknown", "status"), [("55", "provisional"), ("55.01", "unknown")])
def test_budget_and_savings_share_quality_gate_on_net_consumption(
    analytics: AnalyticsService, monkeypatch: pytest.MonkeyPatch, unknown: str, status: str
) -> None:
    _replace_transactions(
        analytics,
        monkeypatch,
        _entry(1, "1000", "income"),
        _entry(2, "-125"),
        _entry(3, "25"),
        _entry(4, unknown, "unrecognized"),
        range_start=date(2026, 3, 1),
    )
    metric = next(m for m in analytics.baseline().metrics if m.name == "cash_flow_savings_rate")
    budget = BudgetService(
        analytics._repository, ProposalRepository(analytics._repository._database)
    ).build()
    assert dict(metric.components)["unclassified_amount"] == Decimal(unknown)
    assert budget.status == metric.status == status
    assert budget.reason_code == metric.reason_code
    if status == "unknown":
        assert budget.proposed_monthly_expense_budget is None
        assert budget.ninety_day_savings_target is None
        assert not budget.lines
    else:
        assert budget.observed_monthly_consumption == budget.proposed_monthly_expense_budget == 100
        assert metric.value == Decimal("0.90")


@pytest.mark.asyncio
async def test_synthetic_ledger_through_lazy_mcp_context(analytics: AnalyticsService) -> None:
    from monarch_lens.app_context import AppContext
    from monarch_lens.mcp.server import create_server
    from tests.unit.test_mcp_facade import call

    database = analytics._repository._database
    context = AppContext(database.path)
    server = create_server(context=context)
    await server.list_tools()
    assert "database" not in vars(context)
    context.database = database
    for tool in (
        "get_sync_status",
        "get_baseline",
        "get_metric_details",
        "get_spending_details",
        "get_subscription_review",
        "get_investment_snapshot",
        "get_weekly_review",
        "get_monthly_close",
    ):
        result = await call(server, f"monarch_{tool}", {})
        assert result["ok"] is True
        assert "cash-account" not in repr(result)
    draft = await call(server, "monarch_prepare_budget_proposal", {})
    assert draft["ok"] is True
    proposal = draft["proposal"]
    assert proposal["proposal_state"] == "draft"
    listed = await call(server, "monarch_list_proposals", {})
    assert len(listed["proposals"]) == 1
    fetched = await call(server, "monarch_get_proposal", {"proposal_id": proposal["proposal_id"]})
    assert fetched["proposal"] == listed["proposals"][0]
