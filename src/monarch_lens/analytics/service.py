"""Deterministic baseline, spending, and subscription diagnostics."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable
from decimal import Decimal
from itertools import pairwise
from statistics import median
from typing import Literal

from monarch_lens.analytics.context import AnalysisContext, ClassifiedTransaction
from monarch_lens.analytics.contracts import (
    ACCOUNT_SCOPE_POLICY_VERSION,
    BASELINE_FORMULA_VERSION,
    MAX_SPENDING_CATEGORIES,
    MAX_SUBSCRIPTION_CANDIDATES,
)
from monarch_lens.analytics.evidence import anomalies, duplicate_groups
from monarch_lens.analytics.models import (
    BaselineReport,
    CategorySpend,
    MetricResult,
    SpendingReport,
    SubscriptionCandidate,
    SubscriptionReport,
)
from monarch_lens.analytics.policy import ScopePolicy
from monarch_lens.analytics.repository import (
    AnalyticsRepository,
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

    def context(self, months: int) -> AnalysisContext:
        return AnalysisContext.build(
            self._repository.load_snapshot(months=months), self._scope_policy
        )

    def baseline(self, *, months: int = 24) -> BaselineReport:
        context = self.context(months)
        snapshot, classified, warnings = context.snapshot, context.classified, context.warnings
        metrics = self._metrics(context)
        investment_transfers = context.investment_transfers()
        return BaselineReport(
            as_of=snapshot.sync_status.finished_at or snapshot.sync_status.snapshot_at,
            range_start=snapshot.range_start,
            range_end=snapshot.range_end,
            formula_version=BASELINE_FORMULA_VERSION,
            account_scope_policy_version=ACCOUNT_SCOPE_POLICY_VERSION,
            scope_review_required=True,
            scope_overrides_active=self._scope_policy.has_overrides,
            account_scope=context.scope.account_items,
            metrics=metrics,
            monthly_cash_flow=context.monthly,
            data_quality=warnings,
            recurring_candidate_count=len(self._subscription_candidates(classified)),
            possible_duplicate_group_count=len(duplicate_groups(classified)),
            possible_anomaly_count=len(anomalies(classified)),
            potential_investment_contribution_count=investment_transfers.count,
            potential_investment_contribution_amount=investment_transfers.amount,
        )

    def spending_details(
        self,
        *,
        months: int = 12,
        limit: int = 15,
        group: Callable[[ClassifiedTransaction, str], str | None] | None = None,
    ) -> SpendingReport:
        if (
            isinstance(limit, bool)
            or not isinstance(limit, int)
            or not 1 <= limit <= MAX_SPENDING_CATEGORIES
        ):
            raise ValueError(f"limit must be an integer from 1 through {MAX_SPENDING_CATEGORIES}.")
        context = self.context(months)
        snapshot, classified, warnings = context.snapshot, context.classified, context.warnings
        categories: dict[tuple[str, str | None], tuple[Decimal, int]] = {}
        labels = {a.account_id: a.label for a in snapshot.accounts}
        for item in classified:
            key = item.expense_key
            if group and key is not None:
                name = group(item, labels.get(item.source.account_id, ""))
                key = (name, None) if name else None
            if key is None:
                continue
            amount, count = categories.get(key, (Decimal("0"), 0))
            categories[key] = (amount + item.consumption, count + 1)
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
        incomplete = any(item.flow in {"unclassified", "direction_mismatch"} for item in classified)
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
        context = self.context(months)
        snapshot, classified, warnings = context.snapshot, context.classified, context.warnings
        candidates = self._subscription_candidates(classified)[:limit]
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

        context = self.context(months)
        snapshot = context.snapshot
        selected = next((item for item in self._metrics(context) if item.name == metric), None)
        if selected is None:
            raise ValueError(
                "metric must be cash_flow_savings_rate, wealth_building_rate, or net_worth."
            )
        return {
            "as_of": (
                snapshot.sync_status.finished_at or snapshot.sync_status.snapshot_at
            ).isoformat(),
            "period": {
                "start_date": snapshot.range_start.isoformat(),
                "end_date": snapshot.range_end.isoformat(),
            },
            "formula_version": BASELINE_FORMULA_VERSION,
            "account_scope_policy_version": ACCOUNT_SCOPE_POLICY_VERSION,
            "scope_review_required": True,
            "scope_overrides_active": context.policy.has_overrides,
            "metric": selected.to_payload(),
            "data_quality": [item.to_payload() for item in context.warnings],
        }

    @staticmethod
    def _metrics(context: AnalysisContext) -> tuple[MetricResult, ...]:
        scope = context.scope
        cash_flow = context.totals.savings_rate()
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
                    (account.balance or Decimal("0"))
                    for account in scope.net_worth_accounts
                    if account.is_asset
                ),
                Decimal("0"),
            )
            liability_total = sum(
                (
                    (account.balance or Decimal("0"))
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
        classified: tuple[ClassifiedTransaction, ...],
    ) -> tuple[SubscriptionCandidate, ...]:
        grouped: dict[tuple[str, str | None], list[ClassifiedTransaction]] = defaultdict(list)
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
                (abs(item.source.amount) for item in ordered),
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
                    last_charge=-ordered[-1].source.amount,
                    prior_median=median([-i.source.amount for i in ordered[:-1]]),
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
