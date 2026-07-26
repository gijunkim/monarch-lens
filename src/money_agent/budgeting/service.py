"""Deterministic adaptive budget and 90-day savings proposal engine."""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import ROUND_CEILING, ROUND_DOWN, Decimal
from typing import Literal

from money_agent.analytics.contracts import (
    ACCOUNT_SCOPE_POLICY_VERSION,
    BASELINE_FORMULA_VERSION,
)
from money_agent.analytics.policy import ScopePolicy
from money_agent.analytics.repository import AnalyticsRepository
from money_agent.analytics.service import AnalyticsService, _magnitude
from money_agent.budgeting.models import BudgetLine, BudgetProposalReport
from money_agent.proposals import ProposalRecord, ProposalRepository

BUDGET_FORMULA_VERSION = "2026-07-26.1"
MAX_BUDGET_MONTHS = 24
MAX_BUDGET_LINES = 25
TARGET_LOOKBACK_MONTHS = 3


def _round_up_ten(value: Decimal) -> Decimal:
    return value.quantize(Decimal("10"), rounding=ROUND_CEILING)


def _round_down_ten(value: Decimal) -> Decimal:
    return value.quantize(Decimal("10"), rounding=ROUND_DOWN)


def _round_down_fifty(value: Decimal) -> Decimal:
    return value.quantize(Decimal("50"), rounding=ROUND_DOWN)


def _month_sequence(start: date, end: date) -> tuple[str, ...]:
    result: list[str] = []
    current = start.replace(day=1)
    while current <= end:
        result.append(current.isoformat())
        if current.month == 12:
            current = date(current.year + 1, 1, 1)
        else:
            current = date(current.year, current.month + 1, 1)
    return tuple(result)


def _next_month(value: date) -> date:
    if value.month == 12:
        return date(value.year + 1, 1, 1)
    return date(value.year, value.month + 1, 1)


def _month_difference(start: date, end: date) -> int:
    return (end.year - start.year) * 12 + end.month - start.month + 1


class BudgetService:
    """Build safe draft proposals from the latest successful encrypted sync."""

    def __init__(
        self,
        repository: AnalyticsRepository,
        proposal_repository: ProposalRepository,
        *,
        scope_policy: ScopePolicy | None = None,
    ) -> None:
        self._repository = repository
        self._proposal_repository = proposal_repository
        self._scope_policy = scope_policy or ScopePolicy()

    def build(self, *, months: int = 12) -> BudgetProposalReport:
        if (
            isinstance(months, bool)
            or not isinstance(months, int)
            or not 1 <= months <= MAX_BUDGET_MONTHS
        ):
            raise ValueError(f"months must be an integer from 1 through {MAX_BUDGET_MONTHS}.")
        snapshot = self._repository.load_snapshot(months=months)
        analytics = AnalyticsService(self._repository, scope_policy=self._scope_policy)
        scope = analytics._scope(snapshot, self._scope_policy)
        direction = analytics._direction(snapshot, scope)
        classified = analytics._classify(snapshot, scope, direction)
        warnings = analytics._warnings(snapshot, scope, direction, classified)
        month_keys = _month_sequence(snapshot.range_start, snapshot.range_end)
        month_count = len(month_keys)
        category_totals: dict[tuple[str, str | None], dict[str, Decimal]] = defaultdict(
            lambda: defaultdict(Decimal)
        )
        income_by_month: dict[str, Decimal] = defaultdict(Decimal)
        consumption_by_month: dict[str, Decimal] = defaultdict(Decimal)
        for item in classified:
            month = item.source.transaction_date.replace(day=1).isoformat()
            amount = _magnitude(item.source.amount)
            if item.flow == "income":
                income_by_month[month] += amount
            elif item.flow == "expense":
                consumption_by_month[month] += amount
                key = (item.source.category or "Uncategorized expense", item.source.category_group)
                category_totals[key][month] += amount

        lines: list[BudgetLine] = []
        for (category, group), monthly_values in sorted(
            category_totals.items(),
            key=lambda item: -sum(item[1].values()),
        )[:MAX_BUDGET_LINES]:
            values = [monthly_values.get(month, Decimal("0")) for month in month_keys]
            total = sum(values, Decimal("0"))
            average = total / Decimal(month_count)
            active_months = sum(value > 0 for value in values)
            mean_absolute_deviation = sum((abs(value - average) for value in values), Decimal("0"))
            variability = (
                mean_absolute_deviation / Decimal(month_count) / average if average > 0 else None
            )
            if active_months >= max(3, month_count - 2) and (
                variability or Decimal("0")
            ) <= Decimal("0.25"):
                role: Literal["fixed", "sinking", "flexible"] = "fixed"
                proposed = _round_up_ten(average)
                confidence: Literal["high", "medium", "low"] = "high"
                rationale = "stable_monthly_obligation"
            elif active_months < max(3, month_count // 2) or (
                variability or Decimal("0")
            ) >= Decimal("0.75"):
                role = "sinking"
                proposed = _round_down_ten(average)
                confidence = "medium" if active_months >= 3 else "low"
                rationale = "sinking_fund_baseline_candidate"
            else:
                role = "flexible"
                proposed = _round_down_ten(average * Decimal("0.95"))
                confidence = "medium" if active_months >= 6 else "low"
                rationale = "discretionary_spending_pool_candidate"
            lines.append(
                BudgetLine(
                    category=category,
                    category_group=group,
                    role=role,
                    observed_monthly_average=average,
                    proposed_monthly_amount=proposed,
                    active_month_count=active_months,
                    variability_ratio=variability,
                    confidence=confidence,
                    rationale_code=rationale,
                )
            )

        observed_income = sum(income_by_month.values(), Decimal("0")) / Decimal(month_count)
        observed_consumption = sum(consumption_by_month.values(), Decimal("0")) / Decimal(
            month_count
        )
        proposed_expense_budget = sum(
            (line.proposed_monthly_amount for line in lines), Decimal("0")
        )
        projected_improvement = observed_consumption - proposed_expense_budget
        recent_keys = month_keys[-min(TARGET_LOOKBACK_MONTHS, month_count) :]
        recent_income = sum(
            (income_by_month.get(key, Decimal("0")) for key in recent_keys), Decimal("0")
        ) / Decimal(len(recent_keys))
        recent_consumption = sum(
            (consumption_by_month.get(key, Decimal("0")) for key in recent_keys), Decimal("0")
        ) / Decimal(len(recent_keys))
        recent_residual = recent_income - recent_consumption
        savings_allocation = (
            _round_down_fifty(
                min(
                    max(recent_residual, Decimal("0")) * Decimal("0.25"),
                    recent_income * Decimal("0.10"),
                )
            )
            if recent_income > 0
            else None
        )
        target_start = _next_month(snapshot.range_end)
        target_end = _next_month(_next_month(_next_month(target_start))) - timedelta(days=1)
        status: Literal["provisional", "unknown"] = (
            "provisional" if recent_income > 0 else "unknown"
        )
        reason = (
            "account_scope_review_required"
            if status == "provisional"
            else "recognized_income_not_positive"
        )
        if any(item.code == "transactions_unclassified" for item in warnings):
            reason = "incomplete_flow_classification"
        return BudgetProposalReport(
            as_of=snapshot.sync_status.finished_at or snapshot.sync_status.snapshot_at,
            range_start=snapshot.range_start,
            range_end=snapshot.range_end,
            formula_version=f"{BASELINE_FORMULA_VERSION}-budget-{BUDGET_FORMULA_VERSION}",
            account_scope_policy_version=ACCOUNT_SCOPE_POLICY_VERSION,
            scope_review_required=True,
            scope_overrides_active=self._scope_policy.has_overrides,
            account_scope=scope.account_items,
            status=status,
            reason_code=reason,
            lines=tuple(lines),
            observed_monthly_income=observed_income if recent_income > 0 else None,
            observed_monthly_consumption=observed_consumption if recent_income > 0 else None,
            proposed_monthly_expense_budget=proposed_expense_budget if recent_income > 0 else None,
            proposed_monthly_savings_allocation=savings_allocation,
            projected_monthly_savings_improvement=(
                projected_improvement if recent_income > 0 else None
            ),
            ninety_day_savings_target=(
                savings_allocation * Decimal("3") if savings_allocation is not None else None
            ),
            target_period_start=target_start,
            target_period_end=target_end,
            data_quality=warnings,
        )

    def prepare(self, *, months: int = 12) -> tuple[BudgetProposalReport, ProposalRecord]:
        report = self.build(months=months)
        payload = report.payload_without_proposal()
        encoded = json.dumps(payload, ensure_ascii=True, separators=(",", ":"), sort_keys=True)
        proposal_id = "budget-" + hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:24]
        created_at = datetime.now().astimezone()
        expires_at = created_at + timedelta(days=30)
        record = self._proposal_repository.create_draft(
            proposal_id=proposal_id,
            proposal_kind="budget",
            created_at=created_at,
            expires_at=expires_at,
            evidence_range_start=report.range_start.isoformat(),
            evidence_range_end=report.range_end.isoformat(),
            method_version=report.formula_version,
            payload=payload,
        )
        return (
            replace(
                report,
                proposal_id=record.proposal_id,
                proposal_state=record.state,
                proposal_expires_at=record.expires_at,
            ),
            record,
        )
