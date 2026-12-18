"""Deterministic, read-only investment account and holdings monitoring."""

from __future__ import annotations

from collections import defaultdict
from decimal import Decimal
from typing import Literal

from monarch_lens.analytics.context import AnalysisContext
from monarch_lens.analytics.contracts import ACCOUNT_SCOPE_POLICY_VERSION
from monarch_lens.analytics.models import DataQualityWarning
from monarch_lens.analytics.policy import ScopePolicy
from monarch_lens.analytics.repository import AnalyticsRepository, HoldingInput
from monarch_lens.investments.models import (
    InvestmentAccount,
    InvestmentHolding,
    InvestmentSnapshotReport,
)
from monarch_lens.monarch.normalize import is_investment_account

INVESTMENT_FORMULA_VERSION = "2026-12-18.1"
MAX_HOLDINGS_IN_REPORT = 200


class InvestmentService:
    """Report bounded investment balances and normalized holdings without trading."""

    def __init__(
        self,
        repository: AnalyticsRepository,
        *,
        scope_policy: ScopePolicy | None = None,
    ) -> None:
        self._repository = repository
        self._scope_policy = scope_policy or ScopePolicy()

    @staticmethod
    def _holding_sort_key(holding: InvestmentHolding) -> tuple[Decimal, str, str]:
        return (
            -(holding.market_value or Decimal("0")),
            holding.account_label.casefold(),
            (holding.ticker or holding.name).casefold(),
        )

    @staticmethod
    def _holding_name(holding: HoldingInput) -> str:
        return holding.name or holding.ticker or "Unnamed holding"

    @staticmethod
    def _one_day_value_change(holding: HoldingInput) -> Decimal | None:
        if holding.total_value is None:
            return None
        if holding.one_day_change_percent is not None:
            denominator = Decimal("100") + holding.one_day_change_percent
            if denominator > 0:
                return holding.total_value * holding.one_day_change_percent / denominator
        if holding.one_day_change_dollars is not None and holding.quantity is not None:
            return holding.one_day_change_dollars * holding.quantity
        return None

    @classmethod
    def _aggregate_one_day(
        cls,
        holdings: tuple[HoldingInput, ...],
    ) -> tuple[Decimal | None, Decimal | None]:
        if not holdings:
            return None, None
        changes = tuple(cls._one_day_value_change(holding) for holding in holdings)
        if any(change is None for change in changes) or any(
            holding.total_value is None for holding in holdings
        ):
            return None, None
        total_value = sum(
            (holding.total_value or Decimal("0") for holding in holdings),
            Decimal("0"),
        )
        total_change = sum(
            (change or Decimal("0") for change in changes),
            Decimal("0"),
        )
        previous_value = total_value - total_change
        if previous_value <= 0:
            return total_change, None
        return total_change, total_change / previous_value * Decimal("100")

    def snapshot(self, *, months: int = 24) -> InvestmentSnapshotReport:
        snapshot = self._repository.load_snapshot(months=months)
        context = AnalysisContext.build(snapshot, self._scope_policy)
        scope = context.scope
        warnings = list(context.warnings)

        investment_accounts = tuple(
            account
            for account in snapshot.accounts
            if account.is_active and is_investment_account(account.account_type)
        )
        holdings_by_account: dict[str, list[HoldingInput]] = defaultdict(list)
        for holding in snapshot.holdings:
            holdings_by_account[holding.account_id].append(holding)

        accounts: list[InvestmentAccount] = []
        balance_difference_count = 0
        for account in investment_accounts:
            account_holdings = tuple(holdings_by_account.get(account.account_id, ()))
            holdings_value = None
            balance_not_in_holdings = None
            one_day_value_change = None
            one_day_change_percent = None
            if snapshot.holdings_available and all(
                holding.total_value is not None for holding in account_holdings
            ):
                holdings_value = sum(
                    (holding.total_value or Decimal("0") for holding in account_holdings),
                    Decimal("0"),
                )
                if account.balance is not None:
                    balance_not_in_holdings = account.balance - holdings_value
                    material_threshold = max(
                        Decimal("1.00"),
                        abs(account.balance) * Decimal("0.01"),
                    )
                    if abs(balance_not_in_holdings) > material_threshold:
                        balance_difference_count += 1
                one_day_value_change, one_day_change_percent = self._aggregate_one_day(
                    account_holdings
                )
            accounts.append(
                InvestmentAccount(
                    label=account.label,
                    account_type=account.account_type,
                    balance=account.balance,
                    included_for_net_worth=account.account_id in scope.net_worth_account_ids,
                    holding_count=len(account_holdings),
                    holdings_value=holdings_value,
                    balance_not_in_holdings=balance_not_in_holdings,
                    one_day_value_change=one_day_value_change,
                    one_day_change_percent=one_day_change_percent,
                )
            )

        included_accounts = tuple(account for account in accounts if account.included_for_net_worth)
        total_investment_balance = (
            sum(
                ((account.balance or Decimal("0")) for account in included_accounts),
                Decimal("0"),
            )
            if included_accounts
            and all(account.balance is not None for account in included_accounts)
            else None
        )

        included_holding_inputs = tuple(
            holding
            for holding in snapshot.holdings
            if holding.account_id in scope.net_worth_account_ids
        )
        holding_values_complete = snapshot.holdings_available and all(
            holding.total_value is not None for holding in included_holding_inputs
        )
        total_holdings_value = (
            sum(
                (holding.total_value or Decimal("0") for holding in included_holding_inputs),
                Decimal("0"),
            )
            if holding_values_complete
            else None
        )
        total_one_day_value_change, total_one_day_change_percent = (
            self._aggregate_one_day(included_holding_inputs)
            if snapshot.holdings_available
            else (None, None)
        )

        holdings: list[InvestmentHolding] = []
        for holding in snapshot.holdings:
            included = holding.account_id in scope.net_worth_account_ids
            allocation_percent = None
            if (
                included
                and total_holdings_value is not None
                and total_holdings_value > 0
                and holding.total_value is not None
            ):
                allocation_percent = holding.total_value / total_holdings_value * Decimal("100")
            unrealized_gain = (
                holding.total_value - holding.basis
                if holding.total_value is not None and holding.basis is not None
                else None
            )
            one_day_value_change = self._one_day_value_change(holding)
            holdings.append(
                InvestmentHolding(
                    account_label=holding.account_label,
                    name=self._holding_name(holding),
                    ticker=holding.ticker,
                    security_type=holding.security_type_display or holding.security_type,
                    quantity=holding.quantity,
                    market_value=holding.total_value,
                    cost_basis=holding.basis,
                    unrealized_gain=unrealized_gain,
                    current_price=holding.current_price,
                    allocation_percent=allocation_percent,
                    one_day_price_change_dollars=holding.one_day_change_dollars,
                    one_day_change_percent=holding.one_day_change_percent,
                    one_day_value_change=one_day_value_change,
                    price_as_of=holding.price_updated_at,
                    holding_as_of=holding.last_synced_at,
                    is_manual=holding.is_manual,
                    included_for_net_worth=included,
                )
            )
        holdings.sort(key=self._holding_sort_key)
        holding_count = len(holdings)
        holdings_truncated = holding_count > MAX_HOLDINGS_IN_REPORT
        bounded_holdings = tuple(holdings[:MAX_HOLDINGS_IN_REPORT])

        missing_value_count = sum(1 for holding in snapshot.holdings if holding.total_value is None)
        missing_one_day_count = sum(
            1 for holding in snapshot.holdings if self._one_day_value_change(holding) is None
        )
        if missing_value_count:
            warnings.append(
                DataQualityWarning(
                    code="holding_value_missing",
                    severity="warning",
                    count=missing_value_count,
                )
            )
        if balance_difference_count:
            warnings.append(
                DataQualityWarning(
                    code="investment_balance_not_fully_mapped_to_holdings",
                    severity="info",
                    count=balance_difference_count,
                )
            )
        if snapshot.holdings_available and missing_one_day_count:
            warnings.append(
                DataQualityWarning(
                    code="holding_one_day_performance_missing",
                    severity="info",
                    count=missing_one_day_count,
                )
            )

        candidates = context.investment_transfers()
        status: Literal["provisional", "unknown"] = (
            "provisional" if investment_accounts else "unknown"
        )
        if not investment_accounts:
            reason = "no_investment_accounts"
        elif not snapshot.holdings_available:
            reason = "holdings_and_allocation_not_synced"
        elif missing_value_count:
            reason = "holding_values_incomplete"
        else:
            reason = "account_scope_review_required"
        allocation_available = (
            snapshot.holdings_available
            and total_holdings_value is not None
            and total_holdings_value > 0
        )
        allocation_status: Literal["available", "unknown"] = (
            "available" if allocation_available else "unknown"
        )
        return InvestmentSnapshotReport(
            as_of=snapshot.sync_status.finished_at or snapshot.sync_status.snapshot_at,
            range_start=snapshot.range_start,
            range_end=snapshot.range_end,
            formula_version=INVESTMENT_FORMULA_VERSION,
            account_scope_policy_version=ACCOUNT_SCOPE_POLICY_VERSION,
            scope_review_required=True,
            scope_overrides_active=self._scope_policy.has_overrides,
            status=status,
            reason_code=reason,
            account_scope=scope.account_items,
            accounts=tuple(accounts),
            holdings=bounded_holdings,
            holding_count=holding_count,
            holdings_truncated=holdings_truncated,
            total_investment_balance=total_investment_balance,
            total_holdings_value=total_holdings_value,
            total_one_day_value_change=total_one_day_value_change,
            total_one_day_change_percent=total_one_day_change_percent,
            one_day_performance_available=(
                total_one_day_value_change is not None and total_one_day_change_percent is not None
            ),
            potential_contribution_count=candidates.count,
            potential_contribution_amount=candidates.amount,
            holdings_available=snapshot.holdings_available,
            allocation_analysis=allocation_status,
            tax_lot_analysis="unknown",
            data_quality=tuple(warnings),
        )
