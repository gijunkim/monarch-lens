"""Lazy local services. Never cache financial snapshots or scope policy across calls."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from functools import cached_property
from pathlib import Path

from monarch_lens.analytics import AnalyticsRepository, AnalyticsService
from monarch_lens.analytics.context import ClassifiedTransaction
from monarch_lens.analytics.contracts import MAX_BASELINE_MONTHS
from monarch_lens.analytics.policy import ScopePolicy, load_scope_policy
from monarch_lens.analytics.repository import AnalyticsDataError
from monarch_lens.brief.personal import benefits, goals
from monarch_lens.brief.service import BriefPage, build_page
from monarch_lens.budgeting import BudgetService
from monarch_lens.investments import InvestmentService
from monarch_lens.monarch.client import create_authenticated_sync_adapter
from monarch_lens.policies import load_policy
from monarch_lens.policies.models import BriefPolicy, CardBenefitsPolicy, GoalsPolicy
from monarch_lens.proposals import ProposalRecord, ProposalRepository
from monarch_lens.reports import ReviewService
from monarch_lens.storage import EncryptedDatabase, StorageRepository, SyncRunStatus
from monarch_lens.storage.keychain import DEFAULT_DATABASE_RELATIVE_PATH
from monarch_lens.sync import HistoricalSyncConfig, synchronize_history


def _proposal_payload(record: ProposalRecord) -> dict[str, object]:
    payload = dict(record.payload)
    payload.update(
        {
            "proposal_id": record.proposal_id,
            "proposal_kind": record.proposal_kind,
            "proposal_state": record.state,
            "created_at": record.created_at.isoformat(),
            "expires_at": record.expires_at.isoformat(),
            "evidence_range_start": record.evidence_range_start,
            "evidence_range_end": record.evidence_range_end,
            "method_version": record.method_version,
        }
    )
    return payload


class AppContext:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path if path is not None else Path.cwd() / DEFAULT_DATABASE_RELATIVE_PATH

    @cached_property
    def database(self) -> EncryptedDatabase:
        # connection() validates the key, migrations and schema on first use.
        return EncryptedDatabase(self.path)

    @cached_property
    def storage(self) -> StorageRepository:
        return StorageRepository(self.database)

    @cached_property
    def proposals(self) -> ProposalRepository:
        return ProposalRepository(self.database)

    @property
    def policy(self) -> ScopePolicy:
        return load_scope_policy(self.path.parent / "scope_policy.json")

    @property
    def source(self) -> AnalyticsRepository:
        if not self.path.exists():
            raise AnalyticsDataError("Analysis requires a successful encrypted sync.")
        return AnalyticsRepository(self.database)

    @property
    def analytics(self) -> AnalyticsService:
        return AnalyticsService(self.source, scope_policy=self.policy)

    @property
    def reviews(self) -> ReviewService:
        return ReviewService(self.source, scope_policy=self.policy)

    async def sync(self, months: int) -> SyncRunStatus:
        return await synchronize_history(
            adapter=create_authenticated_sync_adapter(),
            repository=self.storage,
            config=HistoricalSyncConfig(months=months),
        )

    def sync_status(self) -> tuple[SyncRunStatus | None, SyncRunStatus | None]:
        if not self.path.exists():
            return None, None
        with self.database.read_transaction() as connection:
            return self.storage.read_status(connection), self.storage.read_status(
                connection, status="succeeded"
            )

    def baseline(self, months: int) -> Mapping[str, object]:
        return self.analytics.baseline(months=months).to_payload()

    @property
    def policies(self) -> Path:
        return self.path.parent / "policies"

    def brief_page(self, month: str | None, policy_path: Path | None = None) -> BriefPage | None:
        policy = load_policy(policy_path or self.policies / "brief_policy.json", BriefPolicy)
        if policy is None:
            return None
        return build_page(self.source.load_snapshot(months=MAX_BASELINE_MONTHS), policy, month)

    def brief(self, month: str | None) -> Mapping[str, object]:
        page = self.brief_page(month)
        if page is None:
            return {"status": "unconfigured"}
        if not page.reconciled():
            raise AnalyticsDataError("Brief totals do not reconcile.")
        return page.report()

    def goals(self) -> Mapping[str, object]:
        policy = load_policy(self.policies / "goals.json", GoalsPolicy)
        return (
            goals(self.source.load_snapshot(months=MAX_BASELINE_MONTHS), policy)
            if policy
            else {"status": "unconfigured"}
        )

    def benefits(self) -> Mapping[str, object]:
        policy = load_policy(self.policies / "card_benefits.json", CardBenefitsPolicy)
        return (
            benefits(self.source.load_snapshot(months=MAX_BASELINE_MONTHS), policy)
            if policy
            else {"status": "unconfigured"}
        )

    def spending(self, months: int, limit: int, group_by: str = "category") -> Mapping[str, object]:

        policy = (
            load_policy(self.policies / "brief_policy.json", BriefPolicy)
            if group_by == "brief_bucket"
            else None
        )
        if group_by == "brief_bucket" and policy is None:
            return {"status": "unconfigured"}

        def group(item: ClassifiedTransaction, account: str) -> str | None:
            if policy:
                bucket = policy.bucket(item.source.category, account)
                return bucket.key if bucket else None
            return item.source.merchant or "Unknown"

        result = self.analytics.spending_details(
            months=months, limit=limit, group=None if group_by == "category" else group
        ).to_payload()
        return {**result, "group_by": group_by}

    def subscriptions(self, months: int, limit: int) -> Mapping[str, object]:
        return self.analytics.subscription_review(months=months, limit=limit).to_payload()

    def metric(self, metric: str, months: int) -> Mapping[str, object]:
        return self.analytics.metric_details(metric=metric, months=months)

    def investments(self, months: int) -> Mapping[str, object]:
        return (
            InvestmentService(self.source, scope_policy=self.policy)
            .snapshot(months=months)
            .to_payload()
        )

    def weekly(self) -> Mapping[str, object]:
        return self.reviews.weekly().to_payload()

    def monthly_close(self) -> Mapping[str, object]:
        return self.reviews.monthly_close().to_payload()

    def budget(self, months: int) -> Mapping[str, object]:
        report, _ = BudgetService(self.source, self.proposals, scope_policy=self.policy).prepare(
            months=months
        )
        return report.to_payload()

    def list_proposals(self, limit: int) -> Sequence[Mapping[str, object]]:
        if not self.path.exists():
            return ()
        return tuple(_proposal_payload(record) for record in self.proposals.list(limit=limit))

    def get_proposal(self, proposal_id: str) -> Mapping[str, object] | None:
        if not self.path.exists():
            return None
        record = self.proposals.get(proposal_id)
        return _proposal_payload(record) if record is not None else None
