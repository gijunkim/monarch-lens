from __future__ import annotations

import pytest

from monarch_lens.mcp.server import (
    MAX_ANALYTICS_MONTHS,
    MAX_SPENDING_CATEGORIES,
    MAX_SUBSCRIPTION_CANDIDATES,
    MAX_SYNC_MONTHS,
    MAX_TRANSACTIONS,
    SERVER_NAME,
    create_server,
)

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
    assert "strictly read-only" in instructions
    assert "Never provide credentials" in instructions
    assert "bounded" in instructions
    assert "local encrypted SQLCipher store" in instructions
    assert {tool.name for tool in tools} == EXPECTED_TOOLS
    assert all(tool.annotations is not None for tool in tools)
    assert all(tool.annotations.destructiveHint is False for tool in tools if tool.annotations)
    sync_annotations = tools_by_name["monarch_sync"].annotations
    status_annotations = tools_by_name["monarch_get_sync_status"].annotations
    assert sync_annotations is not None
    assert status_annotations is not None
    assert sync_annotations.readOnlyHint is False
    assert sync_annotations.destructiveHint is False
    assert sync_annotations.idempotentHint is True
    assert sync_annotations.openWorldHint is True
    assert all(
        tool.annotations.readOnlyHint is True
        for tool in tools
        if tool.name
        not in {
            "monarch_sync",
            "monarch_prepare_budget_proposal",
        }
        and tool.annotations is not None
    )
    assert status_annotations.openWorldHint is False
    proposal_prepare_annotations = tools_by_name["monarch_prepare_budget_proposal"].annotations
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

    limit_schema = tools["monarch_get_transactions"].inputSchema["properties"]["limit"]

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

    months_schema = tools["monarch_sync"].inputSchema["properties"]["months"]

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

    baseline_months = tools["monarch_get_baseline"].inputSchema["properties"]["months"]
    spending = tools["monarch_get_spending_details"].inputSchema["properties"]
    subscriptions = tools["monarch_get_subscription_review"].inputSchema["properties"]
    metric = tools["monarch_get_metric_details"].inputSchema["properties"]["metric"]

    assert baseline_months["minimum"] == 1
    assert baseline_months["maximum"] == MAX_ANALYTICS_MONTHS
    assert spending["limit"]["maximum"] == MAX_SPENDING_CATEGORIES
    assert subscriptions["limit"]["maximum"] == MAX_SUBSCRIPTION_CANDIDATES
    assert metric["enum"] == ["cash_flow_savings_rate", "wealth_building_rate", "net_worth"]
    for name in (
        "monarch_get_baseline",
        "monarch_get_metric_details",
        "monarch_get_investment_snapshot",
        "monarch_get_weekly_review",
        "monarch_get_monthly_close",
        "monarch_get_spending_details",
        "monarch_get_subscription_review",
    ):
        annotations = tools[name].annotations
        assert annotations is not None
        assert annotations.readOnlyHint is True
        assert annotations.openWorldHint is False


@pytest.mark.asyncio
async def test_no_mutation_is_registered() -> None:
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


async def test_milestone_read_boundaries_and_parameters():
    from monarch_lens.mcp.registry import TOOL_REGISTRY, Effect

    tools = {tool.name: tool for tool in await create_server().list_tools()}
    dual = {
        "monarch_search_transactions",
        "monarch_get_cashflow",
        "monarch_get_recurring",
        "monarch_get_tags",
    }
    assert len(tools) == len(TOOL_REGISTRY) == 27
    assert {name for name, spec in TOOL_REGISTRY.items() if spec.effect == Effect.LOCAL_WRITE} == {
        "monarch_sync",
        "monarch_prepare_budget_proposal",
    }
    for name, tool in tools.items():
        params = tool.inputSchema["properties"]
        assert not set(params).intersection(
            {
                "email",
                "password",
                "token",
                "cookie",
                "cookies",
                "device_uuid",
                "mfa_code",
                "policy",
                "path",
            }
        )
        if name in dual:
            assert params["source"]["default"] == "local"
            assert params["source"]["enum"] == ["local", "live"]
            assert TOOL_REGISTRY[name].effect == Effect.LOCAL_READ
            assert tool.annotations.openWorldHint is True
        else:
            assert "source" not in params
    for name in (
        "monarch_get_brief",
        "monarch_get_goals",
        "monarch_get_card_benefits",
        "monarch_get_diagnostics",
    ):
        assert tools[name].annotations.openWorldHint is False


@pytest.mark.parametrize(
    "key",
    [
        "accountId",
        "merchant_ids",
        "transaction_id",
        "id",
        "idToken",
        "device_uuid",
        "password",
        "cookies",
        "session_token",
    ],
)
def test_analytics_rejects_nested_sensitive_fields(key):
    from monarch_lens.mcp.serialize import _safe_analytics_payload, _UnsafeAdapterResultError

    with pytest.raises(_UnsafeAdapterResultError):
        _safe_analytics_payload({"items": [{key: "discard"}]})


def test_history_bound_does_not_expand_other_reports():
    from monarch_lens.mcp.serialize import _safe_analytics_payload, _UnsafeAdapterResultError

    assert len(_safe_analytics_payload({"points": [{}] * 366})["points"]) == 366
    for payload in (
        {"points": [{}] * 367},
        {"items": [{}] * 201},
        {"items": [{"points": [{}] * 201}]},
    ):
        with pytest.raises(_UnsafeAdapterResultError):
            _safe_analytics_payload(payload)
