"""Unit tests for the bounded, allowlist-based Monarch adapter."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from monarch_lens.auth import AuthenticationRequiredError, CookieSession
from monarch_lens.monarch.adapter import MonarchReadAdapter
from monarch_lens.monarch.client import build_authenticated_client
from monarch_lens.monarch.errors import (
    AdapterTimeoutError,
    AdapterUpstreamError,
    AdapterValidationError,
    UpstreamSchemaError,
)


class FakeReadClient:
    def __init__(self) -> None:
        self.accounts_response: dict[str, Any] = {"accounts": []}
        self.transactions_response: dict[str, Any] = {
            "allTransactions": {"results": [], "totalCount": 0}
        }
        self.transaction_calls: list[dict[str, object]] = []

    async def get_accounts(self) -> dict[str, Any]:
        return self.accounts_response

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


def account_fixture(index: int = 1) -> dict[str, Any]:
    return {
        "id": f"account-{index}",
        "displayName": "Primary 1234 5678 9012",
        "type": {"name": "checking", "unexpected": "drop"},
        "subtype": {"display": "Cash Management"},
        "currentBalance": "1234.50",
        "displayBalance": 1234.5,
        "institution": {"name": "Bank 9876-5432-1098", "url": "https://secret"},
        "isHidden": False,
        "includeInNetWorth": True,
        "mask": "9012",
        "accountNumber": "123456789012",
        "credential": {"token": "credential-secret"},
    }


def transaction_fixture(index: int = 1) -> dict[str, Any]:
    return {
        "id": f"transaction-{index}",
        "date": "2026-07-25",
        "amount": "-42.10",
        "plaidName": "STORE 9999 8888 7777",
        "merchant": {"id": "merchant-1", "name": "Store 1234 5678 9012"},
        "category": {"id": "category-1", "name": "Groceries"},
        "account": {
            "id": "account-1",
            "displayName": "Checking 1234 5678 9012",
            "accountNumber": "123456789012",
        },
        "pending": False,
        "isRecurring": True,
        "isSplitTransaction": False,
        "hideFromReports": False,
        "needsReview": True,
        "reviewStatus": "needs_review",
        "tags": [{"id": "tag-1", "name": "Shared"}],
        "notes": "private note",
        "attachments": [{"originalAssetUrl": "https://private"}],
        "token": "never-return",
    }


@pytest.mark.asyncio
async def test_accounts_are_allowlisted_bounded_and_numbers_redacted() -> None:
    client = FakeReadClient()
    client.accounts_response = {"accounts": [account_fixture(index) for index in range(125)]}

    result = await MonarchReadAdapter(client).get_accounts()

    assert result["count"] == 100
    assert result["total_count"] == 125
    assert len(result["items"]) == 100
    first = result["items"][0]
    assert first == {
        "id": "account-0",
        "name": "Primary ••••9012",
        "type": "checking",
        "subtype": "Cash Management",
        "balance": "1234.50",
        "display_balance": "1234.5",
        "institution": "Bank ••••1098",
        "is_active": True,
        "is_hidden": False,
        "include_in_net_worth": True,
    }
    serialized = repr(result)
    assert "accountNumber" not in serialized
    assert "credential-secret" not in serialized
    assert "123456789012" not in serialized


@pytest.mark.asyncio
async def test_transactions_are_bounded_allowlisted_and_forward_filters() -> None:
    client = FakeReadClient()
    client.transactions_response = {
        "allTransactions": {
            "results": [transaction_fixture(index) for index in range(8)],
            "totalCount": 23,
        }
    }

    result = await MonarchReadAdapter(client).get_transactions(
        limit=3,
        start_date="2026-07-01",
        end_date="2026-07-31",
    )

    assert result["count"] == 3
    assert result["total_count"] == 23
    assert len(result["items"]) == 3
    assert client.transaction_calls == [
        {
            "limit": 3,
            "offset": 0,
            "start_date": "2026-07-01",
            "end_date": "2026-07-31",
            "transaction_visibility": "all_transactions",
        }
    ]
    first = result["items"][0]
    assert first["amount"] == "-42.10"
    assert first["merchant"] == "Store ••••9012"
    assert first["statement_name"] == "STORE ••••7777"
    assert first["account"] == "Checking ••••9012"
    assert first["tags"] == [{"id": "tag-1", "name": "Shared"}]
    assert "notes" not in first
    assert "attachments" not in first
    assert "never-return" not in repr(result)


@pytest.mark.asyncio
async def test_statement_name_preserves_descriptor_when_merchant_is_missing() -> None:
    client = FakeReadClient()
    transaction = transaction_fixture()
    transaction["merchant"] = None
    transaction["plaidName"] = "EMPLOYER PAYROLL"
    client.transactions_response = {
        "allTransactions": {
            "results": [transaction],
            "totalCount": 1,
        }
    }

    result = await MonarchReadAdapter(client).get_transactions()

    assert result["items"][0]["merchant"] is None
    assert result["items"][0]["merchant_id"] is None
    assert result["items"][0]["statement_name"] == "EMPLOYER PAYROLL"


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [0, 101, True, 1.5])
async def test_transaction_limit_must_be_integer_between_one_and_100(
    limit: object,
) -> None:
    client = FakeReadClient()
    with pytest.raises(AdapterValidationError):
        await MonarchReadAdapter(client).get_transactions(limit=limit)  # type: ignore[arg-type]
    assert client.transaction_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("start_date", "end_date"),
    [
        ("2026-07-01", None),
        (None, "2026-07-31"),
    ],
)
async def test_transaction_dates_must_be_provided_together(
    start_date: str | None,
    end_date: str | None,
) -> None:
    client = FakeReadClient()

    with pytest.raises(
        AdapterValidationError,
        match="must be provided together",
    ):
        await MonarchReadAdapter(client).get_transactions(
            start_date=start_date,
            end_date=end_date,
        )
    assert client.transaction_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("start_date", "end_date"),
    [
        ("07/01/2026", "2026-07-31"),
        ("2026-02-30", "2026-07-31"),
        ("2026-08-01", "2026-07-31"),
    ],
)
async def test_invalid_date_ranges_fail_before_network(
    start_date: str,
    end_date: str,
) -> None:
    client = FakeReadClient()
    with pytest.raises(AdapterValidationError):
        await MonarchReadAdapter(client).get_transactions(
            start_date=start_date,
            end_date=end_date,
        )
    assert client.transaction_calls == []


@pytest.mark.asyncio
async def test_timeout_is_wrapped_without_upstream_text() -> None:
    secret = "session_id=must-not-leak"

    class SlowClient(FakeReadClient):
        async def get_accounts(self) -> dict[str, Any]:
            await asyncio.sleep(0.05)
            raise RuntimeError(secret)

    with pytest.raises(AdapterTimeoutError) as caught:
        await MonarchReadAdapter(SlowClient(), timeout_seconds=0.001).get_accounts()
    assert secret not in str(caught.value)
    assert caught.value.__cause__ is None


@pytest.mark.asyncio
async def test_upstream_error_is_wrapped_without_exception_chain() -> None:
    secret = "csrftoken=must-not-leak"
    client = FakeReadClient()
    client.get_accounts = AsyncMock(side_effect=RuntimeError(secret))  # type: ignore[method-assign]

    with pytest.raises(AdapterUpstreamError) as caught:
        await MonarchReadAdapter(client).get_accounts()
    assert secret not in str(caught.value)
    assert caught.value.__cause__ is None


@pytest.mark.asyncio
async def test_expired_session_marker_is_preserved_for_facade() -> None:
    client = FakeReadClient()
    client.get_accounts = AsyncMock(  # type: ignore[method-assign]
        side_effect=AuthenticationRequiredError("safe marker")
    )

    with pytest.raises(AuthenticationRequiredError) as caught:
        await MonarchReadAdapter(client).get_accounts()

    assert caught.value.__cause__ is None


@pytest.mark.asyncio
async def test_schema_drift_fails_closed() -> None:
    client = FakeReadClient()
    client.transactions_response = {"transactions": []}

    with pytest.raises(UpstreamSchemaError):
        await MonarchReadAdapter(client).get_transactions()


def test_build_authenticated_client_requires_keychain_session() -> None:
    class EmptyStore:
        def load_session(self) -> None:
            return None

    with pytest.raises(AuthenticationRequiredError):
        build_authenticated_client(store=EmptyStore())  # type: ignore[arg-type]


def test_build_authenticated_client_sets_only_validated_cookies(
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

    result = build_authenticated_client(store=Store())  # type: ignore[arg-type]

    assert result is fake_client
    fake_client.set_cookies.assert_called_once_with({"session_id": "session", "csrftoken": "csrf"})
