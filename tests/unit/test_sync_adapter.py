"""Focused tests for normalized, internal-only Monarch synchronization."""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from monarch_lens.auth import AuthenticationRequiredError, CookieSession
from monarch_lens.monarch.client import create_authenticated_sync_adapter
from monarch_lens.monarch.errors import (
    AdapterTimeoutError,
    AdapterUpstreamError,
    AdapterValidationError,
    UpstreamSchemaError,
)
from monarch_lens.monarch.sync_adapter import (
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
        self.holdings_response: dict[str, Any] = {"portfolio": {"aggregateHoldings": {"edges": []}}}
        self.holding_calls: list[str] = []
        self.transaction_calls: list[dict[str, object]] = []

    async def get_accounts(self) -> dict[str, Any]:
        return self.accounts_response

    async def get_transaction_categories(self) -> dict[str, Any]:
        return self.categories_response

    async def get_account_holdings(self, account_id: str) -> dict[str, Any]:
        self.holding_calls.append(account_id)
        return self.holdings_response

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
        "holdingsCount": 0,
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


def holding_fixture(identifier: str = "holding-1") -> dict[str, Any]:
    return {
        "node": {
            "id": identifier,
            "quantity": "12.5",
            "basis": "1000.00",
            "totalValue": "1250.00",
            "securityPriceChangeDollars": "10.50",
            "securityPriceChangePercent": "0.84",
            "lastSyncedAt": "2026-07-26T12:30:00Z",
            "holdings": {
                "id": "holding-security-1",
                "type": "equity",
                "typeDisplay": "Stock",
                "name": "Synthetic Corp 1234 5678 9012",
                "ticker": "SYN",
                "closingPrice": "99.00",
                "isManual": False,
                "closingPriceUpdatedAt": "2026-07-25T16:00:00-04:00",
                "privateNote": "drop-me",
            },
            "security": {
                "id": "security-1",
                "name": "Synthetic Corp 1234 5678 9012",
                "type": "equity",
                "ticker": "SYN",
                "typeDisplay": "Stock",
                "currentPrice": "100.00",
                "currentPriceUpdatedAt": "2026-07-26T12:00:00Z",
                "closingPrice": "99.00",
                "closingPriceUpdatedAt": "2026-07-25T16:00:00-04:00",
                "oneDayChangePercent": "0.84",
                "oneDayChangeDollars": "0.84",
                "sessionToken": "must-never-return",
            },
            "rawTaxLots": [{"private": "drop-me"}],
        }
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
    assert record.holdings_count == 0
    assert record.created_at == "2026-01-02T03:04:05Z"
    assert record.updated_at == "2026-07-25T18:30:00Z"
    serialized = repr(result)
    assert "raw-account-identifier" not in serialized
    assert "credential-secret" not in serialized
    assert "123456789012" not in serialized


@pytest.mark.asyncio
async def test_account_snapshot_rejects_negative_holdings_count() -> None:
    client = FakeSyncClient()
    raw_account = account_fixture()
    raw_account["holdingsCount"] = -1
    client.accounts_response = {"accounts": [raw_account]}

    with pytest.raises(UpstreamSchemaError, match="invalid holdings count"):
        await MonarchSyncAdapter(client).get_account_snapshot()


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
async def test_holding_snapshot_is_bounded_normalized_and_identifier_scoped() -> None:
    client = FakeSyncClient()
    client.holdings_response = {"portfolio": {"aggregateHoldings": {"edges": [holding_fixture()]}}}

    result = await MonarchSyncAdapter(client).get_holding_snapshot(account_id="account-1")

    assert client.holding_calls == ["account-1"]
    assert result.count == 1
    record = result.items[0]
    assert record.account_id == "account-1"
    assert record.security_id == "security-1"
    assert record.name == "Synthetic Corp ••••9012"
    assert record.ticker == "SYN"
    assert record.quantity == "12.5"
    assert record.basis == "1000.00"
    assert record.total_value == "1250.00"
    assert record.current_price == "100.00"
    assert record.price_updated_at == "2026-07-26T12:00:00Z"
    assert record.is_manual is False
    serialized = repr(result)
    assert "must-never-return" not in serialized
    assert "rawTaxLots" not in serialized
    assert "drop-me" not in serialized
    assert "123456789012" not in serialized


@pytest.mark.asyncio
async def test_holding_snapshot_accepts_null_holding_details_when_security_is_present() -> None:
    client = FakeSyncClient()
    raw_holding = holding_fixture()
    raw_holding["node"]["holdings"] = None
    raw_holding["node"]["securityPriceChangeDollars"] = None
    raw_holding["node"]["securityPriceChangePercent"] = None
    client.holdings_response = {"portfolio": {"aggregateHoldings": {"edges": [raw_holding]}}}

    result = await MonarchSyncAdapter(client).get_holding_snapshot(account_id="account-1")

    assert result.count == 1
    assert result.items[0].name == "Synthetic Corp ••••9012"
    assert result.items[0].ticker == "SYN"
    assert result.items[0].security_id == "security-1"
    assert result.items[0].is_manual is False
    assert result.items[0].one_day_change_dollars == "0.84"
    assert result.items[0].one_day_change_percent == "0.84"


@pytest.mark.asyncio
async def test_holding_snapshot_accepts_bounded_holding_detail_lists() -> None:
    client = FakeSyncClient()
    raw_holding = holding_fixture()
    raw_holding["node"]["holdings"] = [raw_holding["node"]["holdings"]]
    client.holdings_response = {"portfolio": {"aggregateHoldings": {"edges": [raw_holding]}}}

    result = await MonarchSyncAdapter(client).get_holding_snapshot(account_id="account-1")

    assert result.count == 1
    assert result.items[0].ticker == "SYN"
    assert result.items[0].is_manual is False


@pytest.mark.asyncio
async def test_holding_identifiers_are_deterministically_scoped_to_the_account() -> None:
    client = FakeSyncClient()
    client.holdings_response = {"portfolio": {"aggregateHoldings": {"edges": [holding_fixture()]}}}
    adapter = MonarchSyncAdapter(client)

    first = await adapter.get_holding_snapshot(account_id="account-1")
    repeated = await adapter.get_holding_snapshot(account_id="account-1")
    second = await adapter.get_holding_snapshot(account_id="account-2")

    assert first.items[0].id == repeated.items[0].id
    assert first.items[0].id != second.items[0].id
    assert "account-1" not in first.items[0].id
    assert "holding-1" not in first.items[0].id


@pytest.mark.asyncio
async def test_holding_snapshot_withholds_ambiguous_optional_timestamps() -> None:
    client = FakeSyncClient()
    raw_holding = holding_fixture()
    raw_holding["node"]["lastSyncedAt"] = "2026-07-26T12:30:00"
    raw_holding["node"]["security"]["currentPriceUpdatedAt"] = "2026-07-26T12:00:00"
    client.holdings_response = {"portfolio": {"aggregateHoldings": {"edges": [raw_holding]}}}

    result = await MonarchSyncAdapter(client).get_holding_snapshot(account_id="account-1")

    assert result.items[0].last_synced_at is None
    assert result.items[0].price_updated_at is None
    assert result.items[0].total_value == "1250.00"


@pytest.mark.asyncio
async def test_holding_snapshot_rejects_duplicate_or_unsupported_records() -> None:
    client = FakeSyncClient()
    client.holdings_response = {
        "portfolio": {
            "aggregateHoldings": {
                "edges": [
                    holding_fixture("same-holding"),
                    holding_fixture("same-holding"),
                ]
            }
        }
    }
    with pytest.raises(UpstreamSchemaError):
        await MonarchSyncAdapter(client).get_holding_snapshot(account_id="account-1")

    too_many_details = holding_fixture("too-many-details")
    detail = too_many_details["node"]["holdings"]
    too_many_details["node"]["holdings"] = [detail] * 51
    client.holdings_response = {"portfolio": {"aggregateHoldings": {"edges": [too_many_details]}}}
    with pytest.raises(UpstreamSchemaError):
        await MonarchSyncAdapter(client).get_holding_snapshot(account_id="account-1")

    too_many = [holding_fixture(f"holding-{index}") for index in range(501)]
    client.holdings_response = {"portfolio": {"aggregateHoldings": {"edges": too_many}}}
    with pytest.raises(UpstreamSchemaError):
        await MonarchSyncAdapter(client).get_holding_snapshot(account_id="account-1")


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
    from monarch_lens.monarch import client as client_module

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
