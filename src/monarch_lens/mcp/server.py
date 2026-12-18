"""Safety-gated MCP facade for bounded Monarch reads and local encrypted sync."""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import date
from typing import Annotated, Any, Literal

from mcp.server.fastmcp import FastMCP
from pydantic import Field

from monarch_lens.analytics import evidence
from monarch_lens.analytics.contracts import (
    MAX_BASELINE_MONTHS,
    MAX_SPENDING_CATEGORIES,
    MAX_SUBSCRIPTION_CANDIDATES,
)
from monarch_lens.analytics.repository import _month_start
from monarch_lens.app_context import AppContext
from monarch_lens.mcp.registry import TOOL_REGISTRY
from monarch_lens.mcp.serialize import (
    _bounded_items,
    _error_result,
    _freshness_result,
    _parse_calendar_date,
    _safe_analytics_payload,
    _safe_auth_status,
    _safe_proposal_payload,
    _safe_sync_status,
    _UnsafeAdapterResultError,
)
from monarch_lens.monarch import authentication_status, create_authenticated_adapter
from monarch_lens.monarch.adapter import (
    DEFAULT_TRANSACTION_LIMIT,
    MAX_ACCOUNTS,
    MAX_TRANSACTIONS,
    MonarchReadAdapter,
)
from monarch_lens.monarch.normalize import TransactionQuery, date_range
from monarch_lens.storage import SyncRunStatus

SERVER_NAME = "Monarch Lens"
SERVER_INSTRUCTIONS = (
    "Monarch is strictly read-only. Never provide credentials or session cookies to these tools. "
    "Authenticate only in the terminal. Results are sanitized and bounded. Only sync and "
    "budget drafts can change the local encrypted SQLCipher store."
)

MAX_SYNC_MONTHS = 24
MAX_ANALYTICS_MONTHS = MAX_BASELINE_MONTHS
AnalysisMonths = Annotated[
    int,
    Field(
        ge=1,
        le=MAX_ANALYTICS_MONTHS,
        strict=True,
        description="Calendar months ending at the last successful sync date.",
    ),
]
MAX_PROPOSALS = 50


Source = Literal["local", "live"]
Offset = Annotated[int, Field(ge=0, strict=True)]
TextFilter = Annotated[str, Field(min_length=1, max_length=200)] | None
Flag = Annotated[bool, Field(strict=True)] | None
TransactionLimit = Annotated[int, Field(ge=1, le=MAX_TRANSACTIONS, strict=True)]

AdapterFactory = Callable[[], MonarchReadAdapter | Awaitable[MonarchReadAdapter]]
AuthChecker = Callable[
    [],
    Mapping[str, object] | Awaitable[Mapping[str, object]],
]
SyncRunner = Callable[
    [int],
    SyncRunStatus | Awaitable[SyncRunStatus],
]
SyncStatusPair = tuple[SyncRunStatus | None, SyncRunStatus | None]
SyncStatusReader = Callable[
    [],
    SyncStatusPair | Awaitable[SyncStatusPair],
]
type ReportRunner[**P] = Callable[P, Mapping[str, object] | Awaitable[Mapping[str, object]]]
ProposalListRunner = Callable[
    [int], Sequence[Mapping[str, object]] | Awaitable[Sequence[Mapping[str, object]]]
]
ProposalGetRunner = Callable[
    [str], Mapping[str, object] | Awaitable[Mapping[str, object] | None] | None
]


async def _resolve[T](value: T | Awaitable[T]) -> T:
    if inspect.isawaitable(value):
        return await value
    return value


async def _report(run: ReportRunner[[]]) -> dict[str, object]:
    try:
        report = await _resolve(run())
        return {"ok": True, "monarch_read_only": True, "report": _safe_analytics_payload(report)}
    except Exception as exc:
        return _error_result(exc)


def create_server(
    *,
    adapter_factory: AdapterFactory | None = None,
    auth_checker: AuthChecker | None = None,
    sync_runner: SyncRunner | None = None,
    status_reader: SyncStatusReader | None = None,
    baseline_runner: ReportRunner[[int]] | None = None,
    spending_runner: ReportRunner[[int, int]] | None = None,
    subscription_runner: ReportRunner[[int, int]] | None = None,
    metric_details_runner: ReportRunner[[str, int]] | None = None,
    investment_runner: ReportRunner[[int]] | None = None,
    weekly_review_runner: ReportRunner[[]] | None = None,
    monthly_close_runner: ReportRunner[[]] | None = None,
    budget_prepare_runner: ReportRunner[[int]] | None = None,
    proposal_list_runner: ProposalListRunner | None = None,
    proposal_get_runner: ProposalGetRunner | None = None,
    context: AppContext | None = None,
) -> FastMCP:
    """Create the safe facade, optionally injecting test adapters."""
    app = context or AppContext()
    make_adapter = adapter_factory or create_authenticated_adapter
    check_authentication = auth_checker or authentication_status
    run_sync = sync_runner or app.sync
    read_sync_status = status_reader or app.sync_status
    run_baseline = baseline_runner or app.baseline
    run_spending = spending_runner or app.spending
    run_subscription_review = subscription_runner or app.subscriptions
    run_metric_details = metric_details_runner or app.metric
    run_investment = investment_runner or app.investments
    run_weekly_review = weekly_review_runner or app.weekly
    run_monthly_close = monthly_close_runner or app.monthly_close
    run_budget_prepare = budget_prepare_runner or app.budget
    run_proposal_list = proposal_list_runner or app.list_proposals
    run_proposal_get = proposal_get_runner or app.get_proposal
    server = FastMCP(name=SERVER_NAME, instructions=SERVER_INSTRUCTIONS)
    registered: set[str] = set()

    def register[**P](
        handler: Callable[P, Awaitable[dict[str, object]]],
    ) -> Callable[P, Awaitable[dict[str, object]]]:
        spec = TOOL_REGISTRY[handler.__name__]
        if spec.name in registered:
            raise RuntimeError("Duplicate tool handler.")
        server.add_tool(
            handler,
            name=spec.name,
            description=spec.description,
            annotations=spec.annotations,
            structured_output=True,
        )
        registered.add(spec.name)
        return handler

    @register
    async def monarch_check_auth() -> dict[str, object]:
        try:
            status = await _resolve(check_authentication())
            return {"ok": True, **_safe_auth_status(status)}
        except Exception as exc:
            return _error_result(exc)

    @register
    async def monarch_get_status() -> dict[str, object]:
        try:
            status = await _resolve(check_authentication())
            safe_status = _safe_auth_status(status)
            return {
                "ok": True,
                "service": SERVER_NAME,
                "mode": "monarch_read_only",
                "authenticated": safe_status["authenticated"],
                "live_verified": False,
                "monarch_writes_enabled": False,
                "local_encrypted_sync_enabled": True,
                "writes_enabled": False,
                "limits": {
                    "accounts": MAX_ACCOUNTS,
                    "transactions": MAX_TRANSACTIONS,
                    "sync_months": MAX_SYNC_MONTHS,
                },
            }
        except Exception as exc:
            return _error_result(exc)

    @register
    async def monarch_sync(
        months: Annotated[
            int,
            Field(
                ge=1,
                le=MAX_SYNC_MONTHS,
                strict=True,
                description=(
                    "Calendar months to synchronize, including the current partial month "
                    f"(1..{MAX_SYNC_MONTHS})."
                ),
            ),
        ] = MAX_SYNC_MONTHS,
    ) -> dict[str, object]:
        try:
            status = await _resolve(run_sync(months))
            if status.status != "succeeded":
                raise _UnsafeAdapterResultError
            safe_status = _safe_sync_status(status)
            if safe_status is None:
                raise _UnsafeAdapterResultError
            return {
                "ok": True,
                "monarch_read_only": True,
                "local_store": "encrypted_sqlcipher",
                "local_store_changed": True,
                "sync": safe_status,
            }
        except Exception as exc:
            return _error_result(exc)

    @register
    async def monarch_get_sync_status() -> dict[str, object]:
        try:
            raw_statuses = await _resolve(read_sync_status())
            if not isinstance(raw_statuses, tuple) or len(raw_statuses) != 2:
                raise _UnsafeAdapterResultError
            latest, last_successful = raw_statuses
            if last_successful is not None and last_successful.status != "succeeded":
                raise _UnsafeAdapterResultError
            if latest is None and last_successful is not None:
                raise _UnsafeAdapterResultError
            return {
                "ok": True,
                "latest": _safe_sync_status(latest),
                "last_successful": _safe_sync_status(last_successful),
                "freshness": _freshness_result(latest, last_successful),
            }
        except Exception as exc:
            return _error_result(exc)

    @register
    async def monarch_get_baseline(
        months: AnalysisMonths = MAX_ANALYTICS_MONTHS,
    ) -> dict[str, object]:
        return await _report(lambda: run_baseline(months))

    @register
    async def monarch_get_metric_details(
        metric: Annotated[
            Literal["cash_flow_savings_rate", "wealth_building_rate", "net_worth"],
            Field(description="Versioned deterministic metric to inspect."),
        ] = "cash_flow_savings_rate",
        months: AnalysisMonths = MAX_ANALYTICS_MONTHS,
    ) -> dict[str, object]:
        return await _report(lambda: run_metric_details(metric, months))

    @register
    async def monarch_get_investment_snapshot(
        months: AnalysisMonths = MAX_ANALYTICS_MONTHS,
    ) -> dict[str, object]:
        return await _report(lambda: run_investment(months))

    @register
    async def monarch_get_weekly_review() -> dict[str, object]:
        return await _report(run_weekly_review)

    @register
    async def monarch_get_monthly_close() -> dict[str, object]:
        return await _report(run_monthly_close)

    @register
    async def monarch_prepare_budget_proposal(months: AnalysisMonths = 12) -> dict[str, object]:
        try:
            report = await _resolve(run_budget_prepare(months))
            return {
                "ok": True,
                "monarch_read_only": True,
                "local_store": "encrypted_sqlcipher",
                "local_store_changed": True,
                "proposal": _safe_proposal_payload(report),
            }
        except Exception as exc:
            return _error_result(exc)

    @register
    async def monarch_list_proposals(
        limit: Annotated[
            int,
            Field(
                ge=1,
                le=MAX_PROPOSALS,
                strict=True,
                description=f"Maximum proposals to return (1..{MAX_PROPOSALS}).",
            ),
        ] = MAX_PROPOSALS,
    ) -> dict[str, object]:
        try:
            raw = await _resolve(run_proposal_list(limit))
            if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes, bytearray)):
                raise _UnsafeAdapterResultError
            if len(raw) > MAX_PROPOSALS:
                raise _UnsafeAdapterResultError
            return {
                "ok": True,
                "monarch_read_only": True,
                "proposals": [_safe_proposal_payload(item) for item in raw],
            }
        except Exception as exc:
            return _error_result(exc)

    @register
    async def monarch_get_proposal(
        proposal_id: Annotated[
            str,
            Field(
                min_length=1,
                max_length=128,
                pattern=r"[a-z0-9][a-z0-9_-]{0,127}",
                description="Opaque proposal ID returned by the proposal ledger.",
            ),
        ],
    ) -> dict[str, object]:
        try:
            raw = await _resolve(run_proposal_get(proposal_id))
            if raw is None:
                return {
                    "ok": False,
                    "error": {
                        "code": "proposal_not_found",
                        "message": "The requested local proposal was not found.",
                    },
                }
            return {
                "ok": True,
                "monarch_read_only": True,
                "proposal": _safe_proposal_payload(raw),
            }
        except Exception as exc:
            return _error_result(exc)

    @register
    async def monarch_get_spending_details(
        months: AnalysisMonths = 12,
        limit: Annotated[
            int,
            Field(
                ge=1,
                le=MAX_SPENDING_CATEGORIES,
                strict=True,
                description=(
                    f"Maximum expense categories to return (1..{MAX_SPENDING_CATEGORIES})."
                ),
            ),
        ] = 15,
        group_by: Literal["category", "merchant", "brief_bucket"] = "category",
    ) -> dict[str, object]:
        if group_by != "category":
            return await _report(lambda: app.spending(months, limit, group_by))
        return await _report(lambda: run_spending(months, limit))

    @register
    async def monarch_get_subscription_review(
        months: AnalysisMonths = MAX_ANALYTICS_MONTHS,
        limit: Annotated[
            int,
            Field(
                ge=1,
                le=MAX_SUBSCRIPTION_CANDIDATES,
                strict=True,
                description=(
                    "Maximum possible recurring charges to return "
                    f"(1..{MAX_SUBSCRIPTION_CANDIDATES})."
                ),
            ),
        ] = 25,
    ) -> dict[str, object]:
        return await _report(lambda: run_subscription_review(months, limit))

    @register
    async def monarch_get_accounts() -> dict[str, object]:
        try:
            adapter = await _resolve(make_adapter())
            raw_result = await adapter.get_accounts()
            items, total_count, truncated = _bounded_items(
                raw_result,
                maximum=MAX_ACCOUNTS,
            )
            return {
                "ok": True,
                "items": items,
                "count": len(items),
                "total_count": total_count,
                "truncated": truncated,
            }
        except Exception as exc:
            return _error_result(exc)

    @register
    async def monarch_get_transactions(
        limit: Annotated[
            int,
            Field(
                ge=1,
                le=MAX_TRANSACTIONS,
                strict=True,
                description=f"Maximum records to return ({1}..{MAX_TRANSACTIONS}).",
            ),
        ] = DEFAULT_TRANSACTION_LIMIT,
        start_date: Annotated[
            str | None,
            Field(
                description=(
                    "Inclusive YYYY-MM-DD start; provide together with end_date or omit both."
                )
            ),
        ] = None,
        end_date: Annotated[
            str | None,
            Field(
                description=(
                    "Inclusive YYYY-MM-DD end; provide together with start_date or omit both."
                )
            ),
        ] = None,
        offset: Offset = 0,
        search: TextFilter = None,
    ) -> dict[str, object]:
        try:
            parsed_start = _parse_calendar_date(start_date)
            parsed_end = _parse_calendar_date(end_date)
            if (parsed_start is None) != (parsed_end is None):
                return {
                    "ok": False,
                    "error": {
                        "code": "incomplete_date_range",
                        "message": "start_date and end_date must be provided together.",
                    },
                }
            if parsed_start is not None and parsed_end is not None and parsed_start > parsed_end:
                return {
                    "ok": False,
                    "error": {
                        "code": "invalid_date_range",
                        "message": "start_date must not be after end_date.",
                    },
                }

            adapter = await _resolve(make_adapter())
            extra: dict[str, Any] = {}
            if offset:
                extra["offset"] = offset
            if search:
                extra["search"] = search
            raw_result = await adapter.get_transactions(
                **extra,
                limit=limit,
                start_date=start_date,
                end_date=end_date,
            )
            items, total_count, truncated = _bounded_items(
                raw_result,
                maximum=limit,
                offset=offset,
            )
            return {
                "ok": True,
                "items": items,
                "count": len(items),
                "total_count": total_count,
                "truncated": truncated,
            }
        except ValueError:
            return {
                "ok": False,
                "error": {
                    "code": "invalid_date",
                    "message": "Dates must be valid calendar dates in YYYY-MM-DD format.",
                },
            }
        except Exception as exc:
            return _error_result(exc)

    @register
    async def monarch_search_transactions(
        source: Source = "local",
        start_date: str | None = None,
        end_date: str | None = None,
        search: TextFilter = None,
        account: TextFilter = None,
        category: TextFilter = None,
        tag: TextFilter = None,
        is_pending: Flag = None,
        is_recurring: Flag = None,
        needs_review: Flag = None,
        limit: TransactionLimit = DEFAULT_TRANSACTION_LIMIT,
        offset: Offset = 0,
    ) -> dict[str, object]:
        try:
            date_range(start_date, end_date)
            options = TransactionQuery(
                start_date=start_date,
                end_date=end_date,
                search=search,
                account=account,
                category=category,
                tag=tag,
                is_pending=is_pending,
                is_recurring=is_recurring,
                needs_review=needs_review,
                limit=limit,
                offset=offset,
            )
            if source == "local":
                result = evidence.search_transactions(
                    app.source.load_snapshot(months=MAX_ANALYTICS_MONTHS), **options
                )
            else:
                adapter = await _resolve(make_adapter())
                raw = await adapter.get_transactions(**options)
                result = evidence.live_search(raw, limit, offset)
            return {"ok": True, "source": source, **_safe_analytics_payload(result)}
        except Exception as exc:
            return _error_result(exc)

    @register
    async def monarch_get_budgets(
        start_date: str | None = None, end_date: str | None = None
    ) -> dict[str, object]:
        async def run() -> Mapping[str, object]:
            date_range(start_date, end_date)
            return await (await _resolve(make_adapter())).get_budgets(start_date, end_date)

        return await _report(run)

    @register
    async def monarch_get_cashflow(
        source: Source = "local",
        start_date: str | None = None,
        end_date: str | None = None,
        months: AnalysisMonths | None = None,
    ) -> dict[str, object]:
        async def run() -> Mapping[str, object]:
            bounds = date_range(start_date, end_date)
            if bounds and months is not None:
                raise ValueError
            if source == "local":
                return evidence.cashflow(
                    app.analytics.context(24 if bounds else months or 12), start_date, end_date
                )
            today = date.today()
            first, last = bounds or (_month_start(today, months=months or 1), today)
            return await (await _resolve(make_adapter())).get_cashflow(
                first.isoformat(), last.isoformat()
            )

        return await _report(run)

    @register
    async def monarch_get_net_worth_history(
        start_date: str | None = None, end_date: str | None = None
    ) -> dict[str, object]:
        async def run() -> Mapping[str, object]:
            date_range(start_date, end_date)
            return await (await _resolve(make_adapter())).get_net_worth_history(
                start_date, end_date
            )

        return await _report(run)

    @register
    async def monarch_get_account_history(
        account_label: TextFilter = None,
        account_id: TextFilter = None,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> dict[str, object]:
        async def run() -> Mapping[str, object]:
            date_range(start_date, end_date)
            if (account_id is None) == (account_label is None):
                raise ValueError
            return await (await _resolve(make_adapter())).get_account_history(
                account_label, account_id, start_date, end_date
            )

        return await _report(run)

    @register
    async def monarch_get_recurring(
        source: Source = "local",
        start_date: str | None = None,
        end_date: str | None = None,
        months: AnalysisMonths = 12,
    ) -> dict[str, object]:
        async def run() -> Mapping[str, object]:
            bounds = date_range(start_date, end_date)
            if source == "local":
                if bounds:
                    raise ValueError
                return app.subscriptions(months, MAX_SUBSCRIPTION_CANDIDATES)
            return await (await _resolve(make_adapter())).get_recurring(start_date, end_date)

        return await _report(run)

    @register
    async def monarch_get_tags(source: Source = "local") -> dict[str, object]:
        async def run() -> Mapping[str, object]:
            if source == "local":
                return evidence.tags(app.source.load_snapshot(months=MAX_ANALYTICS_MONTHS))
            return await (await _resolve(make_adapter())).get_tags()

        return await _report(run)

    @register
    async def monarch_get_diagnostics(
        months: AnalysisMonths = 12, limit: Annotated[int, Field(ge=1, le=50, strict=True)] = 25
    ) -> dict[str, object]:
        return await _report(lambda: evidence.diagnostics(app.analytics.context(months), limit))

    @register
    async def monarch_get_brief(
        month: Annotated[str, Field(pattern=r"^[0-9]{4}-(0[1-9]|1[0-2])$")] | None = None,
    ) -> dict[str, object]:
        return await _report(lambda: app.brief(month))

    @register
    async def monarch_get_goals() -> dict[str, object]:
        return await _report(app.goals)

    @register
    async def monarch_get_card_benefits() -> dict[str, object]:
        return await _report(app.benefits)

    if registered != TOOL_REGISTRY.keys():
        raise RuntimeError("Missing tool handler.")
    return server


mcp = create_server()


def main() -> None:
    """Run the MCP server over standard input/output."""
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
