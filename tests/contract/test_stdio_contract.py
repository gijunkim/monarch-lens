from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

EXPECTED_TOOLS = {
    "monarch_search_transactions",
    "monarch_get_budgets",
    "monarch_get_cashflow",
    "monarch_get_net_worth_history",
    "monarch_get_account_history",
    "monarch_get_recurring",
    "monarch_get_tags",
    "monarch_get_diagnostics",
    "monarch_get_brief",
    "monarch_get_goals",
    "monarch_get_card_benefits",
    "monarch_check_auth",
    "monarch_get_accounts",
    "monarch_get_baseline",
    "monarch_get_investment_snapshot",
    "monarch_get_weekly_review",
    "monarch_get_monthly_close",
    "monarch_get_proposal",
    "monarch_get_metric_details",
    "monarch_get_spending_details",
    "monarch_get_subscription_review",
    "monarch_get_sync_status",
    "monarch_get_status",
    "monarch_get_transactions",
    "monarch_list_proposals",
    "monarch_prepare_budget_proposal",
    "monarch_sync",
}


@pytest.mark.asyncio
async def test_installed_stdio_server_initializes_with_exact_safe_surface(tmp_path: Path) -> None:
    command = Path(sys.executable).parent / "monarch-lens-mcp"
    assert command.is_file()

    parameters = StdioServerParameters(command=str(command), args=[], cwd=tmp_path)
    async with asyncio.timeout(10):
        async with stdio_client(parameters) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                response = await session.list_tools()

    assert {tool.name for tool in response.tools} == EXPECTED_TOOLS
    assert all(
        tool.annotations is not None and tool.annotations.destructiveHint is False
        for tool in response.tools
    )
    annotations = {
        tool.name: tool.annotations for tool in response.tools if tool.annotations is not None
    }
    assert annotations["monarch_sync"].readOnlyHint is False
    assert annotations["monarch_sync"].idempotentHint is True
    assert annotations["monarch_sync"].openWorldHint is True
    assert all(
        annotation.readOnlyHint is True
        for name, annotation in annotations.items()
        if name
        not in {
            "monarch_sync",
            "monarch_prepare_budget_proposal",
        }
    )
