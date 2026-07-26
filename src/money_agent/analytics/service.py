"""Deterministic Phase 3 baseline, spending, and subscription diagnostics."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from itertools import pairwise
from statistics import median
from typing import Literal

from money_agent.analytics.contracts import (
    ACCOUNT_SCOPE_POLICY_VERSION,
    BASELINE_FORMULA_VERSION,
    EXPECTED_EXPENSE_SIGN,
    EXPECTED_INCOME_SIGN,
    INVESTMENT_ACCOUNT_TYPES,
    MAX_SPENDING_CATEGORIES,
    MAX_SUBSCRIPTION_CANDIDATES,
    MAX_UNRESOLVED_FLOW_SHARE,
    classify_group_type,
)
from money_agent.analytics.models import (
    BaselineReport,
    CategorySpend,
    DataQualityWarning,
    MetricResult,
    MonthlyCashFlow,
    ScopeAccount,
    SpendingReport,
    SubscriptionCandidate,
    SubscriptionReport,
)
from money_agent.analytics.policy import ScopePolicy
from money_agent.analytics.repository import (
    AccountInput,
    AnalyticsRepository,
    AnalyticsSnapshot,
    TransactionInput,
)

Flow = Literal[
    "income",
    "expense",
    "transfer",
    "pending",
    "hidden",
    "scope_excluded",
    "unclassified",
    "direction_mismatch",
    "direction_unknown",
    "zero",
]


@dataclass(frozen=True, slots=True)
class _Scope:
    cash_flow_account_ids: frozenset[str]
    net_worth_account_ids: frozenset[str]
    account_items: tuple[ScopeAccount, ...]
    net_worth_accounts: tuple[AccountInput, ...]


@dataclass(frozen=True, slots=True)
class _Direction:
    income_sign: int | None
    expense_sign: int | None

    @property
    def cash_flow_supported(self) -> bool:
        return (
            self.income_sign is not None
            and self.expense_sign is not None
            and self.income_sign != self.expense_sign
        )


@dataclass(frozen=True, slots=True)
class _ClassifiedTransaction:
    source: TransactionInput
    flow: Flow


@dataclass(slots=True)
class _MonthlyTotals:
    income: Decimal = Decimal("0")
    consumption: Decimal = Decimal("0")
    transfers: Decimal = Decimal("0")
    pending: Decimal = Decimal("0")
    unclassified: Decimal = Decimal("0")


@dataclass(frozen=True, slots=True)
class _InvestmentTransferCandidates:
    count: int
    amount: Decimal


def _sign(value: Decimal) -> int:
    if value > 0:
        return 1
    if value < 0:
        return -1
    return 0


def _magnitude(value: Decimal) -> Decimal:
    return abs(value)


def _month_key(value: date) -> str:
    return value.replace(day=1).isoformat()


def _is_investment_account(account_type: str | None) -> bool:
    if not isinstance(account_type, str):
        return False
    return account_type.strip().casefold() in INVESTMENT_ACCOUNT_TYPES


def _severity_rank(value: str) -> int:
    return {"info": 0, "warning": 1, "error": 2}[value]


def _merge_warnings(
    snapshot: AnalyticsSnapshot,
    generated: dict[str, tuple[str, int]],
) -> tuple[DataQualityWarning, ...]:
    merged: dict[str, tuple[str, int]] = {}
    for issue in snapshot.issues:
        merged[issue.code] = (issue.severity, issue.count)
    for code, (severity, count) in generated.items():
        previous = merged.get(code)
        if previous is None:
            merged[code] = (severity, count)
        else:
            merged[code] = (
                severity
                if _severity_rank(severity) >= _severity_rank(previous[0])
                else previous[0],
                previous[1] + count,
            )
    return tuple(
        DataQualityWarning(code=code, severity=severity, count=count)  # type: ignore[arg-type]
        for code, (severity, count) in sorted(merged.items())
    )


class AnalyticsService:
    """Build reproducible reports from encrypted normalized source data only."""

    def __init__(
        self,
        repository: AnalyticsRepository,
        *,
        scope_policy: ScopePolicy | None = None,
    ) -> None:
        self._repository = repository
        self._scope_policy = scope_policy or ScopePolicy()

    def baseline(self, *, months: int = 24) -> BaselineReport:
        snapshot = self._repository.load_snapshot(months=months)
        scope = self._scope(snapshot, self._scope_policy)
        direction = self._direction(snapshot, scope)
        classified = self._classify(snapshot, scope, direction)
        warnings = self._warnings(snapshot, scope, direction, classified)
        monthly = self._monthly(snapshot, classified, direction)
        metrics = self._metrics(snapshot, scope, direction, classified)
        investment_transfers = self._investment_transfer_candidates(snapshot, self._scope_policy)
        return BaselineReport(
            as_of=snapshot.sync_status.finished_at or snapshot.sync_status.snapshot_at,
            range_start=snapshot.range_start,
            range_end=snapshot.range_end,
            formula_version=BASELINE_FORMULA_VERSION,
            account_scope_policy_version=ACCOUNT_SCOPE_POLICY_VERSION,
            scope_review_required=True,
            scope_overrides_active=self._scope_policy.has_overrides,
            account_scope=scope.account_items,
            metrics=metrics,
            monthly_cash_flow=monthly,
            data_quality=warnings,
            recurring_candidate_count=len(self._subscription_candidates(classified, direction)),
            possible_duplicate_group_count=self._duplicate_group_count(classified),
            possible_anomaly_count=self._anomaly_count(classified),
            potential_investment_contribution_count=investment_transfers.count,
            potential_investment_contribution_amount=investment_transfers.amount,
        )

    def spending_details(self, *, months: int = 12, limit: int = 15) -> SpendingReport:
        if (
            isinstance(limit, bool)
            or not isinstance(limit, int)
            or not 1 <= limit <= MAX_SPENDING_CATEGORIES
        ):
            raise ValueError(f"limit must be an integer from 1 through {MAX_SPENDING_CATEGORIES}.")
        snapshot = self._repository.load_snapshot(months=months)
        scope = self._scope(snapshot, self._scope_policy)
        direction = self._direction(snapshot, scope)
        classified = self._classify(snapshot, scope, direction)
        warnings = self._warnings(snapshot, scope, direction, classified)
        if direction.expense_sign is None:
            return SpendingReport(
                as_of=snapshot.sync_status.finished_at or snapshot.sync_status.snapshot_at,
                range_start=snapshot.range_start,
                range_end=snapshot.range_end,
                formula_version=BASELINE_FORMULA_VERSION,
                status="unknown",
                reason_code="expense_direction_ambiguous",
                categories=(),
                data_quality=warnings,
            )

        categories: dict[tuple[str, str | None], tuple[Decimal, int]] = {}
        for item in classified:
            if item.flow != "expense":
                continue
            category = item.source.category or "Uncategorized expense"
            key = (category, item.source.category_group)
            amount, count = categories.get(key, (Decimal("0"), 0))
            categories[key] = (amount + _magnitude(item.source.amount), count + 1)
        result = tuple(
            CategorySpend(
                category=category,
                category_group=group,
                amount=amount,
                transaction_count=count,
            )
            for (category, group), (amount, count) in sorted(
                categories.items(),
                key=lambda item: (-item[1][0], item[0][0].casefold(), item[0][1] or ""),
            )[:limit]
        )
        incomplete = any(
            item.flow in {"unclassified", "direction_mismatch", "direction_unknown"}
            for item in classified
        )
        return SpendingReport(
            as_of=snapshot.sync_status.finished_at or snapshot.sync_status.snapshot_at,
            range_start=snapshot.range_start,
            range_end=snapshot.range_end,
            formula_version=BASELINE_FORMULA_VERSION,
            status="provisional",
            reason_code=(
                "incomplete_flow_classification" if incomplete else "account_scope_review_required"
            ),
            categories=result,
            data_quality=warnings,
        )

    def subscription_review(self, *, months: int = 24, limit: int = 25) -> SubscriptionReport:
        if (
            isinstance(limit, bool)
            or not isinstance(limit, int)
            or not 1 <= limit <= MAX_SUBSCRIPTION_CANDIDATES
        ):
            raise ValueError(
                f"limit must be an integer from 1 through {MAX_SUBSCRIPTION_CANDIDATES}."
            )
        snapshot = self._repository.load_snapshot(months=months)
        scope = self._scope(snapshot, self._scope_policy)
        direction = self._direction(snapshot, scope)
        classified = self._classify(snapshot, scope, direction)
        warnings = self._warnings(snapshot, scope, direction, classified)
        if direction.expense_sign is None:
            return SubscriptionReport(
                as_of=snapshot.sync_status.finished_at or snapshot.sync_status.snapshot_at,
                range_start=snapshot.range_start,
                range_end=snapshot.range_end,
                formula_version=BASELINE_FORMULA_VERSION,
                status="unknown",
                reason_code="expense_direction_ambiguous",
                candidates=(),
                data_quality=warnings,
            )
        candidates = self._subscription_candidates(classified, direction)[:limit]
        return SubscriptionReport(
            as_of=snapshot.sync_status.finished_at or snapshot.sync_status.snapshot_at,
            range_start=snapshot.range_start,
            range_end=snapshot.range_end,
            formula_version=BASELINE_FORMULA_VERSION,
            status="provisional",
            reason_code="account_scope_review_required",
            candidates=candidates,
            data_quality=warnings,
        )

    def metric_details(self, *, metric: str, months: int = 24) -> dict[str, object]:
        """Return one versioned metric plus the baseline evidence header."""

        report = self.baseline(months=months)
        selected = next((item for item in report.metrics if item.name == metric), None)
        if selected is None:
            raise ValueError(
                "metric must be cash_flow_savings_rate, wealth_building_rate, or net_worth."
            )
        return {
            "as_of": report.as_of.isoformat(),
            "period": {
                "start_date": report.range_start.isoformat(),
                "end_date": report.range_end.isoformat(),
            },
            "formula_version": report.formula_version,
            "account_scope_policy_version": report.account_scope_policy_version,
            "scope_review_required": report.scope_review_required,
            "scope_overrides_active": report.scope_overrides_active,
            "metric": selected.to_payload(),
            "data_quality": [item.to_payload() for item in report.data_quality],
        }

    @staticmethod
    def _scope(snapshot: AnalyticsSnapshot, policy: ScopePolicy | None = None) -> _Scope:
        scope_policy = policy or ScopePolicy()
        cash_flow_ids: set[str] = set()
        net_worth_ids: set[str] = set()
        net_worth_accounts: list[AccountInput] = []
        items: list[ScopeAccount] = []
        for account in snapshot.accounts:
            locally_excluded = scope_policy.excludes(account.label)
            investment_account = _is_investment_account(account.account_type)
            cash_flow_included = (
                account.is_active
                and not account.hide_transactions_from_reports
                and not investment_account
                and not locally_excluded
            )
            net_worth_included = (
                not locally_excluded
                and account.is_active
                and (account.include_in_net_worth or account.include_balance_in_net_worth)
            )
            if cash_flow_included:
                cash_flow_ids.add(account.account_id)
            if net_worth_included:
                net_worth_ids.add(account.account_id)
                net_worth_accounts.append(account)
            if not account.is_active:
                reason = "inactive_account"
            elif account.hide_transactions_from_reports:
                reason = "excluded_by_monarch_report_visibility"
            elif locally_excluded:
                reason = "excluded_by_local_scope_policy"
            elif investment_account:
                reason = "investment_account_excluded_from_cash_flow_review_required"
            elif not net_worth_included:
                reason = "excluded_by_monarch_net_worth_setting"
            elif account.is_hidden:
                reason = "included_despite_hidden_status_review_required"
            else:
                reason = "included_by_monarch_settings_review_required"
            items.append(
                ScopeAccount(
                    label=account.label,
                    account_type=account.account_type,
                    is_asset=account.is_asset,
                    included_for_cash_flow=cash_flow_included,
                    included_for_net_worth=net_worth_included,
                    reason=reason,
                )
            )
        return _Scope(
            cash_flow_account_ids=frozenset(cash_flow_ids),
            net_worth_account_ids=frozenset(net_worth_ids),
            account_items=tuple(items),
            net_worth_accounts=tuple(net_worth_accounts),
        )

    @staticmethod
    def _direction(snapshot: AnalyticsSnapshot, scope: _Scope) -> _Direction:
        del snapshot, scope
        return _Direction(
            income_sign=EXPECTED_INCOME_SIGN,
            expense_sign=EXPECTED_EXPENSE_SIGN,
        )

    @staticmethod
    def _classify(
        snapshot: AnalyticsSnapshot,
        scope: _Scope,
        direction: _Direction,
    ) -> tuple[_ClassifiedTransaction, ...]:
        results: list[_ClassifiedTransaction] = []
        for transaction in snapshot.transactions:
            if transaction.account_id not in scope.cash_flow_account_ids:
                flow: Flow = "scope_excluded"
            elif transaction.is_pending:
                flow = "pending"
            elif transaction.hide_from_reports:
                flow = "hidden"
            else:
                classified = classify_group_type(transaction.category_group_type)
                if classified is None:
                    flow = "unclassified"
                elif transaction.amount == 0:
                    flow = "zero"
                elif classified == "transfer":
                    flow = "transfer"
                else:
                    expected_sign = (
                        direction.income_sign if classified == "income" else direction.expense_sign
                    )
                    if expected_sign is None:
                        flow = "direction_unknown"
                    elif _sign(transaction.amount) != expected_sign:
                        flow = "direction_mismatch"
                    else:
                        flow = "income" if classified == "income" else "expense"
            results.append(_ClassifiedTransaction(source=transaction, flow=flow))
        return tuple(results)

    @staticmethod
    def _warnings(
        snapshot: AnalyticsSnapshot,
        scope: _Scope,
        direction: _Direction,
        classified: tuple[_ClassifiedTransaction, ...],
    ) -> tuple[DataQualityWarning, ...]:
        del scope
        generated: dict[str, tuple[str, int]] = {
            "account_scope_review_required": ("warning", 1),
            "currency_code_unavailable": ("info", 1),
            "wealth_building_classification_unsupported": ("warning", 1),
        }
        counts: dict[Flow, int] = defaultdict(int)
        for item in classified:
            counts[item.flow] += 1
        warning_mappings: tuple[tuple[Flow, str, str], ...] = (
            ("unclassified", "transactions_unclassified", "warning"),
            ("direction_mismatch", "transactions_with_unexpected_flow_direction", "warning"),
            ("pending", "pending_transactions_excluded", "info"),
            ("hidden", "transactions_hidden_from_reports_excluded", "info"),
            ("scope_excluded", "transactions_outside_proposed_scope", "info"),
        )
        for flow, code, severity in warning_mappings:
            if counts[flow]:
                generated[code] = (severity, counts[flow])
        return _merge_warnings(snapshot, generated)

    @staticmethod
    def _monthly(
        snapshot: AnalyticsSnapshot,
        classified: tuple[_ClassifiedTransaction, ...],
        direction: _Direction,
    ) -> tuple[MonthlyCashFlow, ...]:
        totals: dict[str, _MonthlyTotals] = {}
        current = snapshot.range_start.replace(day=1)
        while current <= snapshot.range_end:
            totals[_month_key(current)] = _MonthlyTotals()
            if current.month == 12:
                current = date(current.year + 1, 1, 1)
            else:
                current = date(current.year, current.month + 1, 1)
        for item in classified:
            month = totals[_month_key(item.source.transaction_date)]
            amount = _magnitude(item.source.amount)
            if item.flow == "income":
                month.income += amount
            elif item.flow == "expense":
                month.consumption += amount
            elif item.flow == "transfer":
                month.transfers += amount
            elif item.flow == "pending":
                month.pending += amount
            elif item.flow in {"unclassified", "direction_mismatch", "direction_unknown"}:
                month.unclassified += amount
        complete_direction = direction.cash_flow_supported
        return tuple(
            MonthlyCashFlow(
                month=month,
                income=totals[month].income if complete_direction else None,
                consumption=totals[month].consumption if complete_direction else None,
                savings_residual=(
                    totals[month].income - totals[month].consumption if complete_direction else None
                ),
                transfers_excluded=totals[month].transfers,
                pending_excluded=totals[month].pending,
                unclassified_excluded=totals[month].unclassified,
            )
            for month in sorted(totals)
        )

    @staticmethod
    def _metrics(
        snapshot: AnalyticsSnapshot,
        scope: _Scope,
        direction: _Direction,
        classified: tuple[_ClassifiedTransaction, ...],
    ) -> tuple[MetricResult, ...]:
        income = Decimal("0")
        consumption = Decimal("0")
        unclassified_amount = Decimal("0")
        unexpected_direction_amount = Decimal("0")
        for item in classified:
            amount = _magnitude(item.source.amount)
            if item.flow == "income":
                income += amount
            elif item.flow == "expense":
                consumption += amount
            elif item.flow in {"unclassified", "direction_unknown"}:
                unclassified_amount += amount
            elif item.flow == "direction_mismatch":
                unexpected_direction_amount += amount
        components = (
            ("recognized_income", income),
            ("recognized_consumption", consumption),
            ("unclassified_amount", unclassified_amount),
            ("unexpected_direction_amount", unexpected_direction_amount),
        )
        unresolved_amount = unclassified_amount + unexpected_direction_amount
        recognized_flow = income + consumption
        if income <= 0:
            cash_flow = MetricResult(
                name="cash_flow_savings_rate",
                status="unknown",
                unit="ratio",
                value=None,
                reason_code="recognized_income_not_positive",
                components=components,
            )
        elif (
            recognized_flow <= 0 or unresolved_amount / recognized_flow > MAX_UNRESOLVED_FLOW_SHARE
        ):
            cash_flow = MetricResult(
                name="cash_flow_savings_rate",
                status="unknown",
                unit="ratio",
                value=None,
                reason_code="material_flow_classification_incomplete",
                components=components,
            )
        else:
            cash_flow = MetricResult(
                name="cash_flow_savings_rate",
                status="provisional",
                unit="ratio",
                value=(income - consumption) / income,
                reason_code="account_scope_review_required",
                components=components,
            )

        missing_balance_count = sum(account.balance is None for account in scope.net_worth_accounts)
        if not scope.net_worth_accounts:
            net_worth = MetricResult(
                name="net_worth",
                status="unknown",
                unit="currency",
                value=None,
                reason_code="no_accounts_in_proposed_net_worth_scope",
            )
        elif missing_balance_count:
            net_worth = MetricResult(
                name="net_worth",
                status="unknown",
                unit="currency",
                value=None,
                reason_code="net_worth_balance_missing",
                components=(("accounts_missing_balance", Decimal(missing_balance_count)),),
            )
        else:
            asset_total = sum(
                (
                    _magnitude(account.balance or Decimal("0"))
                    for account in scope.net_worth_accounts
                    if account.is_asset
                ),
                Decimal("0"),
            )
            liability_total = sum(
                (
                    _magnitude(account.balance or Decimal("0"))
                    for account in scope.net_worth_accounts
                    if not account.is_asset
                ),
                Decimal("0"),
            )
            net_worth = MetricResult(
                name="net_worth",
                status="provisional",
                unit="currency",
                value=asset_total - liability_total,
                reason_code="account_scope_and_balance_sign_review_required",
                components=(("assets", asset_total), ("liabilities", liability_total)),
            )
        wealth_building = MetricResult(
            name="wealth_building_rate",
            status="unknown",
            unit="ratio",
            value=None,
            reason_code="investment_contributions_and_debt_principal_not_classified",
        )
        return (cash_flow, wealth_building, net_worth)

    @staticmethod
    def _subscription_candidates(
        classified: tuple[_ClassifiedTransaction, ...],
        direction: _Direction,
    ) -> tuple[SubscriptionCandidate, ...]:
        if direction.expense_sign is None:
            return ()
        grouped: dict[tuple[str, str | None], list[_ClassifiedTransaction]] = defaultdict(list)
        for item in classified:
            if (
                item.flow != "expense"
                or not item.source.is_recurring
                or item.source.merchant is None
            ):
                continue
            grouped[(item.source.merchant, item.source.category)].append(item)
        result: list[SubscriptionCandidate] = []
        for (merchant, category), items in grouped.items():
            ordered = sorted(
                items, key=lambda item: (item.source.transaction_date, item.source.transaction_id)
            )
            if len(ordered) < 2:
                continue
            intervals = [
                (later.source.transaction_date - earlier.source.transaction_date).days
                for earlier, later in pairwise(ordered)
            ]
            cadence, multiplier = AnalyticsService._cadence(intervals)
            average_amount = sum(
                (_magnitude(item.source.amount) for item in ordered),
                Decimal("0"),
            ) / Decimal(len(ordered))
            confidence: Literal["high", "medium", "low"]
            if cadence != "irregular" and len(ordered) >= 3:
                confidence = "high"
            elif cadence != "irregular":
                confidence = "medium"
            else:
                confidence = "low"
            result.append(
                SubscriptionCandidate(
                    merchant=merchant,
                    category=category,
                    cadence=cadence,
                    confidence=confidence,
                    occurrence_count=len(ordered),
                    average_amount=average_amount,
                    annualized_amount=(
                        average_amount * Decimal(multiplier) if multiplier else None
                    ),
                    first_seen=ordered[0].source.transaction_date,
                    last_seen=ordered[-1].source.transaction_date,
                )
            )
        return tuple(
            sorted(
                result,
                key=lambda item: (
                    -(item.annualized_amount or item.average_amount),
                    item.merchant.casefold(),
                    item.category or "",
                ),
            )
        )

    @staticmethod
    def _cadence(intervals: list[int]) -> tuple[str, int | None]:
        if not intervals:
            return "irregular", None
        days = float(median(intervals))
        if 6 <= days <= 8:
            return "weekly", 52
        if 25 <= days <= 35:
            return "monthly", 12
        if 80 <= days <= 100:
            return "quarterly", 4
        if 340 <= days <= 390:
            return "annual", 1
        return "irregular", None

    @staticmethod
    def _duplicate_group_count(classified: tuple[_ClassifiedTransaction, ...]) -> int:
        groups: dict[tuple[str, date, Decimal, str], int] = defaultdict(int)
        for item in classified:
            source = item.source
            if (
                item.flow in {"pending", "hidden", "scope_excluded"}
                or source.is_split
                or source.merchant is None
                or source.amount == 0
            ):
                continue
            key = (
                source.account_id,
                source.transaction_date,
                _magnitude(source.amount),
                source.merchant.casefold(),
            )
            groups[key] += 1
        return sum(count > 1 for count in groups.values())

    @staticmethod
    def _anomaly_count(classified: tuple[_ClassifiedTransaction, ...]) -> int:
        amounts: dict[str, list[Decimal]] = defaultdict(list)
        for item in classified:
            if item.flow != "expense" or item.source.merchant is None:
                continue
            amounts[item.source.merchant.casefold()].append(_magnitude(item.source.amount))
        count = 0
        for values in amounts.values():
            if len(values) < 5:
                continue
            midpoint = Decimal(str(median(values)))
            if midpoint <= 0:
                continue
            count += sum(value > midpoint * Decimal("3") for value in values)
        return count

    @staticmethod
    def _investment_transfer_candidates(
        snapshot: AnalyticsSnapshot,
        policy: ScopePolicy | None = None,
    ) -> _InvestmentTransferCandidates:
        scope_policy = policy or ScopePolicy()
        investment_account_ids = {
            account.account_id
            for account in snapshot.accounts
            if account.is_active and _is_investment_account(account.account_type)
        }
        candidates = []
        for transaction in snapshot.transactions:
            if (
                transaction.is_pending
                or transaction.hide_from_reports
                or classify_group_type(transaction.category_group_type) != "transfer"
            ):
                continue
            if transaction.account_id in investment_account_ids and transaction.amount > 0:
                candidates.append(transaction)
                continue
            merchant = (transaction.merchant or "").casefold()
            if (
                transaction.amount < 0
                and merchant
                and any(hint in merchant for hint in scope_policy.investment_merchant_hints)
            ):
                candidates.append(transaction)
        return _InvestmentTransferCandidates(
            count=len(candidates),
            amount=sum((_magnitude(item.amount) for item in candidates), Decimal("0")),
        )
