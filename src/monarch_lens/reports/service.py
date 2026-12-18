"""Read-only weekly and monthly-close report generation."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from typing import Literal

from monarch_lens.analytics.context import AnalysisContext
from monarch_lens.analytics.contracts import (
    ACCOUNT_SCOPE_POLICY_VERSION,
    BASELINE_FORMULA_VERSION,
)
from monarch_lens.analytics.policy import ScopePolicy
from monarch_lens.analytics.repository import AnalyticsRepository
from monarch_lens.budgeting import BudgetService
from monarch_lens.proposals import ProposalRepository
from monarch_lens.reports.models import ReviewAction, ReviewObservation, ReviewReport


class ReviewService:
    """Produce concise, bounded reviews from deterministic local engines."""

    def __init__(
        self,
        repository: AnalyticsRepository,
        proposal_repository: ProposalRepository | None = None,
        *,
        scope_policy: ScopePolicy | None = None,
    ) -> None:
        self._repository = repository
        # Accept older callers without requiring access to the proposal ledger.
        del proposal_repository
        self._scope_policy = scope_policy or ScopePolicy()

    def weekly(self) -> ReviewReport:
        return self._build("weekly")

    def monthly_close(self) -> ReviewReport:
        return self._build("monthly_close")

    def _build(self, review_type: Literal["weekly", "monthly_close"]) -> ReviewReport:
        snapshot = self._repository.load_snapshot(months=12)
        context = AnalysisContext.build(snapshot, self._scope_policy)
        if review_type == "weekly":
            period_end = snapshot.range_end
            period_start = period_end - timedelta(days=6)
        else:
            period_end = snapshot.range_end.replace(day=1) - timedelta(days=1)
            period_start = period_end.replace(day=1)
        covered = snapshot.range_start <= period_start and period_end <= snapshot.range_end
        period = context.period(period_start, period_end)
        cash_flow = period.savings_rate(covered=covered)
        warnings = context.warnings
        budget = BudgetService.from_context(context)
        observations = (
            ReviewObservation(
                code="period_income",
                label="Period recognized income",
                value=f"{period.income:.2f}" if covered else None,
                status="provisional" if covered else "unknown",
                detail="Posted income excludes transfers.",
            ),
            ReviewObservation(
                code="period_consumption",
                label="Period recognized consumption",
                value=f"{period.consumption:.2f}" if covered else None,
                status="provisional" if covered else "unknown",
                detail="Posted expense credits reduce period consumption.",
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
                detail=f"Based on {snapshot.range_start} to {snapshot.range_end}.",
            ),
        )
        actions: list[ReviewAction] = []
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
                    rationale="Negative income entries require classification review.",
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
            review_type=review_type,
            as_of=snapshot.sync_status.finished_at or snapshot.sync_status.snapshot_at,
            range_start=period_start,
            range_end=period_end,
            formula_version=BASELINE_FORMULA_VERSION,
            account_scope_policy_version=ACCOUNT_SCOPE_POLICY_VERSION,
            scope_review_required=True,
            scope_overrides_active=self._scope_policy.has_overrides,
            account_scope=context.scope.account_items,
            status=status,
            reason_code=(
                "account_scope_review_required"
                if status == "provisional"
                else cash_flow.reason_code or "metric_unknown"
            ),
            observations=observations,
            actions=tuple(actions[:3]),
            data_quality=warnings,
        )
