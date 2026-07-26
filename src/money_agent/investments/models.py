"""Investment monitoring contracts with explicit unsupported states."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from money_agent.analytics.models import DataQualityWarning, ScopeAccount, _money


@dataclass(frozen=True, slots=True)
class InvestmentAccount:
    label: str
    account_type: str | None
    balance: Decimal | None
    included_for_net_worth: bool

    def to_payload(self) -> dict[str, object]:
        return {
            "label": self.label,
            "account_type": self.account_type,
            "balance": _money(self.balance),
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
    total_investment_balance: Decimal | None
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
            "total_investment_balance": _money(self.total_investment_balance),
            "potential_contribution_count": self.potential_contribution_count,
            "potential_contribution_amount": _money(self.potential_contribution_amount),
            "holdings_available": self.holdings_available,
            "allocation_analysis": self.allocation_analysis,
            "tax_lot_analysis": self.tax_lot_analysis,
            "data_quality": [item.to_payload() for item in self.data_quality],
        }
