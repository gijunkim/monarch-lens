"""Bounded, read-only, allowlist-based Monarch response adapter."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Mapping
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any, Protocol, TypedDict

from money_agent.auth.community import validate_timeout
from money_agent.auth.errors import AuthenticationRequiredError
from money_agent.monarch.errors import (
    AdapterTimeoutError,
    AdapterUpstreamError,
    AdapterValidationError,
    UpstreamSchemaError,
)

MAX_ACCOUNTS = 100
MAX_TRANSACTIONS = 100
DEFAULT_TRANSACTION_LIMIT = 50
MAX_TEXT_LENGTH = 512
MAX_TAGS_PER_TRANSACTION = 20

_ISO_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}\Z")
_LONG_NUMBER_RE = re.compile(r"(?<!\d)(?:\d[ -]?){7,18}\d(?!\d)")


class _MonarchReadClient(Protocol):
    async def get_accounts(self) -> dict[str, Any]:
        """Return the upstream account payload."""

    async def get_transactions(
        self,
        limit: int = 100,
        offset: int | None = 0,
        start_date: str | None = None,
        end_date: str | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Return the upstream transaction payload."""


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


def _redact_long_number(match: re.Match[str]) -> str:
    digits = "".join(character for character in match.group(0) if character.isdigit())
    return f"••••{digits[-4:]}"


def _safe_text(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    text = "".join(
        character
        for character in value.strip()
        if ord(character) >= 0x20 and ord(character) != 0x7F
    )
    text = _LONG_NUMBER_RE.sub(_redact_long_number, text)
    if len(text) > MAX_TEXT_LENGTH:
        return f"{text[:MAX_TEXT_LENGTH]}…"
    return text or None


def _required_id(value: object) -> str:
    if not isinstance(value, str) or not value or len(value) > MAX_TEXT_LENGTH:
        raise UpstreamSchemaError("Monarch returned a record without a valid identifier.")
    return value


def _optional_id(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value or len(value) > MAX_TEXT_LENGTH:
        raise UpstreamSchemaError("Monarch returned an invalid identifier.")
    return value


def _nested_value(value: object, *keys: str) -> object:
    if not isinstance(value, Mapping):
        return None
    for key in keys:
        candidate = value.get(key)
        if candidate is not None:
            return candidate
    return None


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


def _calendar_date(value: str | None, *, field_name: str) -> date | None:
    if value is None:
        return None
    if not isinstance(value, str) or _ISO_DATE_RE.fullmatch(value) is None:
        raise AdapterValidationError(f"{field_name} must be a valid YYYY-MM-DD date.")
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        raise AdapterValidationError(f"{field_name} must be a valid YYYY-MM-DD date.") from None
    if parsed.isoformat() != value:
        raise AdapterValidationError(f"{field_name} must be a valid YYYY-MM-DD date.")
    return parsed


def _response_mapping(response: object, *, operation: str) -> Mapping[str, object]:
    if not isinstance(response, Mapping):
        raise UpstreamSchemaError(f"Monarch {operation} response is not an object.")
    return response


def _response_list(value: object, *, operation: str) -> list[object]:
    if not isinstance(value, list):
        raise UpstreamSchemaError(f"Monarch {operation} response has no record list.")
    return value


def _account_record(raw: object) -> AccountRecord:
    if not isinstance(raw, Mapping):
        raise UpstreamSchemaError("Monarch returned an invalid account record.")
    deactivated_at = raw.get("deactivatedAt")
    is_active_value = raw.get("isActive")
    is_active = is_active_value if isinstance(is_active_value, bool) else not bool(deactivated_at)
    return AccountRecord(
        id=_required_id(raw.get("id")),
        name=_safe_text(raw.get("displayName") or raw.get("name")),
        type=_safe_text(_nested_value(raw.get("type"), "name", "display")),
        subtype=_safe_text(_nested_value(raw.get("subtype"), "name", "display")),
        balance=_money(raw.get("currentBalance"), required=False),
        display_balance=_money(raw.get("displayBalance"), required=False),
        institution=_safe_text(_nested_value(raw.get("institution"), "name")),
        is_active=is_active,
        is_hidden=raw.get("isHidden") is True,
        include_in_net_worth=(
            raw.get("includeInNetWorth") is True or raw.get("includeBalanceInNetWorth") is True
        ),
    )


def _transaction_record(raw: object) -> TransactionRecord:
    if not isinstance(raw, Mapping):
        raise UpstreamSchemaError("Monarch returned an invalid transaction record.")

    raw_date = raw.get("date")
    if not isinstance(raw_date, str) or _ISO_DATE_RE.fullmatch(raw_date) is None:
        raise UpstreamSchemaError("Monarch returned an invalid transaction date.")
    try:
        if date.fromisoformat(raw_date).isoformat() != raw_date:
            raise ValueError
    except ValueError:
        raise UpstreamSchemaError("Monarch returned an invalid transaction date.") from None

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
                id=_optional_id(raw_tag.get("id")),
                name=_safe_text(raw_tag.get("name")),
            )
        )

    merchant = raw.get("merchant")
    category = raw.get("category")
    account = raw.get("account")
    return TransactionRecord(
        id=_required_id(raw.get("id")),
        date=raw_date,
        amount=_money(raw.get("amount"), required=True) or "0",
        merchant=_safe_text(_nested_value(merchant, "name")),
        merchant_id=_optional_id(_nested_value(merchant, "id")),
        statement_name=_safe_text(raw.get("plaidName")),
        category=_safe_text(_nested_value(category, "name")),
        category_id=_optional_id(_nested_value(category, "id")),
        account=_safe_text(_nested_value(account, "displayName", "name")),
        account_id=_optional_id(_nested_value(account, "id")),
        is_pending=raw.get("pending") is True or raw.get("isPending") is True,
        is_recurring=raw.get("isRecurring") is True,
        is_split_transaction=raw.get("isSplitTransaction") is True,
        hide_from_reports=raw.get("hideFromReports") is True,
        needs_review=raw.get("needsReview") is True,
        review_status=_safe_text(raw.get("reviewStatus")),
        tags=tags,
    )


class MonarchReadAdapter:
    """The only Monarch primitive exposed to the read-only MCP facade."""

    def __init__(
        self,
        client: _MonarchReadClient,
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
            raise AdapterUpstreamError("The Monarch read request failed.") from None

    async def get_accounts(self) -> AccountResult:
        """Return at most 100 allowlisted account summaries."""

        response = _response_mapping(
            await self._request(self._client.get_accounts()),
            operation="accounts",
        )
        raw_accounts = _response_list(response.get("accounts"), operation="accounts")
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
        parsed_start = _calendar_date(start_date, field_name="start_date")
        parsed_end = _calendar_date(end_date, field_name="end_date")
        if (parsed_start is None) != (parsed_end is None):
            raise AdapterValidationError("start_date and end_date must be provided together.")
        if parsed_start is not None and parsed_end is not None and parsed_start > parsed_end:
            raise AdapterValidationError("start_date must not be after end_date.")

        response = _response_mapping(
            await self._request(
                self._client.get_transactions(
                    limit=limit,
                    offset=0,
                    start_date=start_date,
                    end_date=end_date,
                    transaction_visibility="all_transactions",
                )
            ),
            operation="transactions",
        )
        transaction_page = _response_mapping(
            response.get("allTransactions"),
            operation="transactions",
        )
        raw_transactions = _response_list(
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
