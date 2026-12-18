"""Bounded, redacted adaptive-budget proposal contracts."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from monarch_lens.analytics.models import DataQualityWarning, ScopeAccount, _money

BudgetRole = Literal["fixed", "sinking", "flexible", "savings", "aggregate"]
BudgetStatus = Literal["provisional", "unknown"]


@dataclass(frozen=True, slots=True)
class BudgetLine:
    category: str
    category_group: str | None
    role: BudgetRole
    observed_monthly_average: Decimal
    proposed_monthly_amount: Decimal
    active_month_count: int
    variability_ratio: Decimal | None
    confidence: Literal["high", "medium", "low"]
    rationale_code: str

    def to_payload(self) -> dict[str, object]:
        return {
            "category": self.category,
            "category_group": self.category_group,
            "role": self.role,
            "observed_monthly_average": _money(self.observed_monthly_average),
            "proposed_monthly_amount": _money(self.proposed_monthly_amount),
            "active_month_count": self.active_month_count,
            "variability_ratio": (
                format(self.variability_ratio.quantize(Decimal("0.01")), "f")
                if self.variability_ratio is not None
                else None
            ),
            "confidence": self.confidence,
            "rationale_code": self.rationale_code,
        }


@dataclass(frozen=True, slots=True)
class BudgetProposalReport:
    as_of: datetime
    range_start: date
    range_end: date
    formula_version: str
    account_scope_policy_version: str
    scope_review_required: bool
    scope_overrides_active: bool
    account_scope: tuple[ScopeAccount, ...]
    status: BudgetStatus
    reason_code: str
    lines: tuple[BudgetLine, ...]
    observed_monthly_income: Decimal | None
    observed_monthly_consumption: Decimal | None
    proposed_monthly_expense_budget: Decimal | None
    proposed_monthly_savings_allocation: Decimal | None
    projected_monthly_savings_improvement: Decimal | None
    ninety_day_savings_target: Decimal | None
    target_period_start: date
    target_period_end: date
    data_quality: tuple[DataQualityWarning, ...]
    proposal_id: str | None = None
    proposal_state: str | None = None
    proposal_expires_at: datetime | None = None

    def payload_without_proposal(self) -> dict[str, object]:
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
            "account_scope": [item.to_payload() for item in self.account_scope],
            "status": self.status,
            "reason_code": self.reason_code,
            "lines": [line.to_payload() for line in self.lines],
            "observed_monthly_income": _money(self.observed_monthly_income),
            "observed_monthly_consumption": _money(self.observed_monthly_consumption),
            "proposed_monthly_expense_budget": _money(self.proposed_monthly_expense_budget),
            "proposed_monthly_savings_allocation": _money(self.proposed_monthly_savings_allocation),
            "projected_monthly_savings_improvement": _money(
                self.projected_monthly_savings_improvement
            ),
            "ninety_day_savings_target": _money(self.ninety_day_savings_target),
            "target_period": {
                "start_date": self.target_period_start.isoformat(),
                "end_date": self.target_period_end.isoformat(),
            },
            "data_quality": [item.to_payload() for item in self.data_quality],
        }

    def to_payload(self) -> dict[str, object]:
        payload = self.payload_without_proposal()
        payload.update(
            {
                "proposal_id": self.proposal_id,
                "proposal_state": self.proposal_state,
                "proposal_expires_at": (
                    self.proposal_expires_at.isoformat()
                    if self.proposal_expires_at is not None
                    else None
                ),
            }
        )
        return payload
