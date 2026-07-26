from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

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
async def test_installed_stdio_server_initializes_with_exact_safe_surface() -> None:
    command = Path(sys.executable).parent / "money-agent-mcp"
    assert command.is_file()

    parameters = StdioServerParameters(command=str(command), args=[])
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
    assert annotations["money_sync"].readOnlyHint is False
    assert annotations["money_sync"].idempotentHint is True
    assert annotations["money_sync"].openWorldHint is True
    assert all(
        annotation.readOnlyHint is True
        for name, annotation in annotations.items()
        if name not in {"money_sync", "money_prepare_budget_proposal"}
    )
