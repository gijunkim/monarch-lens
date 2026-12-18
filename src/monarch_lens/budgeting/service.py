"""Deterministic adaptive budget and 90-day savings proposal engine."""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import ROUND_CEILING, ROUND_DOWN, Decimal
from typing import Literal

from monarch_lens.analytics.context import AnalysisContext, month_key, next_month
from monarch_lens.analytics.contracts import (
    ACCOUNT_SCOPE_POLICY_VERSION,
    BASELINE_FORMULA_VERSION,
)
from monarch_lens.analytics.policy import ScopePolicy
from monarch_lens.analytics.repository import AnalyticsRepository
from monarch_lens.budgeting.models import BudgetLine, BudgetProposalReport
from monarch_lens.proposals import ProposalRecord, ProposalRepository

BUDGET_FORMULA_VERSION = "2026-12-18.1"
MAX_BUDGET_MONTHS = 24
MAX_BUDGET_LINES = 25
TARGET_LOOKBACK_MONTHS = 3


def _round_to_step(value: Decimal, step: Decimal, rounding: str) -> Decimal:
    if step <= 0:
        raise ValueError("The rounding step must be positive.")
    return (value / step).to_integral_value(rounding=rounding) * step


def _round_up_ten(value: Decimal) -> Decimal:
    return _round_to_step(value, Decimal("10"), ROUND_CEILING)


def _round_down_ten(value: Decimal) -> Decimal:
    return _round_to_step(value, Decimal("10"), ROUND_DOWN)


def _round_down_fifty(value: Decimal) -> Decimal:
    return _round_to_step(value, Decimal("50"), ROUND_DOWN)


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
        return self.from_context(AnalysisContext.build(snapshot, self._scope_policy))

    @staticmethod
    def from_context(context: AnalysisContext) -> BudgetProposalReport:
        snapshot = context.snapshot
        scope = context.scope
        warnings = context.warnings
        classified = context.classified
        month_keys = tuple(row.month for row in context.monthly)
        month_count = len(month_keys)
        category_totals: dict[tuple[str, str | None], dict[str, Decimal]] = defaultdict(
            lambda: defaultdict(Decimal)
        )
        for item in classified:
            key = item.expense_key
            if key is not None:
                category_totals[key][month_key(item.source.transaction_date)] += item.consumption

        lines: list[BudgetLine] = []
        for (category, group), monthly_values in sorted(
            category_totals.items(),
            key=lambda item: -sum(item[1].values()),
        ):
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
                    proposed_monthly_amount=max(Decimal(0), proposed),
                    active_month_count=active_months,
                    variability_ratio=variability,
                    confidence=confidence,
                    rationale_code="net_credit_budget_floor_zero" if average < 0 else rationale,
                )
            )

        observed_income = context.totals.income / month_count
        observed_consumption = context.totals.consumption / month_count
        proposed_expense_budget = sum(
            (line.proposed_monthly_amount for line in lines), Decimal("0")
        )
        if len(lines) > MAX_BUDGET_LINES:
            tail = lines[MAX_BUDGET_LINES - 1 :]
            active = {
                month
                for line in tail
                for month, value in category_totals[(line.category, line.category_group)].items()
                if value > 0
            }
            lines[MAX_BUDGET_LINES - 1 :] = [
                BudgetLine(
                    category="Other categories",
                    category_group=None,
                    role="aggregate",
                    observed_monthly_average=sum(
                        (line.observed_monthly_average for line in tail), Decimal(0)
                    ),
                    proposed_monthly_amount=sum(
                        (line.proposed_monthly_amount for line in tail), Decimal(0)
                    ),
                    active_month_count=len(active),
                    variability_ratio=None,
                    confidence="low",
                    rationale_code="remaining_categories_summed_after_rounding",
                )
            ]
        projected_improvement = observed_consumption - proposed_expense_budget
        recent = context.monthly[-TARGET_LOOKBACK_MONTHS:]
        recent_income = sum((row.income or Decimal(0) for row in recent), Decimal(0)) / len(recent)
        recent_consumption = sum(
            (row.consumption or Decimal(0) for row in recent), Decimal(0)
        ) / len(recent)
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
        target_start = next_month(snapshot.range_end)
        target_end = next_month(next_month(next_month(target_start))) - timedelta(days=1)
        metric = context.totals.savings_rate()
        available = metric.status != "unknown" and recent_income > 0
        reason = metric.reason_code or "account_scope_review_required"
        if metric.status != "unknown" and recent_income <= 0:
            reason = "recognized_income_not_positive"
        if not available:
            savings_allocation = None
            lines.clear()
        return BudgetProposalReport(
            as_of=snapshot.sync_status.finished_at or snapshot.sync_status.snapshot_at,
            range_start=snapshot.range_start,
            range_end=snapshot.range_end,
            formula_version=f"{BASELINE_FORMULA_VERSION}-budget-{BUDGET_FORMULA_VERSION}",
            account_scope_policy_version=ACCOUNT_SCOPE_POLICY_VERSION,
            scope_review_required=True,
            scope_overrides_active=context.policy.has_overrides,
            account_scope=scope.account_items,
            status="provisional" if available else "unknown",
            reason_code=reason,
            lines=tuple(lines),
            observed_monthly_income=observed_income if available else None,
            observed_monthly_consumption=observed_consumption if available else None,
            proposed_monthly_expense_budget=proposed_expense_budget if available else None,
            proposed_monthly_savings_allocation=savings_allocation,
            projected_monthly_savings_improvement=(projected_improvement if available else None),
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
