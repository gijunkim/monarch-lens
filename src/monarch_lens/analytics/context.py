"""Immutable, request-scoped classification and cash-flow calculations."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Literal

from monarch_lens.analytics.contracts import (
    MAX_UNRESOLVED_FLOW_SHARE,
    classify_group_type,
)
from monarch_lens.analytics.models import (
    DataQualityWarning,
    MetricResult,
    MonthlyCashFlow,
    ScopeAccount,
    Severity,
)
from monarch_lens.analytics.policy import ScopePolicy
from monarch_lens.analytics.repository import (
    AccountInput,
    AnalyticsSnapshot,
    TransactionInput,
)
from monarch_lens.monarch.normalize import is_investment_account

Flow = Literal[
    "income",
    "expense",
    "expense_offset",
    "transfer",
    "pending",
    "hidden",
    "scope_excluded",
    "unclassified",
    "direction_mismatch",
    "zero",
]


@dataclass(frozen=True, slots=True)
class Scope:
    cash_flow_account_ids: frozenset[str]
    net_worth_account_ids: frozenset[str]
    account_items: tuple[ScopeAccount, ...]
    net_worth_accounts: tuple[AccountInput, ...]


@dataclass(frozen=True, slots=True)
class ClassifiedTransaction:
    source: TransactionInput
    flow: Flow

    @property
    def expense_key(self) -> tuple[str, str | None] | None:
        if self.flow not in {"expense", "expense_offset"}:
            return None
        return self.source.category or "Uncategorized expense", self.source.category_group

    @property
    def consumption(self) -> Decimal:
        """Expenses are negative at source. Credits retain their opposite sign."""
        return -self.source.amount if self.flow in {"expense", "expense_offset"} else Decimal(0)


@dataclass(frozen=True, slots=True)
class InvestmentTransferCandidates:
    count: int
    amount: Decimal


def _severity_rank(value: str) -> int:
    return {"info": 0, "warning": 1, "error": 2}[value]


def _merge_warnings(
    snapshot: AnalyticsSnapshot,
    generated: dict[str, tuple[Severity, int]],
) -> tuple[DataQualityWarning, ...]:
    merged: dict[str, tuple[Severity, int]] = {}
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
        DataQualityWarning(code=code, severity=severity, count=count)
        for code, (severity, count) in sorted(merged.items())
    )


def build_scope(snapshot: AnalyticsSnapshot, policy: ScopePolicy | None = None) -> Scope:
    scope_policy = policy or ScopePolicy()
    cash_flow_ids: set[str] = set()
    net_worth_ids: set[str] = set()
    net_worth_accounts: list[AccountInput] = []
    items: list[ScopeAccount] = []
    for account in snapshot.accounts:
        locally_excluded = scope_policy.excludes(account.label)
        investment_account = is_investment_account(account.account_type)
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
    return Scope(
        cash_flow_account_ids=frozenset(cash_flow_ids),
        net_worth_account_ids=frozenset(net_worth_ids),
        account_items=tuple(items),
        net_worth_accounts=tuple(net_worth_accounts),
    )


def _classify(
    snapshot: AnalyticsSnapshot,
    scope: Scope,
) -> tuple[ClassifiedTransaction, ...]:
    results: list[ClassifiedTransaction] = []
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
            elif classified == "expense":
                flow = "expense" if transaction.amount < 0 else "expense_offset"
            else:
                flow = "income" if transaction.amount > 0 else "direction_mismatch"
        results.append(ClassifiedTransaction(source=transaction, flow=flow))
    return tuple(results)


def _warnings(
    snapshot: AnalyticsSnapshot,
    classified: tuple[ClassifiedTransaction, ...],
) -> tuple[DataQualityWarning, ...]:
    generated: dict[str, tuple[Severity, int]] = {
        "account_scope_review_required": ("warning", 1),
        "currency_code_unavailable": ("info", 1),
        "wealth_building_classification_unsupported": ("warning", 1),
    }
    counts: dict[Flow, int] = defaultdict(int)
    for item in classified:
        counts[item.flow] += 1
    warning_mappings: tuple[tuple[Flow, str, Severity], ...] = (
        ("expense_offset", "expense_offsets_netted", "info"),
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


@dataclass(frozen=True, slots=True)
class CashFlow:
    income: Decimal
    gross_expenses: Decimal
    expense_offsets: Decimal
    unclassified: Decimal
    unexpected: Decimal
    transfers: Decimal
    pending: Decimal

    @property
    def consumption(self) -> Decimal:
        return self.gross_expenses - self.expense_offsets

    @classmethod
    def summarize(cls, items: Iterable[ClassifiedTransaction]) -> CashFlow:
        totals: dict[Flow, Decimal] = defaultdict(Decimal)
        for item in items:
            totals[item.flow] += abs(item.source.amount)
        return cls(
            totals["income"],
            totals["expense"],
            totals["expense_offset"],
            totals["unclassified"],
            totals["direction_mismatch"],
            totals["transfer"],
            totals["pending"],
        )

    def savings_rate(self, *, covered: bool = True) -> MetricResult:
        if not covered:
            return MetricResult(
                "cash_flow_savings_rate", "unknown", "ratio", None, "period_not_covered"
            )
        components = (
            ("recognized_income", self.income),
            ("gross_expenses", self.gross_expenses),
            ("expense_offsets", self.expense_offsets),
            ("net_consumption", self.consumption),
            ("recognized_consumption", self.consumption),
            ("unclassified_amount", self.unclassified),
            ("unexpected_direction_amount", self.unexpected),
        )
        # Net credits can exceed purchases. Use nonnegative recognized volume
        # for the materiality test, even during a refund-heavy month.
        recognized = self.income + max(self.consumption, Decimal(0))
        if self.income <= 0:
            reason = "recognized_income_not_positive"
        elif self.unclassified + self.unexpected > recognized * MAX_UNRESOLVED_FLOW_SHARE:
            reason = "material_flow_classification_incomplete"
        else:
            return MetricResult(
                "cash_flow_savings_rate",
                "provisional",
                "ratio",
                (self.income - self.consumption) / self.income,
                "account_scope_review_required",
                components,
            )
        return MetricResult("cash_flow_savings_rate", "unknown", "ratio", None, reason, components)


def next_month(value: date) -> date:
    if value.month == 12:
        return date(value.year + 1, 1, 1)
    return date(value.year, value.month + 1, 1)


def month_key(day: date) -> str:
    return day.replace(day=1).isoformat()


def _monthly(
    snapshot: AnalyticsSnapshot, items: tuple[ClassifiedTransaction, ...]
) -> tuple[MonthlyCashFlow, ...]:
    groups: dict[str, list[ClassifiedTransaction]] = defaultdict(list)
    for item in items:
        groups[month_key(item.source.transaction_date)].append(item)
    current = snapshot.range_start.replace(day=1)
    result = []
    while current <= snapshot.range_end:
        key = month_key(current)
        flow = CashFlow.summarize(groups[key])
        result.append(
            MonthlyCashFlow(
                month=key,
                income=flow.income,
                consumption=flow.consumption,
                savings_residual=flow.income - flow.consumption,
                transfers_excluded=flow.transfers,
                pending_excluded=flow.pending,
                unclassified_excluded=flow.unclassified + flow.unexpected,
            )
        )
        current = next_month(current)
    return tuple(result)


@dataclass(frozen=True, slots=True)
class AnalysisContext:
    snapshot: AnalyticsSnapshot
    policy: ScopePolicy
    scope: Scope
    classified: tuple[ClassifiedTransaction, ...]
    warnings: tuple[DataQualityWarning, ...]
    totals: CashFlow
    monthly: tuple[MonthlyCashFlow, ...]

    @classmethod
    def build(cls, snapshot: AnalyticsSnapshot, policy: ScopePolicy) -> AnalysisContext:
        scope = build_scope(snapshot, policy)
        classified = _classify(snapshot, scope)
        return cls(
            snapshot,
            policy,
            scope,
            classified,
            _warnings(snapshot, classified),
            CashFlow.summarize(classified),
            _monthly(snapshot, classified),
        )

    def period(self, start: date, end: date) -> CashFlow:
        return CashFlow.summarize(
            item for item in self.classified if start <= item.source.transaction_date <= end
        )

    def investment_transfers(self) -> InvestmentTransferCandidates:
        investments = {
            account.account_id
            for account in self.snapshot.accounts
            if account.is_active
            and not self.policy.excludes(account.label)
            and is_investment_account(account.account_type)
        }
        credits: dict[Decimal, list[date]] = defaultdict(list)
        debits: dict[Decimal, list[date]] = defaultdict(list)
        for item in self.classified:
            tx = item.source
            if (
                tx.is_pending
                or tx.hide_from_reports
                or classify_group_type(tx.category_group_type) != "transfer"
            ):
                continue
            if tx.account_id in investments and tx.amount > 0:
                credits[tx.amount].append(tx.transaction_date)
            elif (
                item.flow == "transfer"
                and tx.amount < 0
                and any(
                    hint in (tx.merchant or "").casefold()
                    for hint in self.policy.investment_merchant_hints
                )
            ):
                debits[-tx.amount].append(tx.transaction_date)

        # Match the earliest compatible legs one-to-one. This preserves repeated
        # transfers of equal amounts and avoids consuming one credit twice.
        count = 0
        amount = Decimal(0)
        for value in sorted(credits.keys() | debits.keys()):
            incoming = sorted(credits[value])
            outgoing = sorted(debits[value])
            i = j = pairs = 0
            while i < len(incoming) and j < len(outgoing):
                gap = (incoming[i] - outgoing[j]).days
                if gap < -1:
                    i += 1
                elif gap > 1:
                    j += 1
                else:
                    pairs += 1
                    i += 1
                    j += 1
            candidates = len(incoming) + len(outgoing) - pairs
            count += candidates
            amount += value * candidates
        return InvestmentTransferCandidates(count, amount)
