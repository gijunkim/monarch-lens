"""Deterministic, read-only investment account monitoring."""

from __future__ import annotations

from decimal import Decimal
from typing import Literal

from money_agent.analytics.contracts import ACCOUNT_SCOPE_POLICY_VERSION, BASELINE_FORMULA_VERSION
from money_agent.analytics.policy import ScopePolicy
from money_agent.analytics.repository import AnalyticsRepository
from money_agent.analytics.service import AnalyticsService, _is_investment_account
from money_agent.investments.models import InvestmentAccount, InvestmentSnapshotReport


class InvestmentService:
    """Report account balances and contribution candidates without estimating returns."""

    def __init__(
        self,
        repository: AnalyticsRepository,
        *,
        scope_policy: ScopePolicy | None = None,
    ) -> None:
        self._repository = repository
        self._scope_policy = scope_policy or ScopePolicy()

    def snapshot(self, *, months: int = 24) -> InvestmentSnapshotReport:
        snapshot = self._repository.load_snapshot(months=months)
        analytics = AnalyticsService(self._repository, scope_policy=self._scope_policy)
        scope = analytics._scope(snapshot, self._scope_policy)
        direction = analytics._direction(snapshot, scope)
        classified = analytics._classify(snapshot, scope, direction)
        warnings = analytics._warnings(snapshot, scope, direction, classified)
        accounts = tuple(
            InvestmentAccount(
                label=account.label,
                account_type=account.account_type,
                balance=account.balance,
                included_for_net_worth=account.account_id in scope.net_worth_account_ids,
            )
            for account in snapshot.accounts
            if account.is_active and _is_investment_account(account.account_type)
        )
        included = tuple(account for account in accounts if account.included_for_net_worth)
        total = (
            sum((abs(account.balance or Decimal("0")) for account in included), Decimal("0"))
            if included and all(account.balance is not None for account in included)
            else None
        )
        candidates = analytics._investment_transfer_candidates(snapshot, self._scope_policy)
        status: Literal["provisional", "unknown"] = "provisional" if accounts else "unknown"
        reason = "holdings_and_allocation_not_synced" if accounts else "no_investment_accounts"
        return InvestmentSnapshotReport(
            as_of=snapshot.sync_status.finished_at or snapshot.sync_status.snapshot_at,
            range_start=snapshot.range_start,
            range_end=snapshot.range_end,
            formula_version=BASELINE_FORMULA_VERSION,
            account_scope_policy_version=ACCOUNT_SCOPE_POLICY_VERSION,
            scope_review_required=True,
            scope_overrides_active=self._scope_policy.has_overrides,
            status=status,
            reason_code=reason,
            account_scope=scope.account_items,
            accounts=accounts,
            total_investment_balance=total,
            potential_contribution_count=candidates.count,
            potential_contribution_amount=candidates.amount,
            holdings_available=False,
            allocation_analysis="unknown",
            tax_lot_analysis="unknown",
            data_quality=warnings,
        )
