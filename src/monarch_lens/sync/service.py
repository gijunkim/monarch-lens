"""Atomic orchestration for the initial encrypted Monarch history sync."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Protocol

from monarch_lens.auth.errors import AuthenticationRequiredError
from monarch_lens.monarch.errors import (
    AdapterTimeoutError,
    AdapterUpstreamError,
    UpstreamSchemaError,
)
from monarch_lens.monarch.normalize import is_investment_account
from monarch_lens.monarch.sync_adapter import (
    AccountSnapshot,
    CategorySnapshot,
    HoldingSnapshot,
    SyncAccountRecord,
    SyncCategoryRecord,
    SyncHoldingRecord,
    SyncTransactionRecord,
    TransactionPage,
)
from monarch_lens.storage.errors import StorageError
from monarch_lens.storage.repository import (
    DataQualityIssue,
    RunKind,
    SyncAlreadyRunningError,
    SyncEntityCounts,
    SyncRunStatus,
)
from monarch_lens.sync.pagination import (
    PaginationConsistencyError,
    SyncBounds,
    TransactionWindow,
    fetch_verified_transaction_window,
    rolling_calendar_range,
)


class HistoricalSyncError(RuntimeError):
    """A sanitized failure from one complete synchronization attempt."""

    def __init__(self, failure_code: str) -> None:
        self.failure_code = failure_code
        super().__init__(f"Historical synchronization failed safely ({failure_code}).")


@dataclass(frozen=True, slots=True)
class HistoricalSyncConfig:
    """Fixed, reviewable limits for the initial history pull."""

    months: int = 24
    bounds: SyncBounds = field(default_factory=SyncBounds)
    stale_run_after: timedelta = field(
        default_factory=lambda: timedelta(minutes=45),
    )
    max_duration: timedelta = field(
        default_factory=lambda: timedelta(minutes=30),
    )

    def __post_init__(self) -> None:
        if (
            isinstance(self.months, bool)
            or not isinstance(self.months, int)
            or not 1 <= self.months <= 24
        ):
            raise ValueError("months must be an integer from 1 through 24.")
        if not isinstance(self.stale_run_after, timedelta) or not (
            timedelta(minutes=1) <= self.stale_run_after <= timedelta(hours=24)
        ):
            raise ValueError("stale_run_after must be from one minute through 24 hours.")
        if not isinstance(self.max_duration, timedelta) or not (
            timedelta(minutes=1) <= self.max_duration <= timedelta(hours=2)
        ):
            raise ValueError("max_duration must be from one minute through two hours.")
        if self.stale_run_after < self.max_duration + timedelta(minutes=5):
            raise ValueError("stale_run_after must exceed max_duration by at least five minutes.")


class HistoricalSyncAdapter(Protocol):
    async def get_account_snapshot(self) -> AccountSnapshot: ...

    async def get_category_snapshot(self) -> CategorySnapshot: ...

    async def get_holding_snapshot(self, *, account_id: str) -> HoldingSnapshot: ...

    async def get_transaction_page(
        self,
        *,
        start_date: date,
        end_date: date,
        offset: int,
        limit: int,
    ) -> TransactionPage: ...


class HistoricalSyncRepository(Protocol):
    def recover_interrupted_runs(
        self,
        *,
        stale_before: datetime | None = None,
    ) -> int: ...

    def begin_run(
        self,
        *,
        kind: RunKind,
        range_start: date,
        range_end: date,
        snapshot_at: datetime,
        retry_of_run_id: str | None = None,
    ) -> SyncRunStatus: ...

    def heartbeat(
        self,
        run_id: str,
        *,
        counts: Sequence[SyncEntityCounts] = (),
    ) -> None: ...

    def publish(
        self,
        run_id: str,
        *,
        accounts: Sequence[SyncAccountRecord],
        categories: Sequence[SyncCategoryRecord],
        holdings: Sequence[SyncHoldingRecord],
        transactions: Sequence[SyncTransactionRecord],
        reconciliation: Sequence[SyncEntityCounts],
        issues: Sequence[DataQualityIssue] = (),
    ) -> SyncRunStatus: ...

    def mark_failed(
        self,
        run_id: str,
        *,
        failure_code: str,
    ) -> SyncRunStatus: ...


class _SourceRecord(Protocol):
    @property
    def id(self) -> str: ...


def _unique_records[Record: _SourceRecord](
    records: Sequence[Record],
    *,
    entity_name: str,
) -> tuple[Record, ...]:
    unique: dict[str, Record] = {}
    for record in records:
        if record.id in unique:
            raise PaginationConsistencyError(
                f"{entity_name} inventory contained a duplicate identifier."
            )
        unique[record.id] = record
    return tuple(unique.values())


def _snapshot_timestamp() -> datetime:
    return datetime.now(UTC)


async def _within_deadline[Result](
    awaitable: Awaitable[Result],
    *,
    deadline: float,
) -> Result:
    remaining = deadline - asyncio.get_running_loop().time()
    return await asyncio.wait_for(awaitable, timeout=max(0.0, remaining))


def _failure_code(exc: Exception) -> str:
    if isinstance(exc, AuthenticationRequiredError):
        return "authentication_required"
    if isinstance(exc, PaginationConsistencyError):
        return "reconciliation_failed"
    if isinstance(exc, AdapterTimeoutError):
        return "upstream_timeout"
    if isinstance(exc, TimeoutError):
        return "sync_deadline_exceeded"
    if isinstance(exc, UpstreamSchemaError):
        return "upstream_schema_changed"
    if isinstance(exc, AdapterUpstreamError):
        return "upstream_unavailable"
    if isinstance(exc, SyncAlreadyRunningError):
        return "sync_already_running"
    if isinstance(exc, StorageError):
        return "storage_unavailable"
    return "internal_error"


def _quality_issues(
    *,
    categories: Sequence[SyncCategoryRecord],
    transactions: Sequence[SyncTransactionRecord],
    scope: TransactionWindow,
) -> tuple[DataQualityIssue, ...]:
    issues: list[DataQualityIssue] = []

    for category in categories:
        if category.group_id is None:
            issues.append(
                DataQualityIssue(
                    issue_code="category_missing_group",
                    severity="info",
                    entity_kind="category",
                    source_id=category.id,
                    scope_start=scope.start_date,
                    scope_end=scope.end_date,
                )
            )

    for transaction in transactions:
        if transaction.category_id is None:
            issues.append(
                DataQualityIssue(
                    issue_code="transaction_missing_category",
                    severity="warning",
                    entity_kind="transaction",
                    source_id=transaction.id,
                    scope_start=scope.start_date,
                    scope_end=scope.end_date,
                )
            )
    return tuple(issues)


async def synchronize_history(
    *,
    adapter: HistoricalSyncAdapter,
    repository: HistoricalSyncRepository,
    end_date: date | None = None,
    config: HistoricalSyncConfig | None = None,
) -> SyncRunStatus:
    """Fetch, verify, and atomically publish a bounded calendar history."""

    configured = config or HistoricalSyncConfig()
    scope = rolling_calendar_range(
        end_date=end_date or date.today(),
        months=configured.months,
    )
    snapshot_at = _snapshot_timestamp()

    run_id: str | None = None
    try:
        repository.recover_interrupted_runs(
            stale_before=snapshot_at - configured.stale_run_after,
        )
        started = repository.begin_run(
            kind="full",
            range_start=scope.start_date,
            range_end=scope.end_date,
            snapshot_at=snapshot_at,
        )
        run_id = started.run_id
        deadline = asyncio.get_running_loop().time() + configured.max_duration.total_seconds()

        account_snapshot = await _within_deadline(
            adapter.get_account_snapshot(),
            deadline=deadline,
        )
        accounts = _unique_records(
            account_snapshot.items,
            entity_name="Account",
        )
        account_counts = SyncEntityCounts(
            entity_kind="account",
            reported_count=account_snapshot.count,
            fetched_count=len(account_snapshot.items),
            unique_count=len(accounts),
            page_count=1,
            reconciled=(len(accounts) == len(account_snapshot.items) == account_snapshot.count),
        )
        if not account_counts.reconciled:
            raise PaginationConsistencyError("Account inventory did not reconcile.")
        repository.heartbeat(run_id, counts=(account_counts,))

        holdings_by_id: dict[str, SyncHoldingRecord] = {}
        holding_reported_count = 0
        holding_page_count = 0
        for account in sorted(accounts, key=lambda item: item.id):
            if not account.is_active:
                continue
            if account.holdings_count == 0:
                continue
            if account.holdings_count is None and not is_investment_account(
                account.type_name, account.type_display
            ):
                continue
            holding_snapshot = await _within_deadline(
                adapter.get_holding_snapshot(account_id=account.id),
                deadline=deadline,
            )
            holding_page_count += 1
            expected_count = (
                account.holdings_count
                if account.holdings_count is not None
                else holding_snapshot.count
            )
            if holding_snapshot.count != expected_count:
                raise PaginationConsistencyError(
                    "A holdings inventory did not match its account-reported count."
                )
            holding_reported_count += expected_count
            for holding in holding_snapshot.items:
                if holding.id in holdings_by_id:
                    raise PaginationConsistencyError(
                        "A holding appeared in more than one investment account."
                    )
                if holding.account_id != account.id:
                    raise PaginationConsistencyError(
                        "A holding was attributed to an unexpected investment account."
                    )
                holdings_by_id[holding.id] = holding
            if holding_snapshot.count != len(holding_snapshot.items):
                raise PaginationConsistencyError("A holdings inventory did not reconcile.")

            progress_counts = SyncEntityCounts(
                entity_kind="holding",
                reported_count=holding_reported_count,
                fetched_count=len(holdings_by_id),
                unique_count=len(holdings_by_id),
                page_count=holding_page_count,
                reconciled=len(holdings_by_id) == holding_reported_count,
            )
            repository.heartbeat(run_id, counts=(account_counts, progress_counts))

        holdings = tuple(holdings_by_id.values())
        holding_counts = SyncEntityCounts(
            entity_kind="holding",
            reported_count=holding_reported_count,
            fetched_count=len(holdings),
            unique_count=len(holdings),
            page_count=holding_page_count,
            reconciled=len(holdings) == holding_reported_count,
        )
        repository.heartbeat(run_id, counts=(account_counts, holding_counts))

        category_snapshot = await _within_deadline(
            adapter.get_category_snapshot(),
            deadline=deadline,
        )
        categories = _unique_records(
            category_snapshot.items,
            entity_name="Category",
        )
        category_counts = SyncEntityCounts(
            entity_kind="category",
            reported_count=category_snapshot.count,
            fetched_count=len(category_snapshot.items),
            unique_count=len(categories),
            page_count=1,
            reconciled=(len(categories) == len(category_snapshot.items) == category_snapshot.count),
        )
        if not category_counts.reconciled:
            raise PaginationConsistencyError("Category inventory did not reconcile.")
        repository.heartbeat(
            run_id,
            counts=(account_counts, holding_counts, category_counts),
        )

        def transaction_counts(size: int, pages: int) -> SyncEntityCounts:
            return SyncEntityCounts(
                entity_kind="transaction",
                reported_count=size,
                fetched_count=size,
                unique_count=size,
                page_count=pages,
                reconciled=True,
            )

        def progress(size: int, pages: int) -> None:
            repository.heartbeat(
                started.run_id,
                counts=(
                    account_counts,
                    holding_counts,
                    category_counts,
                    transaction_counts(size, pages),
                ),
            )

        verified = await _within_deadline(
            fetch_verified_transaction_window(
                adapter, scope, bounds=configured.bounds, progress=progress
            ),
            deadline=deadline,
        )
        transactions = verified.items
        final_counts = transaction_counts(verified.reported_count, verified.page_count)

        issues = _quality_issues(
            categories=categories,
            transactions=transactions,
            scope=scope,
        )
        return repository.publish(
            run_id,
            accounts=accounts,
            categories=categories,
            holdings=holdings,
            transactions=transactions,
            reconciliation=(
                account_counts,
                holding_counts,
                category_counts,
                final_counts,
            ),
            issues=issues,
        )
    except Exception as exc:
        code = _failure_code(exc)
        if run_id is not None:
            try:
                repository.mark_failed(run_id, failure_code=code)
            except Exception:
                code = "storage_unavailable"
        raise HistoricalSyncError(code) from None
