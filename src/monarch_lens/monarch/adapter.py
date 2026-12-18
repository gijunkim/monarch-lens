"""Bounded, read-only, allowlist-based Monarch response adapter."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, TypedDict

from monarch_lens.monarch.errors import (
    AdapterValidationError,
    UpstreamSchemaError,
)
from monarch_lens.monarch.normalize import (
    date_range,
    money,
    nested_value,
    optional_id,
    required_id,
    response_list,
    response_mapping,
    safe_text,
    transaction_date,
)
from monarch_lens.monarch.reads import LiveReads

MAX_ACCOUNTS = 100
MAX_TRANSACTIONS = 100
DEFAULT_TRANSACTION_LIMIT = 50
MAX_TAGS_PER_TRANSACTION = 20


class AccountRecord(TypedDict):
    id: str
    name: str | None
    type: str | None
    subtype: str | None
    balance: str | None
    display_balance: str | None
    institution: str | None
    is_active: bool
    is_hidden: bool
    include_in_net_worth: bool


class AccountResult(TypedDict):
    items: list[AccountRecord]
    count: int
    total_count: int


class TransactionTag(TypedDict):
    id: str | None
    name: str | None


class TransactionRecord(TypedDict):
    id: str
    date: str
    amount: str
    merchant: str | None
    merchant_id: str | None
    statement_name: str | None
    category: str | None
    category_id: str | None
    account: str | None
    account_id: str | None
    is_pending: bool
    is_recurring: bool
    is_split_transaction: bool
    hide_from_reports: bool
    needs_review: bool
    review_status: str | None
    tags: list[TransactionTag]


class TransactionResult(TypedDict):
    items: list[TransactionRecord]
    count: int
    total_count: int | None


def _account_record(raw: object) -> AccountRecord:
    if not isinstance(raw, Mapping):
        raise UpstreamSchemaError("Monarch returned an invalid account record.")
    deactivated_at = raw.get("deactivatedAt")
    is_active_value = raw.get("isActive")
    is_active = is_active_value if isinstance(is_active_value, bool) else not bool(deactivated_at)
    return AccountRecord(
        id=required_id(raw.get("id")),
        name=safe_text(raw.get("displayName") or raw.get("name")),
        type=safe_text(nested_value(raw.get("type"), "name", "display")),
        subtype=safe_text(nested_value(raw.get("subtype"), "name", "display")),
        balance=money(raw.get("currentBalance"), required=False),
        display_balance=money(raw.get("displayBalance"), required=False),
        institution=safe_text(nested_value(raw.get("institution"), "name")),
        is_active=is_active,
        is_hidden=raw.get("isHidden") is True,
        include_in_net_worth=(
            raw.get("includeInNetWorth") is True or raw.get("includeBalanceInNetWorth") is True
        ),
    )


def _transaction_record(raw: object) -> TransactionRecord:
    if not isinstance(raw, Mapping):
        raise UpstreamSchemaError("Monarch returned an invalid transaction record.")

    raw_date = transaction_date(raw.get("date"))
    raw_tags = raw.get("tags")
    if raw_tags is None:
        raw_tags = []
    if not isinstance(raw_tags, list):
        raise UpstreamSchemaError("Monarch returned invalid transaction tags.")
    tags: list[TransactionTag] = []
    for raw_tag in raw_tags[:MAX_TAGS_PER_TRANSACTION]:
        if not isinstance(raw_tag, Mapping):
            raise UpstreamSchemaError("Monarch returned an invalid transaction tag.")
        tags.append(
            TransactionTag(
                id=optional_id(raw_tag.get("id")),
                name=safe_text(raw_tag.get("name")),
            )
        )

    merchant = raw.get("merchant")
    category = raw.get("category")
    account = raw.get("account")
    return TransactionRecord(
        id=required_id(raw.get("id")),
        date=raw_date,
        amount=money(raw.get("amount"), required=True) or "0",
        merchant=safe_text(nested_value(merchant, "name")),
        merchant_id=optional_id(nested_value(merchant, "id")),
        statement_name=safe_text(raw.get("plaidName")),
        category=safe_text(nested_value(category, "name")),
        category_id=optional_id(nested_value(category, "id")),
        account=safe_text(nested_value(account, "displayName", "name")),
        account_id=optional_id(nested_value(account, "id")),
        is_pending=raw.get("pending") is True or raw.get("isPending") is True,
        is_recurring=raw.get("isRecurring") is True,
        is_split_transaction=raw.get("isSplitTransaction") is True,
        hide_from_reports=raw.get("hideFromReports") is True,
        needs_review=raw.get("needsReview") is True,
        review_status=safe_text(raw.get("reviewStatus")),
        tags=tags,
    )


class MonarchReadAdapter(LiveReads):
    """The only Monarch primitive exposed to the read-only MCP facade."""

    async def get_accounts(self) -> AccountResult:
        """Return at most 100 allowlisted account summaries."""

        response = response_mapping(
            await self._request(self._client.get_accounts()),
            operation="accounts",
        )
        raw_accounts = response_list(response.get("accounts"), operation="accounts")
        items = [_account_record(raw) for raw in raw_accounts[:MAX_ACCOUNTS]]
        return AccountResult(
            items=items,
            count=len(items),
            total_count=len(raw_accounts),
        )

    async def get_transactions(
        self,
        *,
        limit: int = DEFAULT_TRANSACTION_LIMIT,
        start_date: str | None = None,
        end_date: str | None = None,
        offset: int = 0,
        search: str | None = None,
        account: str | None = None,
        category: str | None = None,
        tag: str | None = None,
        is_pending: bool | None = None,
        is_recurring: bool | None = None,
        needs_review: bool | None = None,
    ) -> TransactionResult:
        """Return one bounded transaction page with strict inclusive date filters."""

        if (
            isinstance(limit, bool)
            or not isinstance(limit, int)
            or not 1 <= limit <= MAX_TRANSACTIONS
        ):
            raise AdapterValidationError(
                f"limit must be an integer from 1 through {MAX_TRANSACTIONS}."
            )
        date_range(start_date, end_date)
        if type(offset) is not int or offset < 0 or (search is not None and len(search) > 200):
            raise AdapterValidationError("Invalid pagination or search.")
        filters: dict[str, Any] = {}
        if search:
            filters["search"] = search
        for name, flag in (
            ("is_pending", is_pending),
            ("is_recurring", is_recurring),
            ("needs_review", needs_review),
        ):
            if flag is not None:
                filters[name] = flag
        for kind, needle in (("account", account), ("category", category), ("tag", tag)):
            if needle is not None:
                matches = await self._matching_ids(kind, needle)
                if not matches:
                    return TransactionResult(items=[], count=0, total_count=0)
                filters[kind + "_ids"] = matches
        response = response_mapping(
            await self._request(
                self._client.get_transactions(
                    limit=limit,
                    offset=offset,
                    **filters,
                    start_date=start_date,
                    end_date=end_date,
                    transaction_visibility="all_transactions",
                )
            ),
            operation="transactions",
        )
        transaction_page = response_mapping(
            response.get("allTransactions"),
            operation="transactions",
        )
        raw_transactions = response_list(
            transaction_page.get("results"),
            operation="transactions",
        )
        items = [_transaction_record(raw) for raw in raw_transactions[:limit]]

        raw_total_count = transaction_page.get("totalCount")
        total_count = (
            raw_total_count
            if isinstance(raw_total_count, int)
            and not isinstance(raw_total_count, bool)
            and raw_total_count >= 0
            else None
        )
        return TransactionResult(
            items=items,
            count=len(items),
            total_count=total_count,
        )
