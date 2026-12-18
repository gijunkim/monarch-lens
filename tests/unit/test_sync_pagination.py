"""Tests for bounded monthly transaction synchronization."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime
from itertools import pairwise

import pytest

from monarch_lens.monarch.errors import PaginationInstabilityError
from monarch_lens.monarch.sync_adapter import SyncTransactionRecord, TransactionPage
from monarch_lens.sync.pagination import (
    PaginationConsistencyError,
    SyncBounds,
    TransactionWindow,
    calendar_month_windows,
    fetch_verified_transaction_window,
    rolling_calendar_range,
)


def _transaction(index: int) -> SyncTransactionRecord:
    return SyncTransactionRecord(
        id=f"transaction-{index}",
        date=date(2026, 7, min(index + 1, 28)).isoformat(),
        amount=str(index),
        account_id="account-1",
        account_name="Checking",
        merchant_id=None,
        merchant_name=f"Merchant {index}",
        statement_name=None,
        category_id="category-1",
        category_name="Groceries",
        is_pending=False,
        is_recurring=False,
        is_split_transaction=False,
        hide_from_reports=False,
        needs_review=False,
        review_status=None,
        created_at=None,
        updated_at=None,
        tags=(),
    )


class PagingAdapter:
    def __init__(
        self,
        records: tuple[SyncTransactionRecord, ...],
        *,
        server_page_size: int | None = None,
    ) -> None:
        self.records = records
        self.server_page_size = server_page_size
        self.calls: list[int] = []

    async def get_transaction_page(
        self,
        *,
        start_date: date,
        end_date: date,
        offset: int,
        limit: int,
    ) -> TransactionPage:
        del start_date, end_date
        self.calls.append(offset)
        effective_limit = min(limit, self.server_page_size or limit)
        items = self.records[offset : offset + effective_limit]
        return TransactionPage(
            items=items,
            offset=offset,
            requested_limit=limit,
            returned_count=len(items),
            total_count=len(self.records),
            next_offset=offset + len(items),
        )


def test_rolling_range_and_month_windows_cover_24_adjacent_months() -> None:
    history = rolling_calendar_range(end_date=date(2026, 7, 26))
    windows = calendar_month_windows(history.start_date, history.end_date)

    assert history == TransactionWindow(date(2024, 8, 1), date(2026, 7, 26))
    assert len(windows) == 24
    assert windows[0] == TransactionWindow(date(2024, 8, 1), date(2024, 8, 31))
    assert windows[-1] == TransactionWindow(date(2026, 7, 1), date(2026, 7, 26))
    assert all(
        left.end_date.toordinal() + 1 == right.start_date.toordinal()
        for left, right in pairwise(windows)
    )


def test_month_windows_handle_leap_year_boundaries() -> None:
    windows = calendar_month_windows(date(2024, 2, 10), date(2024, 3, 2))

    assert windows == (
        TransactionWindow(date(2024, 2, 10), date(2024, 2, 29)),
        TransactionWindow(date(2024, 3, 1), date(2024, 3, 2)),
    )


@pytest.mark.parametrize(
    "kwargs",
    [
        {"page_size": True},
        {"max_pages_per_window": True},
        {"max_records_per_window": True},
    ],
)
def test_sync_bounds_reject_booleans(kwargs: dict[str, bool]) -> None:
    with pytest.raises(ValueError):
        SyncBounds(**kwargs)  # type: ignore[arg-type]


def test_window_helpers_reject_datetimes() -> None:
    moment = datetime(2026, 7, 26, tzinfo=UTC)

    with pytest.raises(ValueError):
        TransactionWindow(moment, date(2026, 7, 26))  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        rolling_calendar_range(end_date=moment)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        calendar_month_windows(moment, date(2026, 7, 26))  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_fetch_uses_raw_page_progress_and_verifies_full_window() -> None:
    adapter = PagingAdapter(tuple(_transaction(index) for index in range(205)))

    result = await fetch_verified_transaction_window(
        adapter,
        TransactionWindow(date(2026, 7, 1), date(2026, 7, 31)),
    )

    assert len(result.items) == 205
    assert result.reported_count == 205
    assert result.page_count == 6
    assert adapter.calls == [0, 100, 200, 0, 100, 200]


@pytest.mark.asyncio
async def test_fetch_handles_server_page_clamping_without_skipping() -> None:
    adapter = PagingAdapter(
        tuple(_transaction(index) for index in range(125)),
        server_page_size=50,
    )

    result = await fetch_verified_transaction_window(
        adapter,
        TransactionWindow(date(2026, 7, 1), date(2026, 7, 31)),
    )

    assert len(result.items) == 125
    assert adapter.calls == [0, 50, 100, 0, 50, 100]


@pytest.mark.asyncio
async def test_changed_first_page_fails_closed() -> None:
    class ChangingAdapter(PagingAdapter):
        verification_reads = 0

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
            if offset == 0:
                self.verification_reads += 1
            if self.verification_reads == 2:
                changed = replace(page.items[0], merchant_name="Changed")
                return replace(page, items=(changed, *page.items[1:]))
            return page

    adapter = ChangingAdapter(tuple(_transaction(index) for index in range(2)))
    with pytest.raises(PaginationConsistencyError):
        await fetch_verified_transaction_window(
            adapter,
            TransactionWindow(date(2026, 7, 1), date(2026, 7, 31)),
        )
    assert adapter.calls == [0, 0]


@pytest.mark.asyncio
async def test_conflicting_duplicate_fails_immediately() -> None:
    class DuplicateAdapter(PagingAdapter):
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
            if offset == 2:
                duplicate = self.records[0]
                return replace(
                    page,
                    items=(duplicate,),
                    returned_count=1,
                    next_offset=3,
                )
            return page

    adapter = DuplicateAdapter(tuple(_transaction(index) for index in range(3)))
    with pytest.raises(PaginationConsistencyError):
        await fetch_verified_transaction_window(
            adapter,
            TransactionWindow(date(2026, 7, 1), date(2026, 7, 31)),
            bounds=SyncBounds(page_size=2),
        )

    assert adapter.calls == [0, 2]


@pytest.mark.asyncio
async def test_adapter_instability_fails_closed() -> None:
    class InitiallyUnstableAdapter(PagingAdapter):
        instability_raised = False

        async def get_transaction_page(
            self,
            *,
            start_date: date,
            end_date: date,
            offset: int,
            limit: int,
        ) -> TransactionPage:
            if not self.instability_raised:
                self.instability_raised = True
                self.calls.append(offset)
                raise PaginationInstabilityError("synthetic shifting offset page")
            return await super().get_transaction_page(
                start_date=start_date,
                end_date=end_date,
                offset=offset,
                limit=limit,
            )

    adapter = InitiallyUnstableAdapter((_transaction(0),))
    with pytest.raises(PaginationConsistencyError):
        await fetch_verified_transaction_window(
            adapter,
            TransactionWindow(date(2026, 7, 1), date(2026, 7, 31)),
        )
    assert adapter.calls == [0]


@pytest.mark.asyncio
@pytest.mark.parametrize("transaction_date", ["2026-06-30", "2026-08-01"])
async def test_out_of_window_transaction_is_rejected_immediately(
    transaction_date: str,
) -> None:
    transaction = replace(_transaction(0), date=transaction_date)
    adapter = PagingAdapter((transaction,))

    with pytest.raises(PaginationConsistencyError):
        await fetch_verified_transaction_window(
            adapter,
            TransactionWindow(date(2026, 7, 1), date(2026, 7, 31)),
        )

    assert adapter.calls == [0]


@pytest.mark.asyncio
async def test_tail_mutation_with_constant_total_fails_closed() -> None:
    class TailMutatingAdapter(PagingAdapter):
        tail_reads = 0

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
            if offset == 100:
                self.tail_reads += 1
                if self.tail_reads == 2:
                    changed = replace(page.items[0], merchant_name="Changed tail")
                    return replace(page, items=(changed,))
            return page

    adapter = TailMutatingAdapter(tuple(_transaction(index) for index in range(101)))
    with pytest.raises(PaginationConsistencyError):
        await fetch_verified_transaction_window(
            adapter,
            TransactionWindow(date(2026, 7, 1), date(2026, 7, 31)),
        )
    assert adapter.calls == [0, 100, 0, 100]


@pytest.mark.asyncio
async def test_equal_date_reordering_does_not_create_false_instability() -> None:
    class ReorderingAdapter(PagingAdapter):
        reads = 0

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
            self.reads += 1
            if self.reads == 2:
                return replace(page, items=tuple(reversed(page.items)))
            return page

    records = (
        replace(_transaction(0), date="2026-07-10"),
        replace(_transaction(1), date="2026-07-10"),
    )
    result = await fetch_verified_transaction_window(
        ReorderingAdapter(records),
        TransactionWindow(date(2026, 7, 1), date(2026, 7, 31)),
    )

    assert result.items == records


@pytest.mark.asyncio
async def test_two_complete_passes_include_empty_months() -> None:
    starts = []

    class Empty(PagingAdapter):
        async def get_transaction_page(
            self, *, start_date: date, end_date: date, offset: int, limit: int
        ) -> TransactionPage:
            starts.append(start_date.month)
            return await super().get_transaction_page(
                start_date=start_date, end_date=end_date, offset=offset, limit=limit
            )

    result = await fetch_verified_transaction_window(
        Empty(()), TransactionWindow(date(2026, 1, 1), date(2026, 3, 5))
    )
    assert starts == [1, 2, 3, 1, 2, 3]
    assert result.page_count == 6
