"""Tests for atomic historical synchronization orchestration."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest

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
from monarch_lens.storage.database import EncryptedDatabase
from monarch_lens.storage.errors import StorageError
from monarch_lens.storage.repository import (
    DataQualityIssue,
    RunKind,
    RunState,
    StorageRepository,
    SyncEntityCounts,
    SyncRunStatus,
)
from monarch_lens.sync.pagination import SyncBounds
from monarch_lens.sync.service import (
    HistoricalSyncConfig,
    HistoricalSyncError,
    synchronize_history,
)


def _account() -> SyncAccountRecord:
    return SyncAccountRecord(
        id="account-1",
        name="Checking",
        type_name="depository",
        type_display="Depository",
        subtype_name="checking",
        subtype_display="Checking",
        institution_name="Example Bank",
        current_balance="100.00",
        display_balance="100.00",
        is_asset=True,
        is_hidden=False,
        hide_from_list=False,
        hide_transactions_from_reports=False,
        include_in_net_worth=True,
        include_balance_in_net_worth=True,
        is_manual=False,
        is_active=True,
        deactivated_at=None,
        created_at="2024-01-01T00:00:00Z",
        updated_at="2026-07-01T00:00:00Z",
        display_last_updated_at="2026-07-01T00:00:00Z",
    )


def _category() -> SyncCategoryRecord:
    return SyncCategoryRecord(
        id="category-1",
        name="Groceries",
        order=1,
        system_category=None,
        is_system_category=False,
        is_disabled=False,
        group_id="group-1",
        group_name="Living",
        group_type="expense",
        created_at="2024-01-01T00:00:00Z",
        updated_at="2026-07-01T00:00:00Z",
    )


def _transaction(
    *,
    account_id: str = "account-1",
    category_id: str | None = "category-1",
) -> SyncTransactionRecord:
    return SyncTransactionRecord(
        id="transaction-1",
        date="2026-07-10",
        amount="-42.10",
        account_id=account_id,
        account_name="Checking",
        merchant_id="merchant-1",
        merchant_name="Market",
        statement_name="MARKET",
        category_id=category_id,
        category_name="Groceries" if category_id is not None else None,
        is_pending=False,
        is_recurring=False,
        is_split_transaction=False,
        hide_from_reports=False,
        needs_review=False,
        review_status=None,
        created_at="2026-07-10T00:00:00Z",
        updated_at="2026-07-10T00:00:00Z",
        tags=(),
    )


def _holding() -> SyncHoldingRecord:
    return SyncHoldingRecord(
        id="holding-1",
        account_id="account-1",
        security_id="security-1",
        name="Synthetic Index Fund",
        ticker="SIF",
        security_type="mutual_fund",
        security_type_display="Mutual Fund",
        quantity="10.00",
        basis="900.00",
        total_value="1000.00",
        current_price="100.00",
        price_updated_at="2026-07-26T12:00:00Z",
        one_day_change_dollars="5.00",
        one_day_change_percent="0.50",
        is_manual=False,
        last_synced_at="2026-07-26T12:00:00Z",
    )


def _run_status(
    *,
    status: RunState = "fetching",
    failure_code: str | None = None,
) -> SyncRunStatus:
    return SyncRunStatus(
        run_id="run-1",
        kind="full",
        status=status,
        range_start=date(2026, 7, 1),
        range_end=date(2026, 7, 26),
        snapshot_at=datetime(2026, 7, 26, 12, tzinfo=UTC),
        started_at=datetime(2026, 7, 26, 12, tzinfo=UTC),
        heartbeat_at=datetime(2026, 7, 26, 12, tzinfo=UTC),
        finished_at=(datetime(2026, 7, 26, 12, 1, tzinfo=UTC) if status == "succeeded" else None),
        failure_code=failure_code,
        retry_of_run_id=None,
        counts=(),
    )


class FakeAdapter:
    def __init__(
        self,
        transaction: SyncTransactionRecord | None = None,
        *,
        account: SyncAccountRecord | None = None,
        holdings: tuple[SyncHoldingRecord, ...] = (),
    ) -> None:
        self.account_snapshot = AccountSnapshot(items=(account or _account(),), count=1)
        self.category_snapshot = CategorySnapshot(items=(_category(),), count=1)
        self.transaction = transaction or _transaction()
        self.holdings = holdings
        self.holding_calls: list[str] = []
        self.page_calls = 0

    async def get_account_snapshot(self) -> AccountSnapshot:
        return self.account_snapshot

    async def get_category_snapshot(self) -> CategorySnapshot:
        return self.category_snapshot

    async def get_holding_snapshot(self, *, account_id: str) -> HoldingSnapshot:
        self.holding_calls.append(account_id)
        return HoldingSnapshot(items=self.holdings, count=len(self.holdings))

    async def get_transaction_page(
        self,
        *,
        start_date: date,
        end_date: date,
        offset: int,
        limit: int,
    ) -> TransactionPage:
        del start_date, end_date
        self.page_calls += 1
        items = (self.transaction,) if offset == 0 else ()
        return TransactionPage(
            items=items,
            offset=offset,
            requested_limit=limit,
            returned_count=len(items),
            total_count=1,
            next_offset=offset + len(items),
        )


class FakeRepository:
    def __init__(self) -> None:
        self.heartbeats: list[tuple[SyncEntityCounts, ...]] = []
        self.published: dict[str, Any] | None = None
        self.failed_code: str | None = None

    def recover_interrupted_runs(self, *, stale_before: Any = None) -> int:
        del stale_before
        return 0

    def begin_run(
        self,
        *,
        kind: RunKind,
        range_start: date,
        range_end: date,
        snapshot_at: datetime,
        retry_of_run_id: str | None = None,
    ) -> SyncRunStatus:
        del kind, range_start, range_end, snapshot_at, retry_of_run_id
        return _run_status()

    def heartbeat(
        self,
        run_id: str,
        *,
        counts: Sequence[SyncEntityCounts] = (),
    ) -> None:
        assert run_id == "run-1"
        self.heartbeats.append(tuple(counts))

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
    ) -> SyncRunStatus:
        self.published = {
            "run_id": run_id,
            "accounts": tuple(accounts),
            "categories": tuple(categories),
            "holdings": tuple(holdings),
            "transactions": tuple(transactions),
            "reconciliation": tuple(reconciliation),
            "issues": tuple(issues),
        }
        return replace(_run_status(status="succeeded"), counts=tuple(reconciliation))

    def mark_failed(self, run_id: str, *, failure_code: str) -> SyncRunStatus:
        assert run_id == "run-1"
        self.failed_code = failure_code
        return replace(
            _run_status(),
            status="failed",
            finished_at=datetime(2026, 7, 26, 12, 1, tzinfo=UTC),
            failure_code=failure_code,
        )


@pytest.mark.asyncio
async def test_sync_reconciles_and_publishes_only_complete_records() -> None:
    adapter = FakeAdapter()
    repository = FakeRepository()

    result = await synchronize_history(
        adapter=adapter,
        repository=repository,
        end_date=date(2026, 7, 26),
        config=HistoricalSyncConfig(months=1),
    )

    assert result.status == "succeeded"
    assert adapter.page_calls == 2
    assert repository.failed_code is None
    assert repository.published is not None
    assert len(repository.published["accounts"]) == 1
    assert len(repository.published["categories"]) == 1
    assert len(repository.published["holdings"]) == 0
    assert len(repository.published["transactions"]) == 1
    assert adapter.holding_calls == []
    assert all(count.reconciled for count in result.counts)


@pytest.mark.asyncio
async def test_sync_fetches_and_reconciles_active_investment_holdings() -> None:
    investment_account = replace(
        _account(),
        type_name="brokerage",
        type_display="Investments",
        subtype_name="brokerage",
        subtype_display="Brokerage",
        holdings_count=1,
    )
    holding = _holding()
    adapter = FakeAdapter(account=investment_account, holdings=(holding,))
    repository = FakeRepository()

    result = await synchronize_history(
        adapter=adapter,
        repository=repository,
        end_date=date(2026, 7, 26),
        config=HistoricalSyncConfig(months=1),
    )

    assert adapter.holding_calls == ["account-1"]
    assert repository.published is not None
    assert repository.published["holdings"] == (holding,)
    holding_count = next(count for count in result.counts if count.entity_kind == "holding")
    assert holding_count.reported_count == 1
    assert holding_count.unique_count == 1
    assert holding_count.reconciled is True


@pytest.mark.asyncio
async def test_sync_rejects_holdings_count_mismatch_without_publication() -> None:
    investment_account = replace(
        _account(),
        type_name="brokerage",
        type_display="Investments",
        holdings_count=2,
    )
    adapter = FakeAdapter(account=investment_account, holdings=(_holding(),))
    repository = FakeRepository()

    with pytest.raises(HistoricalSyncError) as caught:
        await synchronize_history(
            adapter=adapter,
            repository=repository,
            end_date=date(2026, 7, 26),
            config=HistoricalSyncConfig(months=1),
        )

    assert caught.value.failure_code == "reconciliation_failed"
    assert repository.failed_code == "reconciliation_failed"
    assert repository.published is None


@pytest.mark.asyncio
async def test_sync_uses_positive_holdings_count_when_account_type_is_unrecognized() -> None:
    account = replace(
        _account(),
        type_name="other",
        type_display="Other",
        holdings_count=1,
    )
    holding = _holding()
    adapter = FakeAdapter(account=account, holdings=(holding,))
    repository = FakeRepository()

    await synchronize_history(
        adapter=adapter,
        repository=repository,
        end_date=date(2026, 7, 26),
        config=HistoricalSyncConfig(months=1),
    )

    assert adapter.holding_calls == ["account-1"]
    assert repository.published is not None
    assert repository.published["holdings"] == (holding,)


@pytest.mark.asyncio
async def test_sync_records_missing_category_without_dropping_transaction() -> None:
    adapter = FakeAdapter(
        _transaction(
            account_id="unknown-account",
            category_id=None,
        )
    )
    repository = FakeRepository()

    await synchronize_history(
        adapter=adapter,
        repository=repository,
        end_date=date(2026, 7, 26),
        config=HistoricalSyncConfig(months=1),
    )

    assert repository.published is not None
    issues = repository.published["issues"]
    assert {issue.issue_code for issue in issues} == {"transaction_missing_category"}
    assert len(repository.published["transactions"]) == 1


@pytest.mark.asyncio
async def test_unstable_window_fails_without_publication_and_sanitizes_error() -> None:
    class UnstableAdapter(FakeAdapter):
        async def get_transaction_page(
            self,
            *,
            start_date: date,
            end_date: date,
            offset: int,
            limit: int,
        ) -> TransactionPage:
            page = await super().get_transaction_page(
                start_date=start_date,
                end_date=end_date,
                offset=offset,
                limit=limit,
            )
            return replace(page, total_count=2)

    adapter = UnstableAdapter()
    repository = FakeRepository()

    with pytest.raises(HistoricalSyncError) as caught:
        await synchronize_history(
            adapter=adapter,
            repository=repository,
            end_date=date(2026, 7, 26),
            config=HistoricalSyncConfig(
                months=1,
                bounds=SyncBounds(),
            ),
        )

    assert caught.value.failure_code == "reconciliation_failed"
    assert caught.value.__cause__ is None
    assert repository.failed_code == "reconciliation_failed"
    assert repository.published is None


@pytest.mark.asyncio
async def test_pre_run_storage_failure_is_sanitized_without_marking_unknown_run() -> None:
    class FailingRepository(FakeRepository):
        def recover_interrupted_runs(self, *, stale_before: Any = None) -> int:
            del stale_before
            raise StorageError("reflected storage secret")

    repository = FailingRepository()
    with pytest.raises(HistoricalSyncError) as caught:
        await synchronize_history(
            adapter=FakeAdapter(),
            repository=repository,
            end_date=date(2026, 7, 26),
            config=HistoricalSyncConfig(months=1),
        )

    assert caught.value.failure_code == "storage_unavailable"
    assert "reflected storage secret" not in str(caught.value)
    assert repository.failed_code is None


@pytest.mark.asyncio
async def test_real_encrypted_repository_is_idempotent_across_identical_syncs(
    tmp_path: Path,
) -> None:
    class FixedKeyStore:
        @staticmethod
        def get_or_create_key() -> bytes:
            return b"k" * 32

        @staticmethod
        def load_existing_key() -> bytes:
            return b"k" * 32

    repository = StorageRepository(
        EncryptedDatabase(
            tmp_path / "money.db",
            key_store=FixedKeyStore(),
        )
    )
    first = await synchronize_history(
        adapter=FakeAdapter(),
        repository=repository,
        end_date=date(2026, 7, 26),
        config=HistoricalSyncConfig(months=1),
    )
    second = await synchronize_history(
        adapter=FakeAdapter(),
        repository=repository,
        end_date=date(2026, 7, 26),
        config=HistoricalSyncConfig(months=1),
    )

    first_counts = {count.entity_kind: count for count in first.counts}
    second_counts = {count.entity_kind: count for count in second.counts}
    assert first_counts["transaction"].inserted_count == 1
    assert second_counts["transaction"].inserted_count == 0
    assert second_counts["transaction"].updated_count == 0
    assert second_counts["transaction"].unchanged_count == 1
    assert second_counts["account"].unchanged_count == 1
    assert second_counts["category"].unchanged_count == 1
    assert repository.latest_successful_status() == second


@pytest.mark.asyncio
async def test_fresh_active_run_is_not_abandoned_by_concurrent_sync(
    tmp_path: Path,
) -> None:
    class FixedKeyStore:
        @staticmethod
        def get_or_create_key() -> bytes:
            return b"k" * 32

        @staticmethod
        def load_existing_key() -> bytes:
            return b"k" * 32

    repository = StorageRepository(
        EncryptedDatabase(
            tmp_path / "money.db",
            key_store=FixedKeyStore(),
        )
    )
    active = repository.begin_run(
        kind="full",
        range_start=date(2026, 7, 1),
        range_end=date(2026, 7, 26),
        snapshot_at=datetime.now(UTC),
    )

    with pytest.raises(HistoricalSyncError) as caught:
        await synchronize_history(
            adapter=FakeAdapter(),
            repository=repository,
            end_date=date(2026, 7, 26),
            config=HistoricalSyncConfig(months=1),
        )

    assert caught.value.failure_code == "sync_already_running"
    assert repository.latest_status() == active
    repository.mark_failed(active.run_id, failure_code="test_cleanup")
