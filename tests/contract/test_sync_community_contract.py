"""Pinned upstream contracts used only by the internal sync adapter."""

from __future__ import annotations

import inspect
from importlib.metadata import version

from monarchmoney import MonarchMoney  # type: ignore[import-untyped]


def test_pinned_transaction_pagination_contract() -> None:
    assert version("monarchmoneycommunity") == "1.7.1"

    signature = inspect.signature(MonarchMoney.get_transactions)
    assert signature.parameters["limit"].default == 100
    assert signature.parameters["offset"].default == 0
    assert signature.parameters["start_date"].default is None
    assert signature.parameters["end_date"].default is None
    assert signature.parameters["transaction_visibility"].default is None

    source = inspect.getsource(MonarchMoney.get_transactions)
    for required_fragment in {
        "results(offset: $offset, limit: $limit, orderBy: $orderBy)",
        '"orderBy": "date"',
        '"transactionVisibility"',
        "totalCount",
        "createdAt",
        "updatedAt",
        "plaidName",
        "hideFromReports",
    }:
        assert required_fragment in source


def test_pinned_account_and_category_sync_fields() -> None:
    account_source = inspect.getsource(MonarchMoney.get_accounts)
    for required_field in {
        "isAsset",
        "hideTransactionsFromReports",
        "includeInNetWorth",
        "includeBalanceInNetWorth",
        "isManual",
        "holdingsCount",
        "createdAt",
        "updatedAt",
    }:
        assert required_field in account_source

    category_signature = inspect.signature(MonarchMoney.get_transaction_categories)
    assert tuple(category_signature.parameters) == ("self",)
    category_source = inspect.getsource(MonarchMoney.get_transaction_categories)
    for required_field in {
        "categories",
        "systemCategory",
        "isSystemCategory",
        "isDisabled",
        "createdAt",
        "updatedAt",
        "group",
    }:
        assert required_field in category_source


def test_pinned_holding_contract() -> None:
    holding_signature = inspect.signature(MonarchMoney.get_account_holdings)
    assert tuple(holding_signature.parameters) == ("self", "account_id")

    holding_source = inspect.getsource(MonarchMoney.get_account_holdings)
    for required_field in {
        "aggregateHoldings",
        "quantity",
        "basis",
        "totalValue",
        "lastSyncedAt",
        "holdings",
        "security",
        "currentPrice",
        "currentPriceUpdatedAt",
    }:
        assert required_field in holding_source
    assert '"includeHiddenHoldings": True' in holding_source


def test_hardened_client_has_only_login_and_read_endpoints() -> None:
    from monarch_lens.auth.community import HardenedMonarchClient

    public = {
        name
        for name, fn in inspect.getmembers(HardenedMonarchClient, inspect.iscoroutinefunction)
        if not name.startswith("_")
    }
    assert public == {
        "login",
        "get_transaction_tags",
        "get_account_history",
        "get_aggregate_snapshots",
        "get_budgets",
        "get_cashflow_summary",
        "get_recurring_transactions",
        "get_recurring_transaction_streams",
        "get_accounts",
        "get_transactions",
        "get_transaction_categories",
        "get_account_holdings",
    }
