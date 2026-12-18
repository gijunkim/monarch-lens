"""Strict data contracts for safe, financial reports."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Literal

MetricStatus = Literal["available", "provisional", "unknown"]
Severity = Literal["info", "warning", "error"]


def _money(value: Decimal | None) -> str | None:
    if value is None:
        return None
    return format(value.quantize(Decimal("0.01")), "f")


def _ratio(value: Decimal | None) -> str | None:
    if value is None:
        return None
    return format(value.quantize(Decimal("0.0001")), "f")


@dataclass(frozen=True, slots=True)
class ScopeAccount:
    """A label-only account-scope item; source identifiers never leave analytics."""

    label: str
    account_type: str | None
    is_asset: bool
    included_for_cash_flow: bool
    included_for_net_worth: bool
    reason: str

    def to_payload(self) -> dict[str, object]:
        return {
            "label": self.label,
            "account_type": self.account_type,
            "is_asset": self.is_asset,
            "included_for_cash_flow": self.included_for_cash_flow,
            "included_for_net_worth": self.included_for_net_worth,
            "reason": self.reason,
        }


@dataclass(frozen=True, slots=True)
class DataQualityWarning:
    code: str
    severity: Severity
    count: int

    def to_payload(self) -> dict[str, object]:
        return {"code": self.code, "severity": self.severity, "count": self.count}


@dataclass(frozen=True, slots=True)
class MetricResult:
    name: str
    status: MetricStatus
    unit: Literal["currency", "ratio"]
    value: Decimal | None
    reason_code: str | None
    components: tuple[tuple[str, Decimal], ...] = ()

    def to_payload(self) -> dict[str, object]:
        formatter = _ratio if self.unit == "ratio" else _money
        return {
            "name": self.name,
            "status": self.status,
            "unit": self.unit,
            "value": formatter(self.value),
            "reason_code": self.reason_code,
            "components": {name: _money(value) for name, value in self.components},
        }


@dataclass(frozen=True, slots=True)
class MonthlyCashFlow:
    month: str
    income: Decimal | None
    consumption: Decimal | None
    savings_residual: Decimal | None
    transfers_excluded: Decimal
    pending_excluded: Decimal
    unclassified_excluded: Decimal

    def to_payload(self) -> dict[str, object]:
        return {
            "month": self.month,
            "income": _money(self.income),
            "consumption": _money(self.consumption),
            "savings_residual": _money(self.savings_residual),
            "transfers_excluded": _money(self.transfers_excluded),
            "pending_excluded": _money(self.pending_excluded),
            "unclassified_excluded": _money(self.unclassified_excluded),
        }


@dataclass(frozen=True, slots=True)
class CategorySpend:
    category: str
    category_group: str | None
    amount: Decimal
    transaction_count: int

    def to_payload(self) -> dict[str, object]:
        return {
            "category": self.category,
            "category_group": self.category_group,
            "amount": _money(self.amount),
            "transaction_count": self.transaction_count,
        }


@dataclass(frozen=True, slots=True)
class SubscriptionCandidate:
    merchant: str
    category: str | None
    cadence: str
    confidence: Literal["high", "medium", "low"]
    occurrence_count: int
    average_amount: Decimal
    annualized_amount: Decimal | None
    first_seen: date
    last_seen: date
    last_charge: Decimal
    prior_median: Decimal

    def to_payload(self) -> dict[str, object]:
        return {
            "merchant": self.merchant,
            "category": self.category,
            "cadence": self.cadence,
            "confidence": self.confidence,
            "occurrence_count": self.occurrence_count,
            "average_amount": _money(self.average_amount),
            "annualized_amount": _money(self.annualized_amount),
            "first_seen": self.first_seen.isoformat(),
            "last_seen": self.last_seen.isoformat(),
            "last_charge": _money(self.last_charge),
            "prior_median": _money(self.prior_median),
            "price_changed": self.last_charge != self.prior_median,
            "price_change": _money(self.last_charge - self.prior_median),
        }


@dataclass(frozen=True, slots=True)
class BaselineReport:
    as_of: datetime
    range_start: date
    range_end: date
    formula_version: str
    account_scope_policy_version: str
    scope_review_required: bool
    scope_overrides_active: bool
    account_scope: tuple[ScopeAccount, ...]
    metrics: tuple[MetricResult, ...]
    monthly_cash_flow: tuple[MonthlyCashFlow, ...]
    data_quality: tuple[DataQualityWarning, ...]
    recurring_candidate_count: int
    possible_duplicate_group_count: int
    possible_anomaly_count: int
    potential_investment_contribution_count: int
    potential_investment_contribution_amount: Decimal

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
            "account_scope": [item.to_payload() for item in self.account_scope],
            "metrics": [item.to_payload() for item in self.metrics],
            "monthly_cash_flow": [item.to_payload() for item in self.monthly_cash_flow],
            "data_quality": [item.to_payload() for item in self.data_quality],
            "diagnostics": {
                "recurring_candidate_count": self.recurring_candidate_count,
                "possible_duplicate_group_count": self.possible_duplicate_group_count,
                "possible_anomaly_count": self.possible_anomaly_count,
                "potential_investment_contribution_count": (
                    self.potential_investment_contribution_count
                ),
                "potential_investment_contribution_amount": _money(
                    self.potential_investment_contribution_amount
                ),
            },
        }


@dataclass(frozen=True, slots=True)
class SpendingReport:
    as_of: datetime
    range_start: date
    range_end: date
    formula_version: str
    status: MetricStatus
    reason_code: str | None
    categories: tuple[CategorySpend, ...]
    data_quality: tuple[DataQualityWarning, ...]

    def to_payload(self) -> dict[str, object]:
        return {
            "as_of": self.as_of.isoformat(),
            "period": {
                "start_date": self.range_start.isoformat(),
                "end_date": self.range_end.isoformat(),
            },
            "formula_version": self.formula_version,
            "status": self.status,
            "reason_code": self.reason_code,
            "categories": [item.to_payload() for item in self.categories],
            "data_quality": [item.to_payload() for item in self.data_quality],
        }


@dataclass(frozen=True, slots=True)
class SubscriptionReport:
    as_of: datetime
    range_start: date
    range_end: date
    formula_version: str
    status: MetricStatus
    reason_code: str | None
    candidates: tuple[SubscriptionCandidate, ...]
    data_quality: tuple[DataQualityWarning, ...]

    def to_payload(self) -> dict[str, object]:
        return {
            "as_of": self.as_of.isoformat(),
            "period": {
                "start_date": self.range_start.isoformat(),
                "end_date": self.range_end.isoformat(),
            },
            "formula_version": self.formula_version,
            "status": self.status,
            "reason_code": self.reason_code,
            "candidates": [item.to_payload() for item in self.candidates],
            "data_quality": [item.to_payload() for item in self.data_quality],
        }
