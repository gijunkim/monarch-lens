from __future__ import annotations

import pytest

from money_agent.mcp.server import (
    MAX_ANALYTICS_MONTHS,
    MAX_SPENDING_CATEGORIES,
    MAX_SUBSCRIPTION_CANDIDATES,
    MAX_SYNC_MONTHS,
    MAX_TRANSACTIONS,
    SERVER_NAME,
    create_server,
)

EXPECTED_TOOLS = {
    "money_check_auth",
    "money_get_accounts",
    "money_get_baseline",
    "money_get_investment_snapshot",
    "money_get_weekly_review",
    "money_get_monthly_close",
    "money_get_proposal",
    "money_get_metric_details",
    "money_get_spending_details",
    "money_get_subscription_review",
    "money_get_sync_status",
    "money_get_status",
    "money_get_transactions",
    "money_list_proposals",
    "money_prepare_budget_proposal",
    "money_sync",
}


@pytest.mark.asyncio
async def test_mcp_exposes_exact_safety_gated_tool_surface() -> None:
    server = create_server(
        adapter_factory=lambda: None,  # type: ignore[arg-type,return-value]
        auth_checker=lambda: {"authenticated": False},
    )

    tools = await server.list_tools()
    tools_by_name = {tool.name: tool for tool in tools}

    assert server.name == SERVER_NAME
    instructions = server.instructions
    assert isinstance(instructions, str)
    assert "Monarch read-only" in instructions
    assert "Never provide credentials" in instructions
    assert "bounded" in instructions
    assert "local encrypted SQLCipher store" in instructions
    assert {tool.name for tool in tools} == EXPECTED_TOOLS
    assert all(tool.annotations is not None for tool in tools)
    assert all(tool.annotations.destructiveHint is False for tool in tools if tool.annotations)
    sync_annotations = tools_by_name["money_sync"].annotations
    status_annotations = tools_by_name["money_get_sync_status"].annotations
    assert sync_annotations is not None
    assert status_annotations is not None
    assert sync_annotations.readOnlyHint is False
    assert sync_annotations.destructiveHint is False
    assert sync_annotations.idempotentHint is True
    assert sync_annotations.openWorldHint is True
    assert all(
        tool.annotations.readOnlyHint is True
        for tool in tools
        if tool.name not in {"money_sync", "money_prepare_budget_proposal"}
        and tool.annotations is not None
    )
    assert status_annotations.openWorldHint is False
    proposal_prepare_annotations = tools_by_name["money_prepare_budget_proposal"].annotations
    assert proposal_prepare_annotations is not None
    assert proposal_prepare_annotations.readOnlyHint is False
    assert proposal_prepare_annotations.openWorldHint is False


@pytest.mark.asyncio
async def test_transaction_schema_declares_hard_limit() -> None:
    server = create_server(
        adapter_factory=lambda: None,  # type: ignore[arg-type,return-value]
        auth_checker=lambda: {"authenticated": False},
    )
    tools = {tool.name: tool for tool in await server.list_tools()}

    limit_schema = tools["money_get_transactions"].inputSchema["properties"]["limit"]

    assert limit_schema["minimum"] == 1
    assert limit_schema["maximum"] == MAX_TRANSACTIONS
    assert limit_schema["default"] <= MAX_TRANSACTIONS


@pytest.mark.asyncio
async def test_sync_schema_declares_strict_bounded_months() -> None:
    server = create_server(
        adapter_factory=lambda: None,  # type: ignore[arg-type,return-value]
        auth_checker=lambda: {"authenticated": False},
    )
    tools = {tool.name: tool for tool in await server.list_tools()}

    months_schema = tools["money_sync"].inputSchema["properties"]["months"]

    assert months_schema["type"] == "integer"
    assert months_schema["minimum"] == 1
    assert months_schema["maximum"] == MAX_SYNC_MONTHS
    assert months_schema["default"] == MAX_SYNC_MONTHS


@pytest.mark.asyncio
async def test_analytics_schemas_are_strictly_bounded_and_read_only() -> None:
    server = create_server(
        adapter_factory=lambda: None,  # type: ignore[arg-type,return-value]
        auth_checker=lambda: {"authenticated": False},
    )
    tools = {tool.name: tool for tool in await server.list_tools()}

    baseline_months = tools["money_get_baseline"].inputSchema["properties"]["months"]
    spending = tools["money_get_spending_details"].inputSchema["properties"]
    subscriptions = tools["money_get_subscription_review"].inputSchema["properties"]
    metric = tools["money_get_metric_details"].inputSchema["properties"]["metric"]

    assert baseline_months["minimum"] == 1
    assert baseline_months["maximum"] == MAX_ANALYTICS_MONTHS
    assert spending["limit"]["maximum"] == MAX_SPENDING_CATEGORIES
    assert subscriptions["limit"]["maximum"] == MAX_SUBSCRIPTION_CANDIDATES
    assert metric["enum"] == ["cash_flow_savings_rate", "wealth_building_rate", "net_worth"]
    for name in (
        "money_get_baseline",
        "money_get_metric_details",
        "money_get_investment_snapshot",
        "money_get_weekly_review",
        "money_get_monthly_close",
        "money_get_spending_details",
        "money_get_subscription_review",
    ):
        annotations = tools[name].annotations
        assert annotations is not None
        assert annotations.readOnlyHint is True
        assert annotations.openWorldHint is False


@pytest.mark.asyncio
async def test_no_write_delete_login_logout_or_refresh_tool_is_registered() -> None:
    server = create_server(
        adapter_factory=lambda: None,  # type: ignore[arg-type,return-value]
        auth_checker=lambda: {"authenticated": False},
    )
    tool_names = {tool.name.casefold() for tool in await server.list_tools()}

    forbidden_terms = {
        "apply",
        "create",
        "delete",
        "edit",
        "login",
        "logout",
        "refresh",
        "set",
        "trade",
        "transfer",
        "update",
        "write",
    }

    assert not any(term in tool_name for term in forbidden_terms for tool_name in tool_names)
