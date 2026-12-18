from datetime import date, timedelta
from unittest.mock import AsyncMock

import pytest
from mcp.server.fastmcp.exceptions import ToolError
from monarchmoney import MonarchMoney

from monarch_lens.auth.community import HardenedMonarchClient
from monarch_lens.mcp.server import create_server
from monarch_lens.monarch.adapter import MonarchReadAdapter
from tests.unit.test_mcp_facade import call
from tests.unit.test_monarch_adapter import transaction_fixture


@pytest.fixture
def live():
    client = HardenedMonarchClient(timeout=1)
    client._client = AsyncMock(spec=MonarchMoney)
    return client._client, create_server(adapter_factory=lambda: MonarchReadAdapter(client))


async def test_live_search_and_inventory(live):
    upstream, server = live
    upstream.get_accounts.return_value = {
        "accounts": [{"id": "account-1", "displayName": "Checking"}]
    }
    upstream.get_transaction_categories.return_value = {
        "categories": [{"id": "category-1", "name": "Groceries"}]
    }
    upstream.get_transaction_tags.return_value = {
        "householdTransactionTags": [
            {"id": "tag-1", "name": "Shared", "transactionCount": 5, "token": "discard"}
        ]
    }
    upstream.get_transactions.return_value = {
        "allTransactions": {"results": [transaction_fixture()], "totalCount": 4}
    }
    request = {"offset": 3, "limit": 1, "search": "Store"}
    inventory = await call(server, "monarch_get_transactions", request)
    assert inventory["truncated"] is False
    assert upstream.get_transactions.await_args.kwargs["offset"] == 3
    assert upstream.get_transactions.await_args.kwargs["search"] == "Store"
    result = await call(
        server,
        "monarch_search_transactions",
        dict(
            request,
            source="live",
            category="gro",
            account="CHECK",
            tag="hare",
            is_pending=False,
            is_recurring=True,
            needs_review=True,
        ),
    )
    assert result["count"] == 1 and result["next_offset"] is None
    assert result["items"][0]["tags"] == ["Shared"]
    assert all(
        s not in repr(result)
        for s in (
            "never-return",
            "private note",
            "transaction-1",
            "account-1",
            "category-1",
            "tag-1",
            "merchant-1",
        )
    )
    upstream.get_transactions.assert_awaited_with(
        **request,
        account_ids=["account-1"],
        category_ids=["category-1"],
        tag_ids=["tag-1"],
        start_date=None,
        end_date=None,
        is_recurring=True,
        is_pending=False,
        needs_review=True,
        transaction_visibility="all_transactions",
    )
    missing = await call(server, "monarch_search_transactions", {"source": "live", "tag": "absent"})
    assert missing["count"] == 0 and upstream.get_transactions.await_count == 2
    tags = await call(server, "monarch_get_tags", {"source": "live"})
    assert tags["report"]["items"] == [{"name": "Shared", "transaction_count": 5}]


async def test_history_order_cap_signed_balances_unique_labels(live):
    upstream, server = live
    days = [(date(2024, 1, 1) + timedelta(days=i)).isoformat() for i in range(367)]
    upstream.get_aggregate_snapshots.return_value = {
        "aggregateSnapshots": [
            {"date": days[i], "balance": i, "id": "discard"} for i in reversed(range(367))
        ]
    }
    result = (
        await call(
            server, "monarch_get_net_worth_history", {"start_date": days[0], "end_date": days[-1]}
        )
    )["report"]
    assert len(result["points"]) == 366 and result["truncated"]
    assert result["points"][0]["date"] == days[1]
    assert result["summary"] == dict(
        start="1", end="366", high="366", low="1", change="365", change_percent="36500.00"
    )
    upstream.get_aggregate_snapshots.assert_awaited_once_with(start_date=days[0], end_date=days[-1])
    upstream.get_accounts.return_value = {"accounts": [{"displayName": "Demo", "id": "discard"}]}
    upstream.get_account_history.return_value = {
        "account": {"credential": "discard"},
        "snapshots": [
            {"date": days[0], "signedBalance": "0"},
            {"date": days[1], "signedBalance": "-7"},
        ],
    }
    for selector in ({"account_id": "discard"}, {"account_label": "dEMo"}):
        history = await call(server, "monarch_get_account_history", selector)
        assert "discard" not in repr(history)
        assert history["report"]["summary"]["change_percent"] is None
        assert history["report"]["points"][1]["balance"] == "-7"
        upstream.get_account_history.assert_awaited_with(account_id="discard")
    upstream.get_accounts.return_value["accounts"] *= 2
    for args in (
        {},
        {"account_label": "Demo"},
        {"account_label": "De"},
        {"account_id": "discard", "account_label": "Demo"},
    ):
        assert not (await call(server, "monarch_get_account_history", args))["ok"]
    assert upstream.get_account_history.await_count == 2


async def test_live_budgets_recurring_cashflow(live):
    upstream, server = live
    period = {"start_date": "2026-03-01", "end_date": "2026-03-31"}
    hidden = {"id": "discard", "notes": "discard", "token": "discard"}
    category = {**hidden, "name": "Demo"}
    month = {
        "month": "2026-03-01",
        "plannedCashFlowAmount": 22,
        "actualAmount": 10,
        "remainingAmount": 14,
        "previousMonthRolloverAmount": 2,
    }
    upstream.get_budgets.return_value = {
        "budgetData": {
            "monthlyAmountsByCategory": [{"category": hidden, "monthlyAmounts": [month]}],
            "totalsByMonth": [{"month": month["month"], "totalExpenses": {"plannedAmount": 22}}],
        },
        "categoryGroups": [{"id": "group", "categories": [category]}],
    }
    budget = await call(server, "monarch_get_budgets", period)
    item = budget["report"]["items"][0]
    assert [item[k] for k in ("label", "planned", "actual", "remaining", "rollover")] == [
        "Demo",
        "22",
        "10",
        "14",
        "2",
    ]
    upstream.get_budgets.assert_awaited_once_with(**period)
    upstream.get_cashflow_summary.return_value = {
        "summary": [
            {
                "summary": {
                    **hidden,
                    "sumIncome": 40,
                    "sumExpense": -10,
                    "savings": 30,
                    "savingsRate": 0.75,
                }
            }
        ]
    }
    cash = await call(server, "monarch_get_cashflow", dict(period, source="live"))
    assert cash["report"]["savings"] == "30"
    upstream.get_cashflow_summary.assert_awaited_once_with(**period)
    stream = {
        "stream": {**hidden, "merchant": category, "frequency": "monthly", "amount": -5},
        "category": category,
    }
    upstream.get_recurring_transaction_streams.return_value = {
        "recurringTransactionStreams": [stream] * 101
    }
    upstream.get_recurring_transactions.return_value = {
        "recurringTransactionItems": [
            {**stream, "transactionId": "discard", "date": period["end_date"]}
        ]
    }
    recurring = await call(server, "monarch_get_recurring", dict(period, source="live"))
    assert recurring["report"]["streams"]["count"] == 100
    assert recurring["report"]["transactions"]["items"][0]["merchant"] == "Demo"
    upstream.get_recurring_transactions.assert_awaited_once_with(**period)
    assert "discard" not in repr((budget, cash, recurring))
    upstream.get_budgets.side_effect = RuntimeError("discard")
    failure = await call(server, "monarch_get_budgets", {})
    assert not failure["ok"] and "discard" not in repr(failure)


@pytest.mark.parametrize(
    ("name", "args"),
    [
        ("search_transactions", {"offset": -1}),
        ("get_transactions", {"offset": True}),
        ("search_transactions", {"limit": 101}),
        ("search_transactions", {"needs_review": 1}),
        ("get_tags", {"source": "both"}),
        ("get_diagnostics", {"months": 25}),
        ("get_diagnostics", {"limit": 51}),
        ("get_brief", {"month": "2026-13"}),
    ],
)
async def test_schema_bounds(live, name, args):
    with pytest.raises(ToolError):
        await call(live[1], "monarch_" + name, args)


async def test_pinned_account_history_unwraps_snapshots_without_identifiers():
    client = HardenedMonarchClient(timeout=1)
    client._client.gql_call = AsyncMock(
        return_value={
            "account": {"displayName": "Synthetic Account"},
            "snapshots": [{"date": "2026-03-01", "signedBalance": -22}],
        }
    )
    server = create_server(adapter_factory=lambda: MonarchReadAdapter(client))
    result = await call(server, "monarch_get_account_history", {"account_id": "source-hidden"})
    assert result["report"]["points"] == [{"date": "2026-03-01", "balance": "-22"}]
    assert "source-hidden" not in repr(result) and "Synthetic Account" not in repr(result)
