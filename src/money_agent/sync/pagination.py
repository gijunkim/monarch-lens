"""Bounded, restartable verification for Monarch's offset pagination."""

from __future__ import annotations

import hashlib
import json
from calendar import monthrange
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Protocol

from money_agent.monarch.errors import PaginationInstabilityError
from money_agent.monarch.sync_adapter import SyncTransactionRecord, TransactionPage


class PaginationConsistencyError(RuntimeError):
    """The upstream window could not be reconciled without ambiguity."""


@dataclass(frozen=True, slots=True)
class SyncBounds:
    """Hard resource and retry bounds for historical synchronization."""

    page_size: int = 100
    max_pages_per_window: int = 20
    max_records_per_window: int = 2_000
    max_attempts_per_window: int = 2

    def __post_init__(self) -> None:
        if isinstance(self.page_size, bool) or not isinstance(self.page_size, int):
            raise ValueError("page_size must be from 1 through 100.")
        if not 1 <= self.page_size <= 100:
            raise ValueError("page_size must be from 1 through 100.")
        if isinstance(self.max_pages_per_window, bool) or not isinstance(
            self.max_pages_per_window,
            int,
        ):
            raise ValueError("max_pages_per_window must be from 1 through 100.")
        if not 1 <= self.max_pages_per_window <= 100:
            raise ValueError("max_pages_per_window must be from 1 through 100.")
        if isinstance(self.max_records_per_window, bool) or not isinstance(
            self.max_records_per_window,
            int,
        ):
            raise ValueError("max_records_per_window must be from 1 through 10,000.")
        if not 1 <= self.max_records_per_window <= 10_000:
            raise ValueError("max_records_per_window must be from 1 through 10,000.")
        if isinstance(self.max_attempts_per_window, bool) or not isinstance(
            self.max_attempts_per_window,
            int,
        ):
            raise ValueError("max_attempts_per_window must be one or two.")
        if not 1 <= self.max_attempts_per_window <= 2:
            raise ValueError("max_attempts_per_window must be one or two.")


@dataclass(frozen=True, slots=True)
class TransactionWindow:
    """One inclusive, non-overlapping calendar-month slice."""

    start_date: date
    end_date: date

    def __post_init__(self) -> None:
        if (
            isinstance(self.start_date, datetime)
            or not isinstance(self.start_date, date)
            or isinstance(self.end_date, datetime)
            or not isinstance(self.end_date, date)
        ):
            raise ValueError("Transaction windows require calendar dates.")
        if self.start_date > self.end_date:
            raise ValueError("Transaction window start must not follow its end.")


@dataclass(frozen=True, slots=True)
class VerifiedTransactionWindow:
    """A fully fetched transaction window whose count and first page are stable."""

    window: TransactionWindow
    items: tuple[SyncTransactionRecord, ...]
    reported_count: int
    page_count: int
    attempt_count: int


class TransactionPageAdapter(Protocol):
    """Narrow adapter shape needed by the pagination verifier."""

    async def get_transaction_page(
        self,
        *,
        start_date: date,
        end_date: date,
        offset: int,
        limit: int,
    ) -> TransactionPage: ...


def _json_default(value: object) -> str:
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return format(value, "f")
    raise TypeError(f"Unsupported normalized value: {type(value).__name__}")


def _shift_month(first_of_month: date, delta: int) -> date:
    month_index = first_of_month.year * 12 + first_of_month.month - 1 + delta
    year, zero_based_month = divmod(month_index, 12)
    return date(year, zero_based_month + 1, 1)


def rolling_calendar_range(*, end_date: date, months: int = 24) -> TransactionWindow:
    """Return the current partial month plus the preceding calendar months."""

    if isinstance(end_date, datetime) or not isinstance(end_date, date):
        raise ValueError("end_date must be a calendar date.")
    if isinstance(months, bool) or not isinstance(months, int) or not 1 <= months <= 24:
        raise ValueError("months must be an integer from 1 through 24.")
    first_of_end_month = end_date.replace(day=1)
    return TransactionWindow(
        start_date=_shift_month(first_of_end_month, -(months - 1)),
        end_date=end_date,
    )


def calendar_month_windows(
    start_date: date,
    end_date: date,
) -> tuple[TransactionWindow, ...]:
    """Partition an inclusive range into adjacent calendar-month windows."""

    if (
        isinstance(start_date, datetime)
        or not isinstance(start_date, date)
        or isinstance(end_date, datetime)
        or not isinstance(end_date, date)
    ):
        raise ValueError("start_date and end_date must be calendar dates.")
    if start_date > end_date:
        raise ValueError("start_date must not follow end_date.")

    windows: list[TransactionWindow] = []
    window_start = start_date
    while window_start <= end_date:
        last_day = monthrange(window_start.year, window_start.month)[1]
        window_end = min(
            end_date,
            date(window_start.year, window_start.month, last_day),
        )
        windows.append(TransactionWindow(window_start, window_end))
        window_start = window_end + timedelta(days=1)
    return tuple(windows)


def _page_fingerprint(
    records: Sequence[SyncTransactionRecord],
) -> bytes:
    normalized = [asdict(record) for record in sorted(records, key=lambda item: item.id)]
    encoded = json.dumps(
        normalized,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=_json_default,
    ).encode()
    return hashlib.sha256(b"money-agent/page/v1\0" + encoded).digest()


async def _fetch_transaction_window_once(
    adapter: TransactionPageAdapter,
    window: TransactionWindow,
    bounds: SyncBounds,
) -> tuple[tuple[SyncTransactionRecord, ...], int, int]:
    items: list[SyncTransactionRecord] = []
    seen_ids: set[str] = set()
    expected_total: int | None = None
    offset = 0
    page_count = 0

    while True:
        if page_count >= bounds.max_pages_per_window:
            raise PaginationConsistencyError("Transaction page limit was exceeded.")

        page = await adapter.get_transaction_page(
            start_date=window.start_date,
            end_date=window.end_date,
            offset=offset,
            limit=bounds.page_size,
        )
        page_count += 1

        if page.offset != offset or page.requested_limit != bounds.page_size:
            raise PaginationConsistencyError("Transaction page metadata did not match the request.")
        if page.returned_count != len(page.items):
            raise PaginationConsistencyError("Transaction page count was inconsistent.")
        if page.returned_count > bounds.page_size:
            raise PaginationConsistencyError("Transaction page exceeded its requested limit.")

        if expected_total is None:
            expected_total = page.total_count
            if expected_total > bounds.max_records_per_window:
                raise PaginationConsistencyError("Transaction record limit was exceeded.")
        elif page.total_count != expected_total:
            raise PaginationConsistencyError("Transaction total changed during pagination.")

        if offset + page.returned_count > expected_total:
            raise PaginationConsistencyError("Transaction results exceeded the reported total.")
        calculated_next_offset = offset + page.returned_count
        next_offset_is_valid = page.next_offset == calculated_next_offset or (
            calculated_next_offset == expected_total and page.next_offset is None
        )
        if not next_offset_is_valid:
            raise PaginationConsistencyError("Transaction page did not make valid offset progress.")

        for record in page.items:
            transaction_day = date.fromisoformat(record.date)
            if not window.start_date <= transaction_day <= window.end_date:
                raise PaginationConsistencyError(
                    "A transaction fell outside its requested date window."
                )
            if record.id in seen_ids:
                raise PaginationConsistencyError(
                    "A transaction identifier was duplicated across pages."
                )
            seen_ids.add(record.id)
            items.append(record)

        if len(items) == expected_total:
            break
        if page.returned_count == 0:
            raise PaginationConsistencyError("Transaction pagination stopped before completion.")

        offset = calculated_next_offset

    if expected_total is None:
        raise PaginationConsistencyError("Transaction pagination produced no verifiable page.")
    if len(items) != expected_total or len(seen_ids) != expected_total:
        raise PaginationConsistencyError("Transaction count could not be reconciled.")

    return tuple(items), expected_total, page_count


async def fetch_verified_transaction_window(
    adapter: TransactionPageAdapter,
    window: TransactionWindow,
    *,
    bounds: SyncBounds | None = None,
) -> VerifiedTransactionWindow:
    """Refetch inconsistent windows and publish only a stable, complete result."""

    configured_bounds = bounds or SyncBounds()
    for attempt in range(1, configured_bounds.max_attempts_per_window + 1):
        try:
            items, total_count, page_count = await _fetch_transaction_window_once(
                adapter,
                window,
                configured_bounds,
            )
            (
                verification_items,
                verification_total,
                verification_page_count,
            ) = await _fetch_transaction_window_once(
                adapter,
                window,
                configured_bounds,
            )
            if verification_total != total_count or _page_fingerprint(
                verification_items
            ) != _page_fingerprint(items):
                raise PaginationConsistencyError("Transaction window changed before verification.")
            return VerifiedTransactionWindow(
                window=window,
                items=items,
                reported_count=total_count,
                page_count=page_count + verification_page_count,
                attempt_count=attempt,
            )
        except (PaginationConsistencyError, PaginationInstabilityError):
            if attempt == configured_bounds.max_attempts_per_window:
                raise PaginationConsistencyError(
                    "Transaction window remained unstable after bounded retries."
                ) from None

    raise AssertionError("unreachable")
