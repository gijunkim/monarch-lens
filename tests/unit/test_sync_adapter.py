"""Focused tests for normalized, internal-only Monarch synchronization."""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from money_agent.auth import AuthenticationRequiredError, CookieSession
from money_agent.monarch.client import create_authenticated_sync_adapter
from money_agent.monarch.errors import (
    AdapterTimeoutError,
    AdapterUpstreamError,
    AdapterValidationError,
    UpstreamSchemaError,
)
from money_agent.monarch.sync_adapter import (
    AccountSnapshot,
    CategorySnapshot,
    MonarchSyncAdapter,
    SyncTransactionTag,
)


class FakeSyncClient:
    def __init__(self) -> None:
        self.accounts_response: dict[str, Any] = {"accounts": []}
        self.categories_response: dict[str, Any] = {"categories": []}
        self.transactions_response: dict[str, Any] = {
            "allTransactions": {"results": [], "totalCount": 0}
        }
        self.transaction_calls: list[dict[str, object]] = []

    async def get_accounts(self) -> dict[str, Any]:
        return self.accounts_response

    async def get_transaction_categories(self) -> dict[str, Any]:
        return self.categories_response

    async def get_transactions(
        self,
        limit: int = 100,
        offset: int | None = 0,
        start_date: str | None = None,
        end_date: str | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        self.transaction_calls.append(
            {
                "limit": limit,
                "offset": offset,
                "start_date": start_date,
                "end_date": end_date,
                **kwargs,
            }
        )
        return self.transactions_response


def account_fixture(identifier: str = "account-1") -> dict[str, Any]:
    return {
        "id": identifier,
        "displayName": "Checking 1234 5678 9012",
        "type": {"name": "depository", "display": "Depository"},
        "subtype": {"name": "checking", "display": "Checking"},
        "institution": {"name": "Bank 9876-5432-1098", "url": "https://private"},
        "currentBalance": "1234.50",
        "displayBalance": 1234.5,
        "isAsset": True,
        "isHidden": False,
        "hideFromList": False,
        "hideTransactionsFromReports": False,
        "includeInNetWorth": True,
        "includeBalanceInNetWorth": True,
        "isManual": False,
        "deactivatedAt": None,
        "createdAt": "2026-01-02T03:04:05Z",
        "updatedAt": "2026-07-25T14:30:00-04:00",
        "displayLastUpdatedAt": "2026-07-25T18:30:00+00:00",
        "mask": "9012",
        "dataProviderAccountId": "raw-account-identifier",
        "credential": {"id": "credential-id", "token": "credential-secret"},
    }


def category_fixture(identifier: str = "category-1") -> dict[str, Any]:
    return {
        "id": identifier,
        "name": "Groceries",
        "order": 7,
        "systemCategory": "GROCERIES",
        "isSystemCategory": True,
        "isDisabled": False,
        "group": {"id": "group-1", "name": "Food", "type": "expense"},
        "createdAt": "2025-01-01T00:00:00Z",
        "updatedAt": "2026-01-01T00:00:00Z",
        "unexpectedSecret": "drop-me",
    }


def transaction_fixture(identifier: str = "transaction-1") -> dict[str, Any]:
    return {
        "id": identifier,
        "date": "2026-07-25",
        "amount": "-42.10",
        "account": {
            "id": "account-1",
            "displayName": "Checking 1234 5678 9012",
            "accountNumber": "123456789012",
        },
        "merchant": {"id": "merchant-1", "name": "Market 1234-5678-9012"},
        "plaidName": "MARKET REFERENCE 1234 5678 9012",
        "category": {"id": "category-1", "name": "Groceries"},
        "pending": False,
        "isRecurring": True,
        "isSplitTransaction": False,
        "hideFromReports": True,
        "needsReview": True,
        "reviewStatus": "needs_review",
        "createdAt": "2026-07-25T12:00:00Z",
        "updatedAt": "2026-07-25T09:30:00-04:00",
        "tags": [{"id": "tag-1", "name": "Shared", "color": "#ffffff"}],
        "notes": "private medical detail",
        "attachments": [{"originalAssetUrl": "https://private.example/receipt"}],
        "sessionToken": "must-never-return",
    }


@pytest.mark.asyncio
async def test_account_snapshot_preserves_metric_flags_and_excludes_raw_identifiers() -> None:
    client = FakeSyncClient()
    client.accounts_response = {"accounts": [account_fixture()]}

    result = await MonarchSyncAdapter(client).get_account_snapshot()

    assert isinstance(result, AccountSnapshot)
    assert result.count == 1
    record = result.items[0]
    assert record.name == "Checking ••••9012"
    assert record.institution_name == "Bank ••••1098"
    assert record.current_balance == "1234.50"
    assert record.display_balance == "1234.5"
    assert record.is_asset is True
    assert record.include_in_net_worth is True
    assert record.include_balance_in_net_worth is True
    assert record.hide_transactions_from_reports is False
    assert record.created_at == "2026-01-02T03:04:05Z"
    assert record.updated_at == "2026-07-25T18:30:00Z"
    serialized = repr(result)
    assert "raw-account-identifier" not in serialized
    assert "credential-secret" not in serialized
    assert "123456789012" not in serialized


@pytest.mark.asyncio
async def test_category_snapshot_is_normalized_and_allowlisted() -> None:
    client = FakeSyncClient()
    client.categories_response = {"categories": [category_fixture()]}

    result = await MonarchSyncAdapter(client).get_category_snapshot()

    assert isinstance(result, CategorySnapshot)
    assert result.count == 1
    record = result.items[0]
    assert record.id == "category-1"
    assert record.name == "Groceries"
    assert record.group_id == "group-1"
    assert record.group_name == "Food"
    assert record.group_type == "expense"
    assert record.is_system_category is True
    assert record.updated_at == "2026-01-01T00:00:00Z"
    assert "drop-me" not in repr(result)


@pytest.mark.asyncio
async def test_transaction_page_forces_full_visibility_and_normalizes_records() -> None:
    client = FakeSyncClient()
    client.transactions_response = {
        "allTransactions": {
            "results": [transaction_fixture()],
            "totalCount": 3,
        }
    }

    result = await MonarchSyncAdapter(client).get_transaction_page(
        start_date=date(2026, 7, 1),
        end_date=date(2026, 7, 31),
        offset=0,
        limit=2,
    )

    assert client.transaction_calls == [
        {
            "limit": 2,
            "offset": 0,
            "start_date": "2026-07-01",
            "end_date": "2026-07-31",
            "transaction_visibility": "all_transactions",
        }
    ]
    assert result.offset == 0
    assert result.requested_limit == 2
    assert result.returned_count == 1
    assert result.total_count == 3
    assert result.next_offset == 1
    record = result.items[0]
    assert record.amount == "-42.10"
    assert record.account_id == "account-1"
    assert record.account_name == "Checking ••••9012"
    assert record.merchant_name == "Market ••••9012"
    assert record.statement_name == "MARKET REFERENCE ••••9012"
    assert record.hide_from_reports is True
    assert record.created_at == "2026-07-25T12:00:00Z"
    assert record.updated_at == "2026-07-25T13:30:00Z"
    assert record.tags == (SyncTransactionTag(id="tag-1", name="Shared"),)
    serialized = repr(result)
    assert "private medical detail" not in serialized
    assert "private.example" not in serialized
    assert "must-never-return" not in serialized
    assert "123456789012" not in serialized


@pytest.mark.asyncio
async def test_server_clamped_page_advances_by_returned_count() -> None:
    client = FakeSyncClient()
    client.transactions_response = {
        "allTransactions": {
            "results": [
                transaction_fixture("transaction-1"),
                transaction_fixture("transaction-2"),
            ],
            "totalCount": 5,
        }
    }

    result = await MonarchSyncAdapter(client).get_transaction_page(
        start_date=date(2026, 7, 1),
        end_date=date(2026, 7, 31),
        limit=100,
    )

    assert result.returned_count == 2
    assert result.next_offset == 2


@pytest.mark.asyncio
async def test_final_and_empty_pages_have_no_next_offset() -> None:
    client = FakeSyncClient()
    adapter = MonarchSyncAdapter(client)
    client.transactions_response = {
        "allTransactions": {
            "results": [transaction_fixture()],
            "totalCount": 5,
        }
    }
    final_page = await adapter.get_transaction_page(
        start_date=date(2026, 7, 1),
        end_date=date(2026, 7, 31),
        offset=4,
    )
    assert final_page.next_offset is None

    client.transactions_response = {
        "allTransactions": {
            "results": [],
            "totalCount": 0,
        }
    }
    empty_page = await adapter.get_transaction_page(
        start_date=date(2026, 6, 1),
        end_date=date(2026, 6, 30),
    )
    assert empty_page.returned_count == 0
    assert empty_page.next_offset is None


@pytest.mark.asyncio
@pytest.mark.parametrize("total", [None, True, -1, "5", 1.5])
async def test_transaction_total_count_is_strict(total: object) -> None:
    client = FakeSyncClient()
    client.transactions_response = {"allTransactions": {"results": [], "totalCount": total}}

    with pytest.raises(UpstreamSchemaError):
        await MonarchSyncAdapter(client).get_transaction_page(
            start_date=date(2026, 7, 1),
            end_date=date(2026, 7, 31),
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("offset", "results", "total"),
    [
        (0, [], 1),
        (2, [], 1),
        (1, [transaction_fixture()], 1),
        (
            0,
            [transaction_fixture("one"), transaction_fixture("two")],
            2,
        ),
    ],
)
async def test_inconsistent_pages_fail_closed(
    offset: int,
    results: list[dict[str, Any]],
    total: int,
) -> None:
    client = FakeSyncClient()
    client.transactions_response = {"allTransactions": {"results": results, "totalCount": total}}
    limit = 1 if len(results) > 1 else 100

    with pytest.raises(UpstreamSchemaError):
        await MonarchSyncAdapter(client).get_transaction_page(
            start_date=date(2026, 7, 1),
            end_date=date(2026, 7, 31),
            offset=offset,
            limit=limit,
        )


@pytest.mark.asyncio
async def test_duplicate_record_or_tag_identifiers_fail_closed() -> None:
    client = FakeSyncClient()
    duplicate_tag = transaction_fixture()
    duplicate_tag["tags"] = [
        {"id": "tag-1", "name": "One"},
        {"id": "tag-1", "name": "Duplicate"},
    ]
    client.transactions_response = {
        "allTransactions": {"results": [duplicate_tag], "totalCount": 1}
    }
    with pytest.raises(UpstreamSchemaError):
        await MonarchSyncAdapter(client).get_transaction_page(
            start_date=date(2026, 7, 1),
            end_date=date(2026, 7, 31),
        )

    client.transactions_response = {
        "allTransactions": {
            "results": [
                transaction_fixture("same-id"),
                transaction_fixture("same-id"),
            ],
            "totalCount": 2,
        }
    }
    with pytest.raises(UpstreamSchemaError):
        await MonarchSyncAdapter(client).get_transaction_page(
            start_date=date(2026, 7, 1),
            end_date=date(2026, 7, 31),
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kwargs",
    [
        {
            "start_date": date(2026, 8, 1),
            "end_date": date(2026, 7, 31),
        },
        {
            "start_date": datetime(2026, 7, 1, tzinfo=UTC),
            "end_date": date(2026, 7, 31),
        },
        {
            "start_date": date(2026, 7, 1),
            "end_date": date(2026, 7, 31),
            "offset": -1,
        },
        {
            "start_date": date(2026, 7, 1),
            "end_date": date(2026, 7, 31),
            "offset": True,
        },
        {
            "start_date": date(2026, 7, 1),
            "end_date": date(2026, 7, 31),
            "limit": 101,
        },
    ],
)
async def test_invalid_page_inputs_fail_before_client_call(
    kwargs: dict[str, object],
) -> None:
    client = FakeSyncClient()
    with pytest.raises(AdapterValidationError):
        await MonarchSyncAdapter(client).get_transaction_page(**kwargs)  # type: ignore[arg-type]
    assert client.transaction_calls == []


@pytest.mark.asyncio
async def test_timeout_and_upstream_error_messages_do_not_leak() -> None:
    secret = "session_id=must-not-leak"

    class SlowClient(FakeSyncClient):
        async def get_accounts(self) -> dict[str, Any]:
            await asyncio.sleep(0.05)
            raise RuntimeError(secret)

    with pytest.raises(AdapterTimeoutError) as timeout_error:
        await MonarchSyncAdapter(SlowClient(), timeout_seconds=0.001).get_account_snapshot()
    assert secret not in str(timeout_error.value)
    assert timeout_error.value.__cause__ is None

    client = FakeSyncClient()
    client.get_transaction_categories = AsyncMock(  # type: ignore[method-assign]
        side_effect=RuntimeError(secret)
    )
    with pytest.raises(AdapterUpstreamError) as upstream_error:
        await MonarchSyncAdapter(client).get_category_snapshot()
    assert secret not in str(upstream_error.value)
    assert upstream_error.value.__cause__ is None


@pytest.mark.asyncio
async def test_authentication_required_marker_is_preserved() -> None:
    client = FakeSyncClient()
    client.get_accounts = AsyncMock(  # type: ignore[method-assign]
        side_effect=AuthenticationRequiredError("safe marker")
    )

    with pytest.raises(AuthenticationRequiredError):
        await MonarchSyncAdapter(client).get_account_snapshot()


def test_authenticated_sync_factory_reuses_keychain_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from money_agent.monarch import client as client_module

    session = CookieSession(cookies={"session_id": "session", "csrftoken": "csrf"})

    class Store:
        def load_session(self) -> CookieSession:
            return session

    fake_client = MagicMock()
    monkeypatch.setattr(
        client_module,
        "create_hardened_community_client",
        lambda *, timeout_seconds: fake_client,
    )

    result = create_authenticated_sync_adapter(store=Store())  # type: ignore[arg-type]

    assert isinstance(result, MonarchSyncAdapter)
    fake_client.set_cookies.assert_called_once_with({"session_id": "session", "csrftoken": "csrf"})
