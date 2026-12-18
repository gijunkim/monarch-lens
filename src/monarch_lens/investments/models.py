"""Investment monitoring contracts with explicit unsupported states."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from monarch_lens.analytics.models import DataQualityWarning, ScopeAccount, _money


def _decimal(value: Decimal | None) -> str | None:
    return format(value, "f") if value is not None else None


def _percent(value: Decimal | None) -> str | None:
    return format(value.quantize(Decimal("0.01")), "f") if value is not None else None


@dataclass(frozen=True, slots=True)
class InvestmentAccount:
    label: str
    account_type: str | None
    balance: Decimal | None
    included_for_net_worth: bool
    holding_count: int
    holdings_value: Decimal | None
    balance_not_in_holdings: Decimal | None
    one_day_value_change: Decimal | None
    one_day_change_percent: Decimal | None

    def to_payload(self) -> dict[str, object]:
        return {
            "label": self.label,
            "account_type": self.account_type,
            "balance": _money(self.balance),
            "included_for_net_worth": self.included_for_net_worth,
            "holding_count": self.holding_count,
            "holdings_value": _money(self.holdings_value),
            "balance_not_in_holdings": _money(self.balance_not_in_holdings),
            "one_day_value_change": _money(self.one_day_value_change),
            "one_day_change_percent": _percent(self.one_day_change_percent),
        }


@dataclass(frozen=True, slots=True)
class InvestmentHolding:
    account_label: str
    name: str
    ticker: str | None
    security_type: str | None
    quantity: Decimal | None
    market_value: Decimal | None
    cost_basis: Decimal | None
    unrealized_gain: Decimal | None
    current_price: Decimal | None
    allocation_percent: Decimal | None
    one_day_price_change_dollars: Decimal | None
    one_day_change_percent: Decimal | None
    one_day_value_change: Decimal | None
    price_as_of: str | None
    holding_as_of: str | None
    is_manual: bool
    included_for_net_worth: bool

    def to_payload(self) -> dict[str, object]:
        return {
            "account_label": self.account_label,
            "name": self.name,
            "ticker": self.ticker,
            "security_type": self.security_type,
            "quantity": _decimal(self.quantity),
            "market_value": _money(self.market_value),
            "cost_basis": _money(self.cost_basis),
            "unrealized_gain": _money(self.unrealized_gain),
            "current_price": _money(self.current_price),
            "allocation_percent": _percent(self.allocation_percent),
            "one_day_price_change_dollars": _money(self.one_day_price_change_dollars),
            "one_day_change_percent": _percent(self.one_day_change_percent),
            "one_day_value_change": _money(self.one_day_value_change),
            "price_as_of": self.price_as_of,
            "holding_as_of": self.holding_as_of,
            "is_manual": self.is_manual,
            "included_for_net_worth": self.included_for_net_worth,
        }


@dataclass(frozen=True, slots=True)
class InvestmentSnapshotReport:
    as_of: datetime
    range_start: date
    range_end: date
    formula_version: str
    account_scope_policy_version: str
    scope_review_required: bool
    scope_overrides_active: bool
    status: Literal["provisional", "unknown"]
    reason_code: str
    account_scope: tuple[ScopeAccount, ...]
    accounts: tuple[InvestmentAccount, ...]
    holdings: tuple[InvestmentHolding, ...]
    holding_count: int
    holdings_truncated: bool
    total_investment_balance: Decimal | None
    total_holdings_value: Decimal | None
    total_one_day_value_change: Decimal | None
    total_one_day_change_percent: Decimal | None
    one_day_performance_available: bool
    potential_contribution_count: int
    potential_contribution_amount: Decimal
    holdings_available: bool
    allocation_analysis: Literal["available", "unknown"]
    tax_lot_analysis: Literal["available", "unknown"]
    data_quality: tuple[DataQualityWarning, ...]

    def to_payload(self) -> dict[str, object]:
        return {
            "as_of": self.as_of.isoformat(),
            "period": {
                "start_date": self.range_start.isoformat(),
                "end_date": self.range_end.isoformat(),
            },
            "formula_version": self.formula_version,
            "account_scope_policy_version": self.account_scope_policy_version,
            "scope_review_required": self.scope_review_required,
            "scope_overrides_active": self.scope_overrides_active,
            "status": self.status,
            "reason_code": self.reason_code,
            "account_scope": [item.to_payload() for item in self.account_scope],
            "accounts": [item.to_payload() for item in self.accounts],
            "holdings": [item.to_payload() for item in self.holdings],
            "holding_count": self.holding_count,
            "holdings_truncated": self.holdings_truncated,
            "total_investment_balance": _money(self.total_investment_balance),
            "total_holdings_value": _money(self.total_holdings_value),
            "total_one_day_value_change": _money(self.total_one_day_value_change),
            "total_one_day_change_percent": _percent(self.total_one_day_change_percent),
            "one_day_performance_available": self.one_day_performance_available,
            "potential_contribution_count": self.potential_contribution_count,
            "potential_contribution_amount": _money(self.potential_contribution_amount),
            "holdings_available": self.holdings_available,
            "allocation_analysis": self.allocation_analysis,
            "tax_lot_analysis": self.tax_lot_analysis,
            "data_quality": [item.to_payload() for item in self.data_quality],
        }
