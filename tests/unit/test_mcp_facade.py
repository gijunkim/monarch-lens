from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, date, datetime

import pytest
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError

from monarch_lens.auth import AuthenticationRequiredError
from monarch_lens.mcp.server import create_server
from monarch_lens.storage import SyncEntityCounts, SyncRunStatus
from monarch_lens.storage.errors import StorageError
from monarch_lens.storage.repository import RunState
from monarch_lens.sync import HistoricalSyncError


class FakeAdapter:
    def __init__(
        self,
        *,
        accounts: Mapping[str, object] | None = None,
        transactions: Mapping[str, object] | None = None,
        failure: Exception | None = None,
    ) -> None:
        self.accounts = accounts or {"items": [], "count": 0}
        self.transactions = transactions or {"items": [], "count": 0, "total_count": 0}
        self.failure = failure
        self.transaction_calls: list[dict[str, object]] = []

    async def get_accounts(self) -> Mapping[str, object]:
        if self.failure is not None:
            raise self.failure
        return self.accounts

    async def get_transactions(
        self,
        *,
        limit: int,
        start_date: str | None,
        end_date: str | None,
    ) -> Mapping[str, object]:
        self.transaction_calls.append(
            {
                "limit": limit,
                "start_date": start_date,
                "end_date": end_date,
            }
        )
        if self.failure is not None:
            raise self.failure
        return self.transactions


def sync_status(
    *,
    run_id: str = "run-1",
    status: RunState = "succeeded",
    failure_code: str | None = None,
    retry_of_run_id: str | None = "prior-run-must-not-escape",
) -> SyncRunStatus:
    observed_at = datetime(2026, 7, 26, 12, tzinfo=UTC)
    return SyncRunStatus(
        run_id=run_id,
        kind="full",
        status=status,
        range_start=date(2024, 8, 1),
        range_end=date(2026, 7, 26),
        snapshot_at=observed_at,
        started_at=observed_at,
        heartbeat_at=observed_at,
        finished_at=observed_at if status in {"succeeded", "failed", "abandoned"} else None,
        failure_code=failure_code,
        retry_of_run_id=retry_of_run_id,
        counts=(
            SyncEntityCounts(
                entity_kind="transaction",
                reported_count=42,
                fetched_count=42,
                unique_count=42,
                inserted_count=40,
                unchanged_count=2,
                page_count=4,
                reconciled=True,
            ),
        ),
    )


async def call(server: FastMCP, name: str, arguments: dict[str, object]) -> dict[str, object]:
    result = await server.call_tool(name, arguments)
    assert isinstance(result, tuple)
    structured_result = result[1]
    assert isinstance(structured_result, dict)
    return structured_result


@pytest.mark.asyncio
async def test_auth_and_status_do_not_create_adapter() -> None:
    factory_calls = 0

    def adapter_factory() -> FakeAdapter:
        nonlocal factory_calls
        factory_calls += 1
        return FakeAdapter()

    async def auth_checker() -> Mapping[str, object]:
        return {
            "authenticated": True,
            "auth_mode": "cookie",
            "session_version": 1,
            "session_token": "must-not-escape",
        }

    server = create_server(adapter_factory=adapter_factory, auth_checker=auth_checker)

    auth = await call(server, "monarch_check_auth", {})
    status = await call(server, "monarch_get_status", {})

    assert auth == {
        "ok": True,
        "authenticated": True,
        "live_verified": False,
        "auth_mode": "cookie",
        "session_version": 1,
    }
    assert status["mode"] == "monarch_read_only"
    assert status["live_verified"] is False
    assert status["writes_enabled"] is False
    assert status["monarch_writes_enabled"] is False
    assert status["local_encrypted_sync_enabled"] is True
    assert status["service"] == "Monarch Lens"
    assert factory_calls == 0
    assert "must-not-escape" not in repr((auth, status))


@pytest.mark.asyncio
async def test_sync_defaults_to_24_months_and_returns_payload_free_status() -> None:
    requested_months: list[int] = []

    async def runner(months: int) -> SyncRunStatus:
        requested_months.append(months)
        return sync_status()

    server = create_server(
        adapter_factory=lambda: FakeAdapter(),
        auth_checker=lambda: {"authenticated": True},
        sync_runner=runner,
        status_reader=lambda: (None, None),
    )

    result = await call(server, "monarch_sync", {})

    assert requested_months == [24]
    assert result["ok"] is True
    assert result["monarch_read_only"] is True
    assert result["local_store"] == "encrypted_sqlcipher"
    assert result["local_store_changed"] is True
    assert result["sync"] == {
        "run_id": "run-1",
        "kind": "full",
        "status": "succeeded",
        "range_start": "2024-08-01",
        "range_end": "2026-07-26",
        "snapshot_at": "2026-07-26T12:00:00+00:00",
        "started_at": "2026-07-26T12:00:00+00:00",
        "heartbeat_at": "2026-07-26T12:00:00+00:00",
        "finished_at": "2026-07-26T12:00:00+00:00",
        "failure_code": None,
        "counts": [
            {
                "entity_kind": "transaction",
                "reported_count": 42,
                "fetched_count": 42,
                "unique_count": 42,
                "inserted_count": 40,
                "updated_count": 0,
                "unchanged_count": 2,
                "missing_count": 0,
                "page_count": 4,
                "reconciled": True,
            }
        ],
    }
    assert "prior-run-must-not-escape" not in repr(result)
    assert "retry_of_run_id" not in repr(result)


@pytest.mark.asyncio
@pytest.mark.parametrize("coerced_months", [True, "12", 12.0, 0, 25])
async def test_sync_months_rejects_coercive_and_out_of_range_values(
    coerced_months: object,
) -> None:
    runner_calls = 0

    async def runner(months: int) -> SyncRunStatus:
        nonlocal runner_calls
        runner_calls += 1
        return sync_status()

    server = create_server(
        adapter_factory=lambda: FakeAdapter(),
        auth_checker=lambda: {"authenticated": True},
        sync_runner=runner,
        status_reader=lambda: (None, None),
    )

    with pytest.raises(ToolError):
        await server.call_tool("monarch_sync", {"months": coerced_months})

    assert runner_calls == 0


@pytest.mark.asyncio
async def test_sync_status_returns_latest_successful_counts_and_freshness() -> None:
    latest = sync_status(
        run_id="run-latest",
        status="failed",
        failure_code="upstream_timeout",
    )
    last_successful = sync_status(run_id="run-success")
    server = create_server(
        adapter_factory=lambda: FakeAdapter(),
        auth_checker=lambda: {"authenticated": True},
        sync_runner=lambda months: sync_status(),
        status_reader=lambda: (latest, last_successful),
    )

    result = await call(server, "monarch_get_sync_status", {})

    assert result["ok"] is True
    latest_result = result["latest"]
    successful_result = result["last_successful"]
    assert isinstance(latest_result, dict)
    assert isinstance(successful_result, dict)
    assert latest_result["run_id"] == "run-latest"
    assert latest_result["failure_code"] == "upstream_timeout"
    assert successful_result["run_id"] == "run-success"
    successful_counts = successful_result["counts"]
    assert isinstance(successful_counts, list)
    first_count = successful_counts[0]
    assert isinstance(first_count, dict)
    assert first_count["unique_count"] == 42
    assert result["freshness"] == {
        "latest_heartbeat_at": "2026-07-26T12:00:00+00:00",
        "last_successful_snapshot_at": "2026-07-26T12:00:00+00:00",
        "last_successful_finished_at": "2026-07-26T12:00:00+00:00",
        "last_successful_range_end": "2026-07-26",
    }
    assert "prior-run-must-not-escape" not in repr(result)


@pytest.mark.asyncio
async def test_sync_status_reports_never_synchronized_without_payloads() -> None:
    server = create_server(
        adapter_factory=lambda: FakeAdapter(),
        auth_checker=lambda: {"authenticated": True},
        sync_runner=lambda months: sync_status(),
        status_reader=lambda: (None, None),
    )

    result = await call(server, "monarch_get_sync_status", {})

    assert result == {
        "ok": True,
        "latest": None,
        "last_successful": None,
        "freshness": {
            "latest_heartbeat_at": None,
            "last_successful_snapshot_at": None,
            "last_successful_finished_at": None,
            "last_successful_range_end": None,
        },
    }


@pytest.mark.asyncio
async def test_phase_three_reports_are_local_only_bounded_and_identifier_safe() -> None:
    requested: list[tuple[str, object]] = []

    def baseline_runner(months: int) -> Mapping[str, object]:
        requested.append(("baseline", months))
        return {
            "as_of": "2026-07-26T12:00:00+00:00",
            "period": {"start_date": "2024-08-01", "end_date": "2026-07-26"},
            "metrics": [],
            "account_scope": [{"label": "Checking", "reason": "review_required"}],
        }

    def spending_runner(months: int, limit: int) -> Mapping[str, object]:
        requested.append(("spending", (months, limit)))
        return {"status": "provisional", "categories": []}

    def subscription_runner(months: int, limit: int) -> Mapping[str, object]:
        requested.append(("subscriptions", (months, limit)))
        return {"status": "provisional", "candidates": []}

    def metric_runner(metric: str, months: int) -> Mapping[str, object]:
        requested.append(("metric", (metric, months)))
        return {"metric": {"name": metric, "value": "0.2500"}}

    def investment_runner(months: int) -> Mapping[str, object]:
        requested.append(("investment", months))
        return {
            "status": "provisional",
            "holdings_available": True,
            "holding_count": 1,
            "holdings": [
                {
                    "account_label": "Synthetic Individual",
                    "ticker": "SYN",
                    "market_value": "1000.00",
                }
            ],
        }

    def budget_runner(months: int) -> Mapping[str, object]:
        requested.append(("budget", months))
        return {
            "proposal_id": "budget-synthetic",
            "proposal_state": "draft",
            "status": "provisional",
            "lines": [],
        }

    def weekly_runner() -> Mapping[str, object]:
        requested.append(("weekly", None))
        return {
            "review_type": "weekly",
            "status": "provisional",
            "period": {"start_date": "2026-07-20", "end_date": "2026-07-26"},
            "actions": [],
        }

    def monthly_runner() -> Mapping[str, object]:
        requested.append(("monthly_close", None))
        return {
            "review_type": "monthly_close",
            "status": "provisional",
            "period": {"start_date": "2026-06-01", "end_date": "2026-06-30"},
            "actions": [],
        }

    def proposal_list_runner(limit: int) -> list[Mapping[str, object]]:
        requested.append(("proposal_list", limit))
        return [{"proposal_id": "budget-synthetic", "proposal_state": "draft"}]

    def proposal_get_runner(proposal_id: str) -> Mapping[str, object] | None:
        requested.append(("proposal_get", proposal_id))
        return {"proposal_id": proposal_id, "proposal_state": "draft"}

    server = create_server(
        adapter_factory=lambda: FakeAdapter(),
        auth_checker=lambda: {"authenticated": True},
        baseline_runner=baseline_runner,
        spending_runner=spending_runner,
        subscription_runner=subscription_runner,
        metric_details_runner=metric_runner,
        investment_runner=investment_runner,
        weekly_review_runner=weekly_runner,
        monthly_close_runner=monthly_runner,
        budget_prepare_runner=budget_runner,
        proposal_list_runner=proposal_list_runner,
        proposal_get_runner=proposal_get_runner,
    )

    baseline = await call(server, "monarch_get_baseline", {})
    spending = await call(server, "monarch_get_spending_details", {"months": 6, "limit": 3})
    subscriptions = await call(
        server,
        "monarch_get_subscription_review",
        {"months": 12, "limit": 4},
    )
    metric = await call(
        server,
        "monarch_get_metric_details",
        {"metric": "net_worth", "months": 24},
    )
    investment = await call(server, "monarch_get_investment_snapshot", {"months": 12})
    budget = await call(server, "monarch_prepare_budget_proposal", {})
    weekly = await call(server, "monarch_get_weekly_review", {})
    monthly = await call(server, "monarch_get_monthly_close", {})
    proposals = await call(server, "monarch_list_proposals", {"limit": 2})
    proposal = await call(server, "monarch_get_proposal", {"proposal_id": "budget-synthetic"})

    assert requested == [
        ("baseline", 24),
        ("spending", (6, 3)),
        ("subscriptions", (12, 4)),
        ("metric", ("net_worth", 24)),
        ("investment", 12),
        ("budget", 12),
        ("weekly", None),
        ("monthly_close", None),
        ("proposal_list", 2),
        ("proposal_get", "budget-synthetic"),
    ]
    assert baseline["monarch_read_only"] is True
    assert baseline["report"] == {
        "as_of": "2026-07-26T12:00:00+00:00",
        "period": {"start_date": "2024-08-01", "end_date": "2026-07-26"},
        "metrics": [],
        "account_scope": [{"label": "Checking", "reason": "review_required"}],
    }
    assert spending["report"] == {"status": "provisional", "categories": []}
    assert subscriptions["report"] == {"status": "provisional", "candidates": []}
    assert metric["report"] == {"metric": {"name": "net_worth", "value": "0.2500"}}
    assert investment["report"] == {
        "status": "provisional",
        "holdings_available": True,
        "holding_count": 1,
        "holdings": [
            {
                "account_label": "Synthetic Individual",
                "ticker": "SYN",
                "market_value": "1000.00",
            }
        ],
    }
    assert budget["monarch_read_only"] is True
    assert budget["local_store_changed"] is True
    assert budget["proposal"]["proposal_id"] == "budget-synthetic"
    assert weekly["report"]["review_type"] == "weekly"
    assert monthly["report"]["review_type"] == "monthly_close"
    assert proposals["proposals"] == [
        {"proposal_id": "budget-synthetic", "proposal_state": "draft"}
    ]
    assert proposal["proposal"]["proposal_id"] == "budget-synthetic"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("monarch_get_baseline", {"months": True}),
        ("monarch_prepare_budget_proposal", {"months": True}),
        ("monarch_get_spending_details", {"months": "12"}),
        ("monarch_get_subscription_review", {"limit": 0}),
        ("monarch_get_metric_details", {"metric": "unbounded_metric"}),
        ("monarch_get_investment_snapshot", {"months": True}),
    ],
)
async def test_phase_three_report_inputs_are_strictly_bounded(
    tool: str,
    arguments: dict[str, object],
) -> None:
    server = create_server(
        adapter_factory=lambda: FakeAdapter(),
        auth_checker=lambda: {"authenticated": True},
        baseline_runner=lambda months: {"months": months},
        spending_runner=lambda months, limit: {"months": months, "limit": limit},
        subscription_runner=lambda months, limit: {"months": months, "limit": limit},
        metric_details_runner=lambda metric, months: {"metric": metric, "months": months},
    )

    with pytest.raises(ToolError):
        await server.call_tool(tool, arguments)


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["id", "ID", "transaction_id", "userId", "any-id"])
async def test_report_payloads_fail_closed_on_source_identifiers(field: str) -> None:
    secret_identifier = "private-transaction-identifier"
    server = create_server(
        adapter_factory=lambda: FakeAdapter(),
        auth_checker=lambda: {"authenticated": True},
        baseline_runner=lambda months: {"nested": [{field: secret_identifier}], "months": months},
    )

    result = await call(server, "monarch_get_baseline", {})

    assert result["error"] == {
        "code": "internal_error",
        "message": "Monarch Lens could not complete the request safely.",
    }
    assert secret_identifier not in repr(result)


@pytest.mark.asyncio
async def test_investment_report_fails_closed_on_holding_or_security_identifiers() -> None:
    secret_identifier = "private-holding-identifier"
    server = create_server(
        adapter_factory=lambda: FakeAdapter(),
        auth_checker=lambda: {"authenticated": True},
        investment_runner=lambda months: {
            "holding_id": secret_identifier,
            "security_id": f"security-{months}",
        },
    )

    result = await call(server, "monarch_get_investment_snapshot", {})

    assert result["error"] == {
        "code": "internal_error",
        "message": "Monarch Lens could not complete the request safely.",
    }
    assert secret_identifier not in repr(result)


@pytest.mark.asyncio
async def test_sync_failure_code_is_type_mapped_without_exception_text() -> None:
    async def runner(months: int) -> SyncRunStatus:
        del months
        raise HistoricalSyncError("reconciliation_failed")

    server = create_server(
        adapter_factory=lambda: FakeAdapter(),
        auth_checker=lambda: {"authenticated": True},
        sync_runner=runner,
        status_reader=lambda: (None, None),
    )

    result = await call(server, "monarch_sync", {"months": 3})

    assert result == {
        "ok": False,
        "error": {
            "code": "reconciliation_failed",
            "message": "Sync stopped because Monarch source pages could not be reconciled.",
        },
    }


@pytest.mark.asyncio
async def test_sync_and_status_exception_secrets_are_never_returned() -> None:
    secret = "session-cookie=sync-secret account-id=private-id"

    async def failing_runner(months: int) -> SyncRunStatus:
        del months
        raise RuntimeError(secret)

    runner_server = create_server(
        adapter_factory=lambda: FakeAdapter(),
        auth_checker=lambda: {"authenticated": True},
        sync_runner=failing_runner,
        status_reader=lambda: (None, None),
    )

    def failing_status_reader() -> tuple[SyncRunStatus | None, SyncRunStatus | None]:
        raise StorageError(secret)

    status_server = create_server(
        adapter_factory=lambda: FakeAdapter(),
        auth_checker=lambda: {"authenticated": True},
        sync_runner=lambda months: sync_status(),
        status_reader=failing_status_reader,
    )

    sync_result = await call(runner_server, "monarch_sync", {})
    status_result = await call(status_server, "monarch_get_sync_status", {})

    sync_error = sync_result["error"]
    status_error = status_result["error"]
    assert isinstance(sync_error, dict)
    assert isinstance(status_error, dict)
    assert sync_error["code"] == "internal_error"
    assert status_error["code"] == "storage_unavailable"
    assert secret not in repr((sync_result, status_result))


@pytest.mark.asyncio
async def test_accounts_are_sanitized_and_bounded() -> None:
    raw_items = [
        {
            "id": f"account-{index}",
            "name": "Checking",
            "session_cookie": f"secret-{index}",
            "accessToken": f"other-secret-{index}",
        }
        for index in range(125)
    ]
    adapter = FakeAdapter(accounts={"items": raw_items, "count": 125})
    server = create_server(
        adapter_factory=lambda: adapter,
        auth_checker=lambda: {"authenticated": True},
    )

    result = await call(server, "monarch_get_accounts", {})

    assert result["ok"] is True
    assert result["count"] == 100
    assert result["total_count"] == 125
    assert result["truncated"] is True
    assert isinstance(result["items"], list)
    assert all("session_cookie" not in item for item in result["items"])
    assert all("accessToken" not in item for item in result["items"])
    assert "secret-" not in repr(result)


@pytest.mark.asyncio
async def test_transactions_forward_dates_and_enforce_requested_limit() -> None:
    adapter = FakeAdapter(
        transactions={
            "items": [{"id": f"transaction-{index}"} for index in range(8)],
            "count": 8,
            "total_count": 23,
        }
    )
    server = create_server(
        adapter_factory=lambda: adapter,
        auth_checker=lambda: {"authenticated": True},
    )

    result = await call(
        server,
        "monarch_get_transactions",
        {
            "limit": 3,
            "start_date": "2026-01-01",
            "end_date": "2026-01-31",
        },
    )

    assert result == {
        "ok": True,
        "items": [
            {"id": "transaction-0"},
            {"id": "transaction-1"},
            {"id": "transaction-2"},
        ],
        "count": 3,
        "total_count": 23,
        "truncated": True,
    }
    assert adapter.transaction_calls == [
        {
            "limit": 3,
            "start_date": "2026-01-01",
            "end_date": "2026-01-31",
        }
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("coerced_limit", [True, "2", 2.0])
async def test_transaction_limit_rejects_coercive_json_types(
    coerced_limit: object,
) -> None:
    adapter = FakeAdapter()
    server = create_server(
        adapter_factory=lambda: adapter,
        auth_checker=lambda: {"authenticated": True},
    )

    with pytest.raises(ToolError):
        await server.call_tool(
            "monarch_get_transactions",
            {"limit": coerced_limit},
        )

    assert adapter.transaction_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("start_date", "end_date", "code"),
    [
        ("2026-02-30", None, "invalid_date"),
        ("07/26/2026", None, "invalid_date"),
        ("2026-02-01", None, "incomplete_date_range"),
        (None, "2026-02-01", "incomplete_date_range"),
        ("2026-02-02", "2026-02-01", "invalid_date_range"),
    ],
)
async def test_invalid_dates_fail_before_adapter_creation(
    start_date: str | None,
    end_date: str | None,
    code: str,
) -> None:
    factory_calls = 0

    def adapter_factory() -> FakeAdapter:
        nonlocal factory_calls
        factory_calls += 1
        return FakeAdapter()

    server = create_server(
        adapter_factory=adapter_factory,
        auth_checker=lambda: {"authenticated": True},
    )

    result = await call(
        server,
        "monarch_get_transactions",
        {"limit": 10, "start_date": start_date, "end_date": end_date},
    )

    assert result["ok"] is False
    assert result["error"] == {
        "code": code,
        "message": (
            "start_date must not be after end_date."
            if code == "invalid_date_range"
            else (
                "start_date and end_date must be provided together."
                if code == "incomplete_date_range"
                else "Dates must be valid calendar dates in YYYY-MM-DD format."
            )
        ),
    }
    assert factory_calls == 0


@pytest.mark.asyncio
async def test_adapter_exception_text_is_never_returned() -> None:
    secret = "session-cookie=highly-sensitive"
    adapter = FakeAdapter(failure=RuntimeError(secret))
    server = create_server(
        adapter_factory=lambda: adapter,
        auth_checker=lambda: {"authenticated": True},
    )

    result = await call(server, "monarch_get_accounts", {})

    assert result == {
        "ok": False,
        "error": {
            "code": "internal_error",
            "message": "Monarch Lens could not complete the request safely.",
        },
    }
    assert secret not in repr(result)


@pytest.mark.asyncio
async def test_expired_session_maps_to_reauthentication_without_exception_text() -> None:
    secret = "session-cookie=expired-secret"
    adapter = FakeAdapter(failure=AuthenticationRequiredError(secret))
    server = create_server(
        adapter_factory=lambda: adapter,
        auth_checker=lambda: {"authenticated": True},
    )

    result = await call(server, "monarch_get_accounts", {})

    assert result == {
        "ok": False,
        "error": {
            "code": "authentication_required",
            "message": "Authenticate using the local terminal command, then try again.",
        },
    }
    assert secret not in repr(result)
