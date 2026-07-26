"""Read-only weekly and monthly-close report generation."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from typing import Literal

from money_agent.analytics.contracts import (
    ACCOUNT_SCOPE_POLICY_VERSION,
    BASELINE_FORMULA_VERSION,
)
from money_agent.analytics.policy import ScopePolicy
from money_agent.analytics.repository import AnalyticsRepository
from money_agent.analytics.service import AnalyticsService, _magnitude
from money_agent.budgeting import BudgetService
from money_agent.proposals import ProposalRepository
from money_agent.reports.models import ReviewAction, ReviewObservation, ReviewReport


class ReviewService:
    """Produce concise, bounded reviews from deterministic local engines."""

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

    def weekly(self) -> ReviewReport:
        snapshot = self._repository.load_snapshot(months=24)
        start = snapshot.range_end - timedelta(days=6)
        return self._build("weekly", start, snapshot.range_end)

    def monthly_close(self) -> ReviewReport:
        snapshot = self._repository.load_snapshot(months=24)
        current_month = snapshot.range_end.replace(day=1)
        end = current_month - timedelta(days=1)
        start = end.replace(day=1)
        return self._build("monthly_close", start, end)

    def _build(
        self,
        review_type: str,
        period_start: date,
        period_end: date,
    ) -> ReviewReport:
        snapshot = self._repository.load_snapshot(months=24)
        analytics = AnalyticsService(self._repository, scope_policy=self._scope_policy)
        scope = analytics._scope(snapshot, self._scope_policy)
        direction = analytics._direction(snapshot, scope)
        classified = analytics._classify(snapshot, scope, direction)
        warnings = analytics._warnings(snapshot, scope, direction, classified)
        recent = [
            item
            for item in classified
            if period_start <= item.source.transaction_date <= period_end
        ]
        income = sum(
            (_magnitude(item.source.amount) for item in recent if item.flow == "income"),
            Decimal("0"),
        )
        consumption = sum(
            (_magnitude(item.source.amount) for item in recent if item.flow == "expense"),
            Decimal("0"),
        )
        baseline = analytics.baseline(months=12)
        metrics = {metric.name: metric for metric in baseline.metrics}
        cash_flow = metrics["cash_flow_savings_rate"]
        budget = BudgetService(
            self._repository,
            self._proposal_repository,
            scope_policy=self._scope_policy,
        ).build(months=12)
        observations = (
            ReviewObservation(
                code="period_income",
                label="Period recognized income",
                value=f"{income:.2f}",
                status="provisional",
                detail="Positive income-category transactions only; transfers are excluded.",
            ),
            ReviewObservation(
                code="period_consumption",
                label="Period recognized consumption",
                value=f"{consumption:.2f}",
                status="provisional",
                detail="Posted expense-category transactions in the reviewed period.",
            ),
            ReviewObservation(
                code="cash_flow_savings_rate",
                label="Cash-flow savings rate",
                value=(
                    format(cash_flow.value.quantize(Decimal("0.0001")), "f")
                    if cash_flow.value is not None
                    else None
                ),
                status=cash_flow.status,
                detail=cash_flow.reason_code or "Deterministic baseline metric.",
            ),
            ReviewObservation(
                code="budget_target",
                label="Proposed 90-day savings target",
                value=(
                    f"{budget.ninety_day_savings_target:.2f}"
                    if budget.ninety_day_savings_target is not None
                    else None
                ),
                status=budget.status,
                detail="Draft only; requires review before any future application.",
            ),
        )
        actions: list[ReviewAction] = []
        if baseline.scope_review_required:
            actions.append(
                ReviewAction(
                    code="review_account_scope",
                    title="Confirm account scope",
                    rationale="Provisional metrics depend on the current local scope policy.",
                    expected_effect="Prevents shared or stale accounts from distorting the budget.",
                )
            )
        if any(item.code == "transactions_with_unexpected_flow_direction" for item in warnings):
            actions.append(
                ReviewAction(
                    code="review_flow_direction",
                    title="Review opposite-sign transactions",
                    rationale=(
                        "Refunds, reimbursements, or category errors are excluded "
                        "from savings math."
                    ),
                    expected_effect="Improves confidence in savings and budget baselines.",
                )
            )
        actions.append(
            ReviewAction(
                code="review_budget_draft",
                title="Review the budget draft",
                rationale=(
                    "The deterministic budget engine can produce a local draft "
                    "for the current evidence period."
                ),
                expected_effect="Sets a controlled savings target without changing Monarch.",
            )
        )
        status: Literal["provisional", "unknown"] = (
            "provisional" if cash_flow.status != "unknown" else "unknown"
        )
        return ReviewReport(
            review_type=review_type,  # type: ignore[arg-type]
            as_of=baseline.as_of,
            range_start=period_start,
            range_end=period_end,
            formula_version=BASELINE_FORMULA_VERSION,
            account_scope_policy_version=ACCOUNT_SCOPE_POLICY_VERSION,
            scope_review_required=baseline.scope_review_required,
            scope_overrides_active=self._scope_policy.has_overrides,
            account_scope=scope.account_items,
            status=status,
            reason_code=(
                "account_scope_review_required"
                if baseline.scope_review_required and status == "provisional"
                else cash_flow.reason_code or "metric_unknown"
            ),
            observations=observations,
            actions=tuple(actions[:3]),
            data_quality=warnings,
        )
