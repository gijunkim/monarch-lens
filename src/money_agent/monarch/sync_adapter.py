"""Internal, normalized Monarch read contracts for deterministic synchronization."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Protocol

from money_agent.auth.community import validate_timeout
from money_agent.auth.errors import AuthenticationRequiredError
from money_agent.monarch.errors import (
    AdapterTimeoutError,
    AdapterUpstreamError,
    AdapterValidationError,
    PaginationInstabilityError,
    UpstreamSchemaError,
)

MAX_TRANSACTION_PAGE_SIZE = 100
MAX_TRANSACTION_OFFSET = 1_000_000
MAX_SYNC_ACCOUNTS = 100
MAX_SYNC_CATEGORIES = 1_000
MAX_INLINE_TAGS = 50
MAX_TEXT_LENGTH = 512
MAX_TIMESTAMP_LENGTH = 64

_LONG_NUMBER_RE = re.compile(r"(?<!\d)(?:\d[ -]?){7,18}\d(?!\d)")


class _MonarchSyncClient(Protocol):
    async def get_accounts(self) -> dict[str, Any]:
        """Return the upstream account payload."""

    async def get_transaction_categories(self) -> dict[str, Any]:
        """Return the upstream transaction-category payload."""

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
class AccountSnapshot:
    items: tuple[SyncAccountRecord, ...]
    count: int


@dataclass(frozen=True, slots=True)
class CategorySnapshot:
    items: tuple[SyncCategoryRecord, ...]
    count: int


@dataclass(frozen=True, slots=True)
class TransactionPage:
    items: tuple[SyncTransactionRecord, ...]
    offset: int
    requested_limit: int
    returned_count: int
    total_count: int
    next_offset: int | None


def _redact_long_number(match: re.Match[str]) -> str:
    digits = "".join(character for character in match.group(0) if character.isdigit())
    return f"••••{digits[-4:]}"


def _safe_text(value: object, *, required: bool = False) -> str | None:
    if value is None and not required:
        return None
    if not isinstance(value, str):
        raise UpstreamSchemaError("Monarch returned an invalid text field.")
    text = "".join(
        character
        for character in value.strip()
        if ord(character) >= 0x20 and ord(character) != 0x7F
    )
    text = _LONG_NUMBER_RE.sub(_redact_long_number, text)
    if not text and required:
        raise UpstreamSchemaError("Monarch returned an empty required text field.")
    if len(text) > MAX_TEXT_LENGTH:
        return f"{text[:MAX_TEXT_LENGTH]}…"
    return text or None


def _required_id(value: object) -> str:
    if not isinstance(value, str) or not value or len(value) > MAX_TEXT_LENGTH:
        raise UpstreamSchemaError("Monarch returned an invalid required identifier.")
    if any(ord(character) < 0x20 or ord(character) == 0x7F for character in value):
        raise UpstreamSchemaError("Monarch returned an invalid required identifier.")
    return value


def _optional_id(value: object) -> str | None:
    if value is None:
        return None
    return _required_id(value)


def _mapping(value: object, *, operation: str) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise UpstreamSchemaError(f"Monarch {operation} response has an invalid object.")
    return value


def _records(value: object, *, operation: str) -> list[object]:
    if not isinstance(value, list):
        raise UpstreamSchemaError(f"Monarch {operation} response has an invalid record list.")
    return value


def _nested(value: object, key: str) -> object:
    if not isinstance(value, Mapping):
        return None
    return value.get(key)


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


def _money(value: object, *, required: bool) -> str | None:
    if value is None and not required:
        return None
    if value is None or isinstance(value, bool):
        raise UpstreamSchemaError("Monarch returned an invalid monetary amount.")
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise UpstreamSchemaError("Monarch returned an invalid monetary amount.") from None
    if not amount.is_finite():
        raise UpstreamSchemaError("Monarch returned an invalid monetary amount.")
    return format(amount, "f")


def _source_timestamp(value: object) -> str | None:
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
        raise UpstreamSchemaError("Monarch returned a source timestamp without a timezone.")
    return parsed.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _transaction_date(value: object) -> str:
    if not isinstance(value, str):
        raise UpstreamSchemaError("Monarch returned an invalid transaction date.")
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        raise UpstreamSchemaError("Monarch returned an invalid transaction date.") from None
    if parsed.isoformat() != value:
        raise UpstreamSchemaError("Monarch returned an invalid transaction date.")
    return value


def _normalize_account(raw_value: object) -> SyncAccountRecord:
    raw = _mapping(raw_value, operation="account")
    type_value = raw.get("type")
    subtype_value = raw.get("subtype")
    institution = raw.get("institution")
    deactivated_at = _source_timestamp(raw.get("deactivatedAt"))
    return SyncAccountRecord(
        id=_required_id(raw.get("id")),
        name=_safe_text(raw.get("displayName")),
        type_name=_safe_text(_nested(type_value, "name")),
        type_display=_safe_text(_nested(type_value, "display")),
        subtype_name=_safe_text(_nested(subtype_value, "name")),
        subtype_display=_safe_text(_nested(subtype_value, "display")),
        institution_name=_safe_text(_nested(institution, "name")),
        current_balance=_money(raw.get("currentBalance"), required=False),
        display_balance=_money(raw.get("displayBalance"), required=False),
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
    )


def _normalize_category(raw_value: object) -> SyncCategoryRecord:
    raw = _mapping(raw_value, operation="category")
    group = raw.get("group")
    return SyncCategoryRecord(
        id=_required_id(raw.get("id")),
        name=_safe_text(raw.get("name"), required=True) or "",
        order=_optional_int(raw.get("order")),
        system_category=_safe_text(raw.get("systemCategory")),
        is_system_category=_required_bool(raw, "isSystemCategory"),
        is_disabled=_required_bool(raw, "isDisabled"),
        group_id=_optional_id(_nested(group, "id")),
        group_name=_safe_text(_nested(group, "name")),
        group_type=_safe_text(_nested(group, "type")),
        created_at=_source_timestamp(raw.get("createdAt")),
        updated_at=_source_timestamp(raw.get("updatedAt")),
    )


def _normalize_transaction(raw_value: object) -> SyncTransactionRecord:
    raw = _mapping(raw_value, operation="transaction")
    account = _mapping(raw.get("account"), operation="transaction account")
    merchant = raw.get("merchant")
    category = raw.get("category")
    raw_tags = raw.get("tags")
    if raw_tags is None:
        raw_tags = []
    tags_values = _records(raw_tags, operation="transaction tags")
    if len(tags_values) > MAX_INLINE_TAGS:
        raise UpstreamSchemaError("Monarch returned too many tags on one transaction.")

    tags: list[SyncTransactionTag] = []
    seen_tag_ids: set[str] = set()
    for raw_tag_value in tags_values:
        raw_tag = _mapping(raw_tag_value, operation="transaction tag")
        tag_id = _required_id(raw_tag.get("id"))
        if tag_id in seen_tag_ids:
            raise UpstreamSchemaError("Monarch returned duplicate transaction tags.")
        seen_tag_ids.add(tag_id)
        tags.append(
            SyncTransactionTag(
                id=tag_id,
                name=_safe_text(raw_tag.get("name")),
            )
        )

    return SyncTransactionRecord(
        id=_required_id(raw.get("id")),
        date=_transaction_date(raw.get("date")),
        amount=_money(raw.get("amount"), required=True) or "0",
        account_id=_required_id(account.get("id")),
        account_name=_safe_text(account.get("displayName")),
        merchant_id=_optional_id(_nested(merchant, "id")),
        merchant_name=_safe_text(_nested(merchant, "name")),
        statement_name=_safe_text(raw.get("plaidName")),
        category_id=_optional_id(_nested(category, "id")),
        category_name=_safe_text(_nested(category, "name")),
        is_pending=_required_bool(raw, "pending"),
        is_recurring=_required_bool(raw, "isRecurring"),
        is_split_transaction=_required_bool(raw, "isSplitTransaction"),
        hide_from_reports=_required_bool(raw, "hideFromReports"),
        needs_review=_required_bool(raw, "needsReview"),
        review_status=_safe_text(raw.get("reviewStatus")),
        created_at=_source_timestamp(raw.get("createdAt")),
        updated_at=_source_timestamp(raw.get("updatedAt")),
        tags=tuple(tags),
    )


class MonarchSyncAdapter:
    """Internal-only adapter for complete, normalized sync inputs."""

    def __init__(
        self,
        client: _MonarchSyncClient,
        *,
        timeout_seconds: float = 20.0,
    ) -> None:
        self._client = client
        self._timeout_seconds = validate_timeout(timeout_seconds)

    async def _request(self, awaitable: Awaitable[dict[str, Any]]) -> dict[str, Any]:
        try:
            return await asyncio.wait_for(awaitable, timeout=self._timeout_seconds)
        except AuthenticationRequiredError:
            raise
        except TimeoutError:
            raise AdapterTimeoutError(
                "Monarch did not respond within the configured timeout."
            ) from None
        except Exception:
            raise AdapterUpstreamError("The Monarch sync read failed.") from None

    async def get_account_snapshot(self) -> AccountSnapshot:
        """Return a complete bounded account snapshot."""

        response = _mapping(
            await self._request(self._client.get_accounts()),
            operation="accounts",
        )
        raw_items = _records(response.get("accounts"), operation="accounts")
        if len(raw_items) > MAX_SYNC_ACCOUNTS:
            raise UpstreamSchemaError("Monarch account count exceeds the safe sync bound.")
        items = tuple(_normalize_account(raw) for raw in raw_items)
        if len({item.id for item in items}) != len(items):
            raise UpstreamSchemaError("Monarch returned duplicate account identifiers.")
        return AccountSnapshot(items=items, count=len(items))

    async def get_category_snapshot(self) -> CategorySnapshot:
        """Return a complete bounded transaction-category snapshot."""

        response = _mapping(
            await self._request(self._client.get_transaction_categories()),
            operation="categories",
        )
        raw_items = _records(response.get("categories"), operation="categories")
        if len(raw_items) > MAX_SYNC_CATEGORIES:
            raise UpstreamSchemaError("Monarch category count exceeds the safe sync bound.")
        items = tuple(_normalize_category(raw) for raw in raw_items)
        if len({item.id for item in items}) != len(items):
            raise UpstreamSchemaError("Monarch returned duplicate category identifiers.")
        return CategorySnapshot(items=items, count=len(items))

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

        response = _mapping(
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
        page = _mapping(response.get("allTransactions"), operation="transactions")
        raw_items = _records(page.get("results"), operation="transactions")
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
