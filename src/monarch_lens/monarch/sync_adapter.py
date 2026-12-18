"""Internal, normalized Monarch read contracts for deterministic synchronization."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any, Protocol

from monarch_lens.monarch.errors import (
    AdapterValidationError,
    PaginationInstabilityError,
    UpstreamSchemaError,
)
from monarch_lens.monarch.normalize import (
    BoundedReader,
    money,
    nested_value,
    optional_id,
    required_id,
    response_list,
    response_mapping,
    safe_text,
    transaction_date,
)

MAX_TRANSACTION_PAGE_SIZE = 100
MAX_TRANSACTION_OFFSET = 1_000_000
MAX_SYNC_ACCOUNTS = 100
MAX_SYNC_CATEGORIES = 1_000
MAX_SYNC_HOLDINGS_PER_ACCOUNT = 500
MAX_DETAILS_PER_AGGREGATE_HOLDING = 50
MAX_INLINE_TAGS = 50
MAX_TIMESTAMP_LENGTH = 64


class _MonarchSyncClient(Protocol):
    async def get_accounts(self) -> dict[str, Any]:
        """Return the upstream account payload."""

    async def get_transaction_categories(self) -> dict[str, Any]:
        """Return the upstream transaction-category payload."""

    async def get_account_holdings(self, account_id: str) -> dict[str, Any]:
        """Return the upstream holdings payload for one account."""

    async def get_transactions(
        self,
        limit: int = 100,
        offset: int | None = 0,
        start_date: str | None = None,
        end_date: str | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Return one upstream transaction page."""


@dataclass(frozen=True, slots=True)
class SyncAccountRecord:
    id: str
    name: str | None
    type_name: str | None
    type_display: str | None
    subtype_name: str | None
    subtype_display: str | None
    institution_name: str | None
    current_balance: str | None
    display_balance: str | None
    is_asset: bool
    is_hidden: bool
    hide_from_list: bool
    hide_transactions_from_reports: bool
    include_in_net_worth: bool
    include_balance_in_net_worth: bool
    is_manual: bool
    is_active: bool
    deactivated_at: str | None
    created_at: str | None
    updated_at: str | None
    display_last_updated_at: str | None
    holdings_count: int | None = None


@dataclass(frozen=True, slots=True)
class SyncCategoryRecord:
    id: str
    name: str
    order: int | None
    system_category: str | None
    is_system_category: bool
    is_disabled: bool
    group_id: str | None
    group_name: str | None
    group_type: str | None
    created_at: str | None
    updated_at: str | None


@dataclass(frozen=True, slots=True)
class SyncTransactionTag:
    id: str
    name: str | None


@dataclass(frozen=True, slots=True)
class SyncTransactionRecord:
    id: str
    date: str
    amount: str
    account_id: str
    account_name: str | None
    merchant_id: str | None
    merchant_name: str | None
    statement_name: str | None
    category_id: str | None
    category_name: str | None
    is_pending: bool
    is_recurring: bool
    is_split_transaction: bool
    hide_from_reports: bool
    needs_review: bool
    review_status: str | None
    created_at: str | None
    updated_at: str | None
    tags: tuple[SyncTransactionTag, ...]


@dataclass(frozen=True, slots=True)
class SyncHoldingRecord:
    id: str
    account_id: str
    security_id: str | None
    name: str | None
    ticker: str | None
    security_type: str | None
    security_type_display: str | None
    quantity: str | None
    basis: str | None
    total_value: str | None
    current_price: str | None
    price_updated_at: str | None
    one_day_change_dollars: str | None
    one_day_change_percent: str | None
    is_manual: bool
    last_synced_at: str | None


@dataclass(frozen=True, slots=True)
class AccountSnapshot:
    items: tuple[SyncAccountRecord, ...]
    count: int


@dataclass(frozen=True, slots=True)
class CategorySnapshot:
    items: tuple[SyncCategoryRecord, ...]
    count: int


@dataclass(frozen=True, slots=True)
class HoldingSnapshot:
    items: tuple[SyncHoldingRecord, ...]
    count: int


@dataclass(frozen=True, slots=True)
class TransactionPage:
    items: tuple[SyncTransactionRecord, ...]
    offset: int
    requested_limit: int
    returned_count: int
    total_count: int
    next_offset: int | None


def _scoped_holding_id(*, account_id: str, holding_id: str) -> str:
    account_bytes = account_id.encode()
    holding_bytes = holding_id.encode()
    payload = (
        len(account_bytes).to_bytes(4, byteorder="big")
        + account_bytes
        + len(holding_bytes).to_bytes(4, byteorder="big")
        + holding_bytes
    )
    return f"holding:{hashlib.sha256(payload).hexdigest()}"


def _required_bool(raw: Mapping[str, object], key: str) -> bool:
    value = raw.get(key)
    if not isinstance(value, bool):
        raise UpstreamSchemaError("Monarch returned an invalid boolean field.")
    return value


def _optional_int(value: object) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise UpstreamSchemaError("Monarch returned an invalid integer field.")
    return value


def _source_timestamp(value: object, *, allow_naive: bool = False) -> str | None:
    if value is None:
        return None
    if (
        not isinstance(value, str)
        or not value
        or len(value) > MAX_TIMESTAMP_LENGTH
        or any(ord(character) < 0x20 or ord(character) == 0x7F for character in value)
    ):
        raise UpstreamSchemaError("Monarch returned an invalid source timestamp.")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise UpstreamSchemaError("Monarch returned an invalid source timestamp.") from None
    if parsed.tzinfo is None:
        if allow_naive:
            return None
        raise UpstreamSchemaError("Monarch returned a source timestamp without a timezone.")
    return parsed.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _normalize_account(raw_value: object) -> SyncAccountRecord:
    raw = response_mapping(raw_value, operation="account")
    type_value = raw.get("type")
    subtype_value = raw.get("subtype")
    institution = raw.get("institution")
    deactivated_at = _source_timestamp(raw.get("deactivatedAt"))
    holdings_count = _optional_int(raw.get("holdingsCount"))
    if holdings_count is not None and holdings_count < 0:
        raise UpstreamSchemaError("Monarch returned an invalid holdings count.")
    return SyncAccountRecord(
        id=required_id(raw.get("id")),
        name=safe_text(raw.get("displayName")),
        type_name=safe_text(nested_value(type_value, "name")),
        type_display=safe_text(nested_value(type_value, "display")),
        subtype_name=safe_text(nested_value(subtype_value, "name")),
        subtype_display=safe_text(nested_value(subtype_value, "display")),
        institution_name=safe_text(nested_value(institution, "name")),
        current_balance=money(raw.get("currentBalance"), required=False),
        display_balance=money(raw.get("displayBalance"), required=False),
        is_asset=_required_bool(raw, "isAsset"),
        is_hidden=_required_bool(raw, "isHidden"),
        hide_from_list=_required_bool(raw, "hideFromList"),
        hide_transactions_from_reports=_required_bool(raw, "hideTransactionsFromReports"),
        include_in_net_worth=_required_bool(raw, "includeInNetWorth"),
        include_balance_in_net_worth=_required_bool(raw, "includeBalanceInNetWorth"),
        is_manual=_required_bool(raw, "isManual"),
        is_active=deactivated_at is None,
        deactivated_at=deactivated_at,
        created_at=_source_timestamp(raw.get("createdAt")),
        updated_at=_source_timestamp(raw.get("updatedAt")),
        display_last_updated_at=_source_timestamp(raw.get("displayLastUpdatedAt")),
        holdings_count=holdings_count,
    )


def _normalize_category(raw_value: object) -> SyncCategoryRecord:
    raw = response_mapping(raw_value, operation="category")
    group = raw.get("group")
    return SyncCategoryRecord(
        id=required_id(raw.get("id")),
        name=safe_text(raw.get("name"), required=True) or "",
        order=_optional_int(raw.get("order")),
        system_category=safe_text(raw.get("systemCategory")),
        is_system_category=_required_bool(raw, "isSystemCategory"),
        is_disabled=_required_bool(raw, "isDisabled"),
        group_id=optional_id(nested_value(group, "id")),
        group_name=safe_text(nested_value(group, "name")),
        group_type=safe_text(nested_value(group, "type")),
        created_at=_source_timestamp(raw.get("createdAt")),
        updated_at=_source_timestamp(raw.get("updatedAt")),
    )


def _normalize_transaction(raw_value: object) -> SyncTransactionRecord:
    raw = response_mapping(raw_value, operation="transaction")
    account = response_mapping(raw.get("account"), operation="transaction account")
    merchant = raw.get("merchant")
    category = raw.get("category")
    raw_tags = raw.get("tags")
    if raw_tags is None:
        raw_tags = []
    tags_values = response_list(raw_tags, operation="transaction tags")
    if len(tags_values) > MAX_INLINE_TAGS:
        raise UpstreamSchemaError("Monarch returned too many tags on one transaction.")

    tags: list[SyncTransactionTag] = []
    seen_tag_ids: set[str] = set()
    for raw_tag_value in tags_values:
        raw_tag = response_mapping(raw_tag_value, operation="transaction tag")
        tag_id = required_id(raw_tag.get("id"))
        if tag_id in seen_tag_ids:
            raise UpstreamSchemaError("Monarch returned duplicate transaction tags.")
        seen_tag_ids.add(tag_id)
        tags.append(
            SyncTransactionTag(
                id=tag_id,
                name=safe_text(raw_tag.get("name")),
            )
        )

    return SyncTransactionRecord(
        id=required_id(raw.get("id")),
        date=transaction_date(raw.get("date")),
        amount=money(raw.get("amount"), required=True) or "0",
        account_id=required_id(account.get("id")),
        account_name=safe_text(account.get("displayName")),
        merchant_id=optional_id(nested_value(merchant, "id")),
        merchant_name=safe_text(nested_value(merchant, "name")),
        statement_name=safe_text(raw.get("plaidName")),
        category_id=optional_id(nested_value(category, "id")),
        category_name=safe_text(nested_value(category, "name")),
        is_pending=_required_bool(raw, "pending"),
        is_recurring=_required_bool(raw, "isRecurring"),
        is_split_transaction=_required_bool(raw, "isSplitTransaction"),
        hide_from_reports=_required_bool(raw, "hideFromReports"),
        needs_review=_required_bool(raw, "needsReview"),
        review_status=safe_text(raw.get("reviewStatus")),
        created_at=_source_timestamp(raw.get("createdAt")),
        updated_at=_source_timestamp(raw.get("updatedAt")),
        tags=tuple(tags),
    )


def _normalize_holding(raw_value: object, *, account_id: str) -> SyncHoldingRecord:
    edge = response_mapping(raw_value, operation="holding edge")
    raw = response_mapping(edge.get("node"), operation="holding")
    raw_holding = raw.get("holdings")
    if raw_holding is None:
        holding_details: tuple[Mapping[str, object], ...] = ()
    elif isinstance(raw_holding, Mapping):
        holding_details = (raw_holding,)
    else:
        raw_holding_details = response_list(raw_holding, operation="holding details")
        if len(raw_holding_details) > MAX_DETAILS_PER_AGGREGATE_HOLDING:
            raise UpstreamSchemaError("Monarch returned too many aggregate holding details.")
        holding_details = tuple(
            response_mapping(item, operation="holding detail") for item in raw_holding_details
        )
    holding = holding_details[0] if holding_details else {}
    raw_security = raw.get("security")
    security = (
        {} if raw_security is None else response_mapping(raw_security, operation="holding security")
    )

    security_id = optional_id(security.get("id"))
    current_price = money(security.get("currentPrice"), required=False)
    price_updated_at = _source_timestamp(
        security.get("currentPriceUpdatedAt"),
        allow_naive=True,
    )
    if current_price is None:
        current_price = money(security.get("closingPrice"), required=False)
        price_updated_at = _source_timestamp(
            security.get("closingPriceUpdatedAt"),
            allow_naive=True,
        )
    if current_price is None:
        current_price = money(holding.get("closingPrice"), required=False)
        price_updated_at = _source_timestamp(
            holding.get("closingPriceUpdatedAt"),
            allow_naive=True,
        )
    one_day_change_dollars = money(
        raw.get("securityPriceChangeDollars"),
        required=False,
    )
    if one_day_change_dollars is None:
        one_day_change_dollars = money(
            security.get("oneDayChangeDollars"),
            required=False,
        )
    one_day_change_percent = money(
        raw.get("securityPriceChangePercent"),
        required=False,
    )
    if one_day_change_percent is None:
        one_day_change_percent = money(
            security.get("oneDayChangePercent"),
            required=False,
        )

    return SyncHoldingRecord(
        id=_scoped_holding_id(
            account_id=account_id,
            holding_id=required_id(raw.get("id")),
        ),
        account_id=account_id,
        security_id=security_id,
        name=safe_text(security.get("name")) or safe_text(holding.get("name")),
        ticker=safe_text(security.get("ticker")) or safe_text(holding.get("ticker")),
        security_type=safe_text(security.get("type")) or safe_text(holding.get("type")),
        security_type_display=(
            safe_text(security.get("typeDisplay")) or safe_text(holding.get("typeDisplay"))
        ),
        quantity=money(raw.get("quantity"), required=False),
        basis=money(raw.get("basis"), required=False),
        total_value=money(raw.get("totalValue"), required=False),
        current_price=current_price,
        price_updated_at=price_updated_at,
        one_day_change_dollars=one_day_change_dollars,
        one_day_change_percent=one_day_change_percent,
        is_manual=any(_required_bool(item, "isManual") for item in holding_details),
        last_synced_at=_source_timestamp(raw.get("lastSyncedAt"), allow_naive=True),
    )


class MonarchSyncAdapter(BoundedReader[_MonarchSyncClient]):
    """Internal-only adapter for complete, normalized sync inputs."""

    async def get_account_snapshot(self) -> AccountSnapshot:
        """Return a complete bounded account snapshot."""

        response = response_mapping(
            await self._request(self._client.get_accounts()),
            operation="accounts",
        )
        raw_items = response_list(response.get("accounts"), operation="accounts")
        if len(raw_items) > MAX_SYNC_ACCOUNTS:
            raise UpstreamSchemaError("Monarch account count exceeds the safe sync bound.")
        items = tuple(_normalize_account(raw) for raw in raw_items)
        if len({item.id for item in items}) != len(items):
            raise UpstreamSchemaError("Monarch returned duplicate account identifiers.")
        return AccountSnapshot(items=items, count=len(items))

    async def get_category_snapshot(self) -> CategorySnapshot:
        """Return a complete bounded transaction-category snapshot."""

        response = response_mapping(
            await self._request(self._client.get_transaction_categories()),
            operation="categories",
        )
        raw_items = response_list(response.get("categories"), operation="categories")
        if len(raw_items) > MAX_SYNC_CATEGORIES:
            raise UpstreamSchemaError("Monarch category count exceeds the safe sync bound.")
        items = tuple(_normalize_category(raw) for raw in raw_items)
        if len({item.id for item in items}) != len(items):
            raise UpstreamSchemaError("Monarch returned duplicate category identifiers.")
        return CategorySnapshot(items=items, count=len(items))

    async def get_holding_snapshot(self, *, account_id: str) -> HoldingSnapshot:
        """Return one complete bounded holdings snapshot for an investment account."""

        normalized_account_id = required_id(account_id)
        response = response_mapping(
            await self._request(self._client.get_account_holdings(normalized_account_id)),
            operation="holdings",
        )
        portfolio = response_mapping(response.get("portfolio"), operation="holdings portfolio")
        aggregate = response_mapping(
            portfolio.get("aggregateHoldings"),
            operation="aggregate holdings",
        )
        raw_items = response_list(aggregate.get("edges"), operation="holdings")
        if len(raw_items) > MAX_SYNC_HOLDINGS_PER_ACCOUNT:
            raise UpstreamSchemaError("Monarch holdings count exceeds the safe sync bound.")
        items = tuple(
            _normalize_holding(raw, account_id=normalized_account_id) for raw in raw_items
        )
        if len({item.id for item in items}) != len(items):
            raise UpstreamSchemaError("Monarch returned duplicate holding identifiers.")
        return HoldingSnapshot(items=items, count=len(items))

    async def get_transaction_page(
        self,
        *,
        start_date: date,
        end_date: date,
        offset: int = 0,
        limit: int = MAX_TRANSACTION_PAGE_SIZE,
    ) -> TransactionPage:
        """Return one strict, all-visibility transaction page."""

        if (
            isinstance(start_date, datetime)
            or not isinstance(start_date, date)
            or isinstance(end_date, datetime)
            or not isinstance(end_date, date)
        ):
            raise AdapterValidationError("Transaction page dates must be calendar dates.")
        if start_date > end_date:
            raise AdapterValidationError("start_date must not be after end_date.")
        if (
            isinstance(offset, bool)
            or not isinstance(offset, int)
            or not 0 <= offset <= MAX_TRANSACTION_OFFSET
        ):
            raise AdapterValidationError(
                f"offset must be an integer from 0 through {MAX_TRANSACTION_OFFSET}."
            )
        if (
            isinstance(limit, bool)
            or not isinstance(limit, int)
            or not 1 <= limit <= MAX_TRANSACTION_PAGE_SIZE
        ):
            raise AdapterValidationError(
                f"limit must be an integer from 1 through {MAX_TRANSACTION_PAGE_SIZE}."
            )

        response = response_mapping(
            await self._request(
                self._client.get_transactions(
                    limit=limit,
                    offset=offset,
                    start_date=start_date.isoformat(),
                    end_date=end_date.isoformat(),
                    transaction_visibility="all_transactions",
                )
            ),
            operation="transactions",
        )
        page = response_mapping(response.get("allTransactions"), operation="transactions")
        raw_items = response_list(page.get("results"), operation="transactions")
        raw_total = page.get("totalCount")
        if isinstance(raw_total, bool) or not isinstance(raw_total, int) or raw_total < 0:
            raise UpstreamSchemaError("Monarch returned an invalid transaction total.")
        if len(raw_items) > limit:
            raise PaginationInstabilityError("Monarch returned more transactions than requested.")
        if offset > raw_total:
            raise PaginationInstabilityError("Monarch transaction total changed during pagination.")
        if not raw_items and offset < raw_total:
            raise PaginationInstabilityError("Monarch transaction pagination made no progress.")
        if offset + len(raw_items) > raw_total:
            raise PaginationInstabilityError("Monarch transaction page exceeds its reported total.")

        items = tuple(_normalize_transaction(raw) for raw in raw_items)
        if len({item.id for item in items}) != len(items):
            raise PaginationInstabilityError("Monarch returned duplicate transaction identifiers.")
        next_value = offset + len(items)
        next_offset = next_value if next_value < raw_total else None
        return TransactionPage(
            items=items,
            offset=offset,
            requested_limit=limit,
            returned_count=len(items),
            total_count=raw_total,
            next_offset=next_offset,
        )
