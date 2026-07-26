"""Safety-gated MCP facade for bounded Monarch reads and local encrypted sync."""

from __future__ import annotations

import inspect
import math
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from pathlib import Path
from typing import Annotated, Literal, Protocol
from uuid import UUID

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import Field

from money_agent.analytics import AnalyticsRepository, AnalyticsService
from money_agent.analytics.contracts import (
    MAX_SPENDING_CATEGORIES,
    MAX_SUBSCRIPTION_CANDIDATES,
)
from money_agent.analytics.policy import load_scope_policy
from money_agent.analytics.repository import AnalyticsDataError
from money_agent.auth.errors import (
    AuthenticationRequiredError,
    KeychainUnavailableError,
    SessionStorageError,
)
from money_agent.budgeting import BudgetService
from money_agent.investments import InvestmentService
from money_agent.monarch.errors import (
    AdapterTimeoutError,
    AdapterUpstreamError,
    AdapterValidationError,
    UpstreamSchemaError,
)
from money_agent.proposals import ProposalError, ProposalRecord, ProposalRepository
from money_agent.reports import ReviewService
from money_agent.storage import SyncEntityCounts, SyncRunStatus
from money_agent.storage.errors import StorageError
from money_agent.sync import HistoricalSyncError

SERVER_NAME = "Local Money Agent"
SERVER_INSTRUCTIONS = (
    "Monarch read-only local financial facade. Never provide credentials or session cookies "
    "to these tools; authentication occurs only in the terminal. Results are sanitized and "
    "bounded. money_sync may change only the local encrypted SQLCipher store. No Monarch "
    "writes, deletes, refreshes, transfers, or trades are available. Deterministic baseline "
    "and diagnostic reports read only the local encrypted store. Budget preparation creates "
    "only an encrypted local draft; no Monarch budget application tool is enabled."
)

MAX_ACCOUNTS = 100
MAX_TRANSACTIONS = 100
MAX_SYNC_MONTHS = 24
MAX_ANALYTICS_MONTHS = 24
MAX_BUDGET_MONTHS = 24
MAX_PROPOSALS = 50
DEFAULT_TRANSACTION_LIMIT = 50
MAX_TEXT_LENGTH = 4_096
MAX_NESTED_ITEMS = 200
MAX_NESTING_DEPTH = 8
DATABASE_RELATIVE_PATH = Path(".private") / "money.db"

_ISO_DATE_PATTERN = re.compile(r"\d{4}-\d{2}-\d{2}\Z")
_SAFE_CODE_PATTERN = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")
_SAFE_RUN_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}\Z")
_RUN_KINDS = frozenset({"backfill", "full", "incremental"})
_RUN_STATES = frozenset(
    {"abandoned", "committing", "failed", "fetching", "succeeded", "validating"}
)
_ENTITY_KINDS = frozenset(
    {"account", "balance_snapshot", "category", "category_group", "tag", "transaction"}
)
_SYNC_FAILURE_MESSAGES = {
    "authentication_required": ("Authenticate using the local terminal command, then try again."),
    "internal_error": "The local money agent could not complete the sync safely.",
    "reconciliation_failed": ("Sync stopped because Monarch source pages could not be reconciled."),
    "storage_unavailable": "The local encrypted sync store is unavailable.",
    "sync_already_running": "Another bounded local sync is already running.",
    "sync_deadline_exceeded": "Sync stopped after reaching its bounded deadline.",
    "upstream_schema_changed": "Monarch returned an unsupported data shape.",
    "upstream_timeout": "Monarch did not respond within the configured timeout.",
    "upstream_unavailable": "Monarch data is temporarily unavailable.",
}
_STORED_FAILURE_CODES = frozenset({*_SYNC_FAILURE_MESSAGES, "interrupted"})
_SENSITIVE_KEYS = frozenset(
    {
        "api_key",
        "authorization",
        "cookie",
        "credentials",
        "id_token",
        "monarch_token",
        "password",
        "refresh_token",
        "secret",
        "session_cookie",
        "session_token",
        "token",
    }
)
_SENSITIVE_SUFFIXES = ("_api_key", "_cookie", "_credentials", "_password", "_secret", "_token")
_ANALYTICS_FORBIDDEN_KEYS = frozenset(
    {
        "account_id",
        "category_id",
        "merchant_id",
        "run_id",
        "source_id",
        "transaction_id",
    }
)

JsonScalar = str | int | float | bool | None
JsonValue = JsonScalar | list["JsonValue"] | dict[str, "JsonValue"]
JsonObject = dict[str, JsonValue]


class ReadOnlyMonarchAdapter(Protocol):
    """Minimal adapter contract required by the MCP boundary."""

    async def get_accounts(self) -> Mapping[str, object]:
        """Return sanitized account records."""

    async def get_transactions(
        self,
        *,
        limit: int,
        start_date: str | None,
        end_date: str | None,
    ) -> Mapping[str, object]:
        """Return sanitized transaction records."""


AdapterFactory = Callable[
    [],
    ReadOnlyMonarchAdapter | Awaitable[ReadOnlyMonarchAdapter],
]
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
AnalyticsRunner = Callable[[int], Mapping[str, object] | Awaitable[Mapping[str, object]]]
SpendingRunner = Callable[[int, int], Mapping[str, object] | Awaitable[Mapping[str, object]]]
SubscriptionRunner = Callable[[int, int], Mapping[str, object] | Awaitable[Mapping[str, object]]]
MetricDetailsRunner = Callable[[str, int], Mapping[str, object] | Awaitable[Mapping[str, object]]]
InvestmentRunner = Callable[[int], Mapping[str, object] | Awaitable[Mapping[str, object]]]
ReviewRunner = Callable[[], Mapping[str, object] | Awaitable[Mapping[str, object]]]
BudgetPrepareRunner = Callable[[int], Mapping[str, object] | Awaitable[Mapping[str, object]]]
ProposalListRunner = Callable[
    [int], Sequence[Mapping[str, object]] | Awaitable[Sequence[Mapping[str, object]]]
]
ProposalGetRunner = Callable[
    [str], Mapping[str, object] | Awaitable[Mapping[str, object] | None] | None
]


class _UnsafeAdapterResultError(RuntimeError):
    """Raised internally when an adapter result is not safe to serialize."""


async def _resolve[T](value: T | Awaitable[T]) -> T:
    if inspect.isawaitable(value):
        return await value
    return value


def _default_adapter_factory() -> ReadOnlyMonarchAdapter:
    # Keep the import lazy: listing the MCP surface must never access Keychain or the network.
    from money_agent.monarch import create_authenticated_adapter

    return create_authenticated_adapter()


def _default_auth_checker() -> Mapping[str, object]:
    # Authentication status reads Keychain metadata only and never returns credential material.
    from money_agent.monarch import authentication_status

    return authentication_status()


def _database_path() -> Path:
    return Path.cwd() / DATABASE_RELATIVE_PATH


async def _default_sync_runner(months: int) -> SyncRunStatus:
    # Keep all secret-bearing and storage initialization work behind a tool call.
    from money_agent.monarch.client import create_authenticated_sync_adapter
    from money_agent.storage import EncryptedDatabase, StorageRepository
    from money_agent.sync import HistoricalSyncConfig, synchronize_history

    adapter = create_authenticated_sync_adapter()
    database = EncryptedDatabase(_database_path())
    database.initialize()
    repository = StorageRepository(database)
    return await synchronize_history(
        adapter=adapter,
        repository=repository,
        config=HistoricalSyncConfig(months=months),
    )


def _default_sync_status_reader() -> SyncStatusPair:
    # A missing database is a normal, payload-free "never synchronized" state.
    database_path = _database_path()
    if not database_path.exists():
        return None, None

    from money_agent.storage import EncryptedDatabase, StorageRepository

    database = EncryptedDatabase(database_path)
    database.initialize()
    repository = StorageRepository(database)
    return repository.latest_status(), repository.latest_successful_status()


def _default_analytics_service() -> AnalyticsService:
    """Open verified local source data without touching Monarch or Keychain sessions."""

    from money_agent.storage import EncryptedDatabase

    database_path = _database_path()
    if not database_path.exists():
        raise AnalyticsDataError("A successful encrypted sync is required before analysis.")
    database = EncryptedDatabase(database_path)
    database.initialize()
    scope_policy = load_scope_policy(database_path.parent / "scope_policy.json")
    return AnalyticsService(AnalyticsRepository(database), scope_policy=scope_policy)


def _default_budget_service() -> BudgetService:
    from money_agent.storage import EncryptedDatabase

    database_path = _database_path()
    if not database_path.exists():
        raise AnalyticsDataError("A successful encrypted sync is required before analysis.")
    database = EncryptedDatabase(database_path)
    database.initialize()
    scope_policy = load_scope_policy(database_path.parent / "scope_policy.json")
    return BudgetService(
        AnalyticsRepository(database),
        ProposalRepository(database),
        scope_policy=scope_policy,
    )


def _default_investment_runner(months: int) -> Mapping[str, object]:
    from money_agent.storage import EncryptedDatabase

    database_path = _database_path()
    if not database_path.exists():
        raise AnalyticsDataError("A successful encrypted sync is required before analysis.")
    database = EncryptedDatabase(database_path)
    database.initialize()
    scope_policy = load_scope_policy(database_path.parent / "scope_policy.json")
    report = InvestmentService(AnalyticsRepository(database), scope_policy=scope_policy).snapshot(
        months=months
    )
    return report.to_payload()


def _default_review_service() -> ReviewService:
    from money_agent.storage import EncryptedDatabase

    database_path = _database_path()
    if not database_path.exists():
        raise AnalyticsDataError("A successful encrypted sync is required before analysis.")
    database = EncryptedDatabase(database_path)
    database.initialize()
    scope_policy = load_scope_policy(database_path.parent / "scope_policy.json")
    return ReviewService(
        AnalyticsRepository(database),
        ProposalRepository(database),
        scope_policy=scope_policy,
    )


def _default_weekly_review_runner() -> Mapping[str, object]:
    return _default_review_service().weekly().to_payload()


def _default_monthly_close_runner() -> Mapping[str, object]:
    return _default_review_service().monthly_close().to_payload()


def _default_baseline_runner(months: int) -> Mapping[str, object]:
    service = _default_analytics_service()
    return service.baseline(months=months).to_payload()


def _default_spending_runner(months: int, limit: int) -> Mapping[str, object]:
    service = _default_analytics_service()
    return service.spending_details(months=months, limit=limit).to_payload()


def _default_subscription_runner(months: int, limit: int) -> Mapping[str, object]:
    service = _default_analytics_service()
    return service.subscription_review(months=months, limit=limit).to_payload()


def _default_metric_details_runner(metric: str, months: int) -> Mapping[str, object]:
    service = _default_analytics_service()
    return service.metric_details(metric=metric, months=months)


def _default_budget_prepare_runner(months: int) -> Mapping[str, object]:
    report, _ = _default_budget_service().prepare(months=months)
    return report.to_payload()


def _proposal_payload(record: ProposalRecord) -> dict[str, object]:
    payload = dict(record.payload)
    payload.update(
        {
            "proposal_id": record.proposal_id,
            "proposal_kind": record.proposal_kind,
            "proposal_state": record.state,
            "created_at": record.created_at.isoformat(),
            "expires_at": record.expires_at.isoformat(),
            "evidence_range_start": record.evidence_range_start,
            "evidence_range_end": record.evidence_range_end,
            "method_version": record.method_version,
        }
    )
    return payload


def _default_proposal_list_runner(limit: int) -> Sequence[Mapping[str, object]]:
    database_path = _database_path()
    if not database_path.exists():
        return ()
    from money_agent.storage import EncryptedDatabase

    database = EncryptedDatabase(database_path)
    database.initialize()
    return tuple(_proposal_payload(item) for item in ProposalRepository(database).list(limit=limit))


def _default_proposal_get_runner(proposal_id: str) -> Mapping[str, object] | None:
    database_path = _database_path()
    if not database_path.exists():
        return None
    from money_agent.storage import EncryptedDatabase

    database = EncryptedDatabase(database_path)
    database.initialize()
    record = ProposalRepository(database).get(proposal_id)
    return _proposal_payload(record) if record is not None else None


def _normalized_key(key: str) -> str:
    snake_case_key = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", key)
    return snake_case_key.casefold().replace("-", "_").replace(" ", "_")


def _is_sensitive_key(key: str) -> bool:
    normalized = _normalized_key(key)
    return normalized in _SENSITIVE_KEYS or normalized.endswith(_SENSITIVE_SUFFIXES)


def _json_safe(value: object, *, depth: int = 0) -> JsonValue:
    """Convert known safe values and fail closed on opaque objects."""
    if depth > MAX_NESTING_DEPTH:
        raise _UnsafeAdapterResultError

    if value is None or isinstance(value, (str, int, bool)):
        if isinstance(value, str) and len(value) > MAX_TEXT_LENGTH:
            return f"{value[:MAX_TEXT_LENGTH]}…"
        return value

    if isinstance(value, float):
        if not math.isfinite(value):
            raise _UnsafeAdapterResultError
        return value

    if isinstance(value, Decimal):
        return format(value, "f")

    if isinstance(value, (date, datetime)):
        return value.isoformat()

    if isinstance(value, UUID):
        return str(value)

    if isinstance(value, Enum):
        return _json_safe(value.value, depth=depth + 1)

    if isinstance(value, Mapping):
        result: JsonObject = {}
        for index, (raw_key, item) in enumerate(value.items()):
            if index >= MAX_NESTED_ITEMS:
                break
            if not isinstance(raw_key, str):
                raise _UnsafeAdapterResultError
            if _is_sensitive_key(raw_key):
                continue
            result[raw_key] = _json_safe(item, depth=depth + 1)
        return result

    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [_json_safe(item, depth=depth + 1) for item in value[:MAX_NESTED_ITEMS]]

    raise _UnsafeAdapterResultError


def _safe_auth_status(raw_status: Mapping[str, object]) -> JsonObject:
    authenticated = raw_status.get("authenticated")
    auth_mode = raw_status.get("auth_mode")
    session_version = raw_status.get("session_version")

    return {
        "authenticated": authenticated is True,
        "live_verified": False,
        "auth_mode": auth_mode if isinstance(auth_mode, str) else None,
        "session_version": (
            session_version
            if isinstance(session_version, int) and not isinstance(session_version, bool)
            else None
        ),
    }


def _nonnegative_integer(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise _UnsafeAdapterResultError
    return value


def _optional_nonnegative_integer(value: object) -> int | None:
    if value is None:
        return None
    return _nonnegative_integer(value)


def _safe_sync_count(count: SyncEntityCounts) -> JsonObject:
    if not isinstance(count, SyncEntityCounts) or count.entity_kind not in _ENTITY_KINDS:
        raise _UnsafeAdapterResultError
    if not isinstance(count.reconciled, bool):
        raise _UnsafeAdapterResultError
    return {
        "entity_kind": count.entity_kind,
        "reported_count": _optional_nonnegative_integer(count.reported_count),
        "fetched_count": _nonnegative_integer(count.fetched_count),
        "unique_count": _nonnegative_integer(count.unique_count),
        "inserted_count": _nonnegative_integer(count.inserted_count),
        "updated_count": _nonnegative_integer(count.updated_count),
        "unchanged_count": _nonnegative_integer(count.unchanged_count),
        "missing_count": _nonnegative_integer(count.missing_count),
        "page_count": _nonnegative_integer(count.page_count),
        "reconciled": count.reconciled,
    }


def _safe_status_date(value: object) -> str:
    if isinstance(value, datetime) or not isinstance(value, date):
        raise _UnsafeAdapterResultError
    return value.isoformat()


def _safe_status_datetime(value: object) -> str:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise _UnsafeAdapterResultError
    return value.isoformat()


def _safe_sync_status(status: SyncRunStatus | None) -> JsonObject | None:
    if status is None:
        return None
    if not isinstance(status, SyncRunStatus):
        raise _UnsafeAdapterResultError
    if (
        _SAFE_RUN_ID_PATTERN.fullmatch(status.run_id) is None
        or status.kind not in _RUN_KINDS
        or status.status not in _RUN_STATES
    ):
        raise _UnsafeAdapterResultError
    if status.failure_code is not None and status.failure_code not in _STORED_FAILURE_CODES:
        raise _UnsafeAdapterResultError

    finished_at = (
        _safe_status_datetime(status.finished_at) if status.finished_at is not None else None
    )
    return {
        "run_id": status.run_id,
        "kind": status.kind,
        "status": status.status,
        "range_start": _safe_status_date(status.range_start),
        "range_end": _safe_status_date(status.range_end),
        "snapshot_at": _safe_status_datetime(status.snapshot_at),
        "started_at": _safe_status_datetime(status.started_at),
        "heartbeat_at": _safe_status_datetime(status.heartbeat_at),
        "finished_at": finished_at,
        "failure_code": status.failure_code,
        "counts": [
            _safe_sync_count(count)
            for count in sorted(status.counts, key=lambda item: item.entity_kind)
        ],
    }


def _freshness_result(
    latest: SyncRunStatus | None,
    last_successful: SyncRunStatus | None,
) -> JsonObject:
    return {
        "latest_heartbeat_at": (
            _safe_status_datetime(latest.heartbeat_at) if latest is not None else None
        ),
        "last_successful_snapshot_at": (
            _safe_status_datetime(last_successful.snapshot_at)
            if last_successful is not None
            else None
        ),
        "last_successful_finished_at": (
            _safe_status_datetime(last_successful.finished_at)
            if last_successful is not None and last_successful.finished_at is not None
            else None
        ),
        "last_successful_range_end": (
            _safe_status_date(last_successful.range_end) if last_successful is not None else None
        ),
    }


def _analytics_json_safe(value: object, *, depth: int = 0) -> JsonValue:
    """Serialize a report only if it contains no identifiers or credentials."""

    if depth > MAX_NESTING_DEPTH:
        raise _UnsafeAdapterResultError
    if isinstance(value, Mapping):
        result: JsonObject = {}
        for index, (raw_key, item) in enumerate(value.items()):
            if index >= MAX_NESTED_ITEMS or not isinstance(raw_key, str):
                raise _UnsafeAdapterResultError
            normalized = _normalized_key(raw_key)
            if (
                _is_sensitive_key(raw_key)
                or normalized in _ANALYTICS_FORBIDDEN_KEYS
                or normalized.endswith("_id")
            ):
                raise _UnsafeAdapterResultError
            result[raw_key] = _analytics_json_safe(item, depth=depth + 1)
        return result
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        if len(value) > MAX_NESTED_ITEMS:
            raise _UnsafeAdapterResultError
        return [_analytics_json_safe(item, depth=depth + 1) for item in value]
    return _json_safe(value, depth=depth)


def _safe_analytics_payload(payload: Mapping[str, object]) -> JsonObject:
    safe = _analytics_json_safe(payload)
    if not isinstance(safe, dict):
        raise _UnsafeAdapterResultError
    return safe


def _proposal_json_safe(value: object, *, depth: int = 0) -> JsonValue:
    """Serialize a proposal while allowing only its opaque proposal reference."""

    if depth > MAX_NESTING_DEPTH:
        raise _UnsafeAdapterResultError
    if isinstance(value, Mapping):
        result: JsonObject = {}
        for index, (raw_key, item) in enumerate(value.items()):
            if index >= MAX_NESTED_ITEMS or not isinstance(raw_key, str):
                raise _UnsafeAdapterResultError
            normalized = _normalized_key(raw_key)
            if _is_sensitive_key(raw_key):
                raise _UnsafeAdapterResultError
            if (normalized.endswith("_id") or normalized == "id") and normalized not in {
                "proposal_id"
            }:
                raise _UnsafeAdapterResultError
            result[raw_key] = _proposal_json_safe(item, depth=depth + 1)
        return result
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        if len(value) > MAX_NESTED_ITEMS:
            raise _UnsafeAdapterResultError
        return [_proposal_json_safe(item, depth=depth + 1) for item in value]
    return _json_safe(value, depth=depth)


def _safe_proposal_payload(payload: Mapping[str, object]) -> JsonObject:
    safe = _proposal_json_safe(payload)
    if not isinstance(safe, dict):
        raise _UnsafeAdapterResultError
    return safe


def _error_result(exc: Exception) -> dict[str, object]:
    """Map exceptions by type only; exception messages may contain upstream secrets."""
    if isinstance(exc, HistoricalSyncError):
        code = exc.failure_code if exc.failure_code in _SYNC_FAILURE_MESSAGES else "internal_error"
        message = _SYNC_FAILURE_MESSAGES[code]
    elif isinstance(exc, AuthenticationRequiredError):
        code = "authentication_required"
        message = "Authenticate using the local terminal command, then try again."
    elif isinstance(exc, (KeychainUnavailableError, SessionStorageError)):
        code = "keychain_unavailable"
        message = "macOS Keychain is unavailable; access is closed for safety."
    elif isinstance(exc, (AdapterValidationError, ValueError)):
        code = "invalid_request"
        message = "The request parameters are invalid."
    elif isinstance(exc, (AdapterTimeoutError, TimeoutError)):
        code = "upstream_timeout"
        message = "Monarch did not respond within the configured timeout."
    elif isinstance(exc, (AdapterUpstreamError, UpstreamSchemaError)):
        code = "upstream_unavailable"
        message = "Monarch data is temporarily unavailable or has an unsupported shape."
    elif isinstance(exc, AnalyticsDataError):
        code = "analysis_unavailable"
        message = "A verified local sync is required before deterministic analysis."
    elif isinstance(exc, ProposalError):
        code = "proposal_unavailable"
        message = "The local proposal ledger could not complete the request safely."
    elif isinstance(exc, StorageError):
        code = "storage_unavailable"
        message = "The local encrypted sync store is unavailable."
    else:
        code = "internal_error"
        message = "The local money agent could not complete the request safely."

    return {"ok": False, "error": {"code": code, "message": message}}


def _parse_calendar_date(value: str | None) -> date | None:
    if value is None:
        return None
    if not _ISO_DATE_PATTERN.fullmatch(value):
        raise ValueError
    return date.fromisoformat(value)


def _bounded_items(
    raw_result: Mapping[str, object],
    *,
    maximum: int,
) -> tuple[list[JsonValue], int | None, bool]:
    raw_items = raw_result.get("items")
    if not isinstance(raw_items, list):
        raise _UnsafeAdapterResultError

    bounded_raw_items = raw_items[:maximum]
    items = [_json_safe(item) for item in bounded_raw_items]

    raw_total = raw_result.get("total_count", raw_result.get("count"))
    total_count = (
        raw_total
        if isinstance(raw_total, int) and not isinstance(raw_total, bool) and raw_total >= 0
        else None
    )
    truncated = len(raw_items) > len(items) or (
        total_count is not None and total_count > len(items)
    )
    return items, total_count, truncated


def create_server(
    *,
    adapter_factory: AdapterFactory | None = None,
    auth_checker: AuthChecker | None = None,
    sync_runner: SyncRunner | None = None,
    status_reader: SyncStatusReader | None = None,
    baseline_runner: AnalyticsRunner | None = None,
    spending_runner: SpendingRunner | None = None,
    subscription_runner: SubscriptionRunner | None = None,
    metric_details_runner: MetricDetailsRunner | None = None,
    investment_runner: InvestmentRunner | None = None,
    weekly_review_runner: ReviewRunner | None = None,
    monthly_close_runner: ReviewRunner | None = None,
    budget_prepare_runner: BudgetPrepareRunner | None = None,
    proposal_list_runner: ProposalListRunner | None = None,
    proposal_get_runner: ProposalGetRunner | None = None,
) -> FastMCP:
    """Create the safe facade, optionally injecting test adapters."""
    make_adapter = adapter_factory or _default_adapter_factory
    check_authentication = auth_checker or _default_auth_checker
    run_sync = sync_runner or _default_sync_runner
    read_sync_status = status_reader or _default_sync_status_reader
    run_baseline = baseline_runner or _default_baseline_runner
    run_spending = spending_runner or _default_spending_runner
    run_subscription_review = subscription_runner or _default_subscription_runner
    run_metric_details = metric_details_runner or _default_metric_details_runner
    run_investment = investment_runner or _default_investment_runner
    run_weekly_review = weekly_review_runner or _default_weekly_review_runner
    run_monthly_close = monthly_close_runner or _default_monthly_close_runner
    run_budget_prepare = budget_prepare_runner or _default_budget_prepare_runner
    run_proposal_list = proposal_list_runner or _default_proposal_list_runner
    run_proposal_get = proposal_get_runner or _default_proposal_get_runner

    server = FastMCP(name=SERVER_NAME, instructions=SERVER_INSTRUCTIONS)

    local_read_annotations = ToolAnnotations(
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    )
    monarch_read_annotations = ToolAnnotations(
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=True,
    )
    local_sync_annotations = ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=True,
    )
    local_proposal_annotations = ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    )

    @server.tool(
        name="money_check_auth",
        description=(
            "Check whether a well-formed Monarch session exists in macOS Keychain. "
            "This metadata-only check does not contact Monarch; a read verifies live validity. "
            "Never accepts or returns credentials."
        ),
        annotations=local_read_annotations,
        structured_output=True,
    )
    async def money_check_auth() -> dict[str, object]:
        try:
            status = await _resolve(check_authentication())
            return {"ok": True, **_safe_auth_status(status)}
        except Exception as exc:
            return _error_result(exc)

    @server.tool(
        name="money_get_status",
        description="Return compact facade mode, authentication state, and hard output limits.",
        annotations=local_read_annotations,
        structured_output=True,
    )
    async def money_get_status() -> dict[str, object]:
        try:
            status = await _resolve(check_authentication())
            safe_status = _safe_auth_status(status)
            return {
                "ok": True,
                "service": SERVER_NAME,
                "mode": "monarch_read_only_local_encrypted_sync",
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

    @server.tool(
        name="money_sync",
        description=(
            "Read bounded Monarch history and atomically publish it only to the local encrypted "
            "SQLCipher store. Monarch remains read-only. The operation is idempotent and may "
            "change local encrypted state."
        ),
        annotations=local_sync_annotations,
        structured_output=True,
    )
    async def money_sync(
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

    @server.tool(
        name="money_get_sync_status",
        description=(
            "Read payload-free sync freshness and reconciliation counts from the local encrypted "
            "SQLCipher store. Does not contact or modify Monarch."
        ),
        annotations=local_read_annotations,
        structured_output=True,
    )
    async def money_get_sync_status() -> dict[str, object]:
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

    @server.tool(
        name="money_get_baseline",
        description=(
            "Build a deterministic, local-only financial baseline from the latest successful "
            "encrypted sync. Returns a proposed account scope, cash-flow and net-worth metrics, "
            "monthly cash-flow inputs, and bounded diagnostic counts. Does not contact or change "
            "Monarch. Review the proposed account scope before relying on provisional metrics."
        ),
        annotations=local_read_annotations,
        structured_output=True,
    )
    async def money_get_baseline(
        months: Annotated[
            int,
            Field(
                ge=1,
                le=MAX_ANALYTICS_MONTHS,
                strict=True,
                description=(
                    "Calendar months ending at the last successful sync date "
                    f"(1..{MAX_ANALYTICS_MONTHS})."
                ),
            ),
        ] = MAX_ANALYTICS_MONTHS,
    ) -> dict[str, object]:
        try:
            report = await _resolve(run_baseline(months))
            return {
                "ok": True,
                "monarch_read_only": True,
                "report": _safe_analytics_payload(report),
            }
        except Exception as exc:
            return _error_result(exc)

    @server.tool(
        name="money_get_metric_details",
        description=(
            "Return one deterministic metric with its formula version, time period, proposed "
            "account-scope status, and data-quality warnings. Does not contact or modify Monarch."
        ),
        annotations=local_read_annotations,
        structured_output=True,
    )
    async def money_get_metric_details(
        metric: Annotated[
            Literal["cash_flow_savings_rate", "wealth_building_rate", "net_worth"],
            Field(description="Versioned deterministic metric to inspect."),
        ] = "cash_flow_savings_rate",
        months: Annotated[
            int,
            Field(
                ge=1,
                le=MAX_ANALYTICS_MONTHS,
                strict=True,
                description=(
                    "Calendar months ending at the last successful sync date "
                    f"(1..{MAX_ANALYTICS_MONTHS})."
                ),
            ),
        ] = MAX_ANALYTICS_MONTHS,
    ) -> dict[str, object]:
        try:
            report = await _resolve(run_metric_details(metric, months))
            return {
                "ok": True,
                "monarch_read_only": True,
                "report": _safe_analytics_payload(report),
            }
        except Exception as exc:
            return _error_result(exc)

    @server.tool(
        name="money_get_investment_snapshot",
        description=(
            "Return a deterministic read-only snapshot of included investment-account balances "
            "and potential contribution candidates. Holdings, allocation, and tax-lot analysis "
            "remain explicitly unknown until those source entities are synchronized."
        ),
        annotations=local_read_annotations,
        structured_output=True,
    )
    async def money_get_investment_snapshot(
        months: Annotated[
            int,
            Field(
                ge=1,
                le=MAX_ANALYTICS_MONTHS,
                strict=True,
                description=(
                    "Calendar months ending at the last successful sync date "
                    f"(1..{MAX_ANALYTICS_MONTHS})."
                ),
            ),
        ] = MAX_ANALYTICS_MONTHS,
    ) -> dict[str, object]:
        try:
            report = await _resolve(run_investment(months))
            return {
                "ok": True,
                "monarch_read_only": True,
                "report": _safe_analytics_payload(report),
            }
        except Exception as exc:
            return _error_result(exc)

    @server.tool(
        name="money_get_weekly_review",
        description=(
            "Build a bounded deterministic weekly review from the latest successful local sync. "
            "It summarizes recent cash flow, the current savings target, data-quality warnings, "
            "and at most three suggested review actions. It does not contact or modify Monarch."
        ),
        annotations=local_read_annotations,
        structured_output=True,
    )
    async def money_get_weekly_review() -> dict[str, object]:
        try:
            report = await _resolve(run_weekly_review())
            return {
                "ok": True,
                "monarch_read_only": True,
                "report": _safe_analytics_payload(report),
            }
        except Exception as exc:
            return _error_result(exc)

    @server.tool(
        name="money_get_monthly_close",
        description=(
            "Build a bounded deterministic prior-month close from the latest successful local "
            "sync. It summarizes recognized income and consumption, the savings rate, the current "
            "draft target, and at most three suggested review actions. It does not contact or "
            "modify Monarch."
        ),
        annotations=local_read_annotations,
        structured_output=True,
    )
    async def money_get_monthly_close() -> dict[str, object]:
        try:
            report = await _resolve(run_monthly_close())
            return {
                "ok": True,
                "monarch_read_only": True,
                "report": _safe_analytics_payload(report),
            }
        except Exception as exc:
            return _error_result(exc)

    @server.tool(
        name="money_prepare_budget_proposal",
        description=(
            "Build and persist a deterministic adaptive-budget and 90-day savings draft in the "
            "encrypted local proposal ledger. This changes only local SQLCipher state; it never "
            "writes to Monarch and never applies a budget."
        ),
        annotations=local_proposal_annotations,
        structured_output=True,
    )
    async def money_prepare_budget_proposal(
        months: Annotated[
            int,
            Field(
                ge=1,
                le=MAX_BUDGET_MONTHS,
                strict=True,
                description=(
                    "Calendar months of evidence ending at the last successful sync date "
                    f"(1..{MAX_BUDGET_MONTHS})."
                ),
            ),
        ] = 12,
    ) -> dict[str, object]:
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

    @server.tool(
        name="money_list_proposals",
        description=(
            "List bounded local proposal records from the encrypted proposal ledger. It does "
            "not contact Monarch and does not apply any proposal."
        ),
        annotations=local_read_annotations,
        structured_output=True,
    )
    async def money_list_proposals(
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

    @server.tool(
        name="money_get_proposal",
        description=(
            "Read one immutable local proposal by its opaque proposal ID. It does not contact "
            "Monarch and does not apply or change the proposal."
        ),
        annotations=local_read_annotations,
        structured_output=True,
    )
    async def money_get_proposal(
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

    @server.tool(
        name="money_get_spending_details",
        description=(
            "Return bounded deterministic expense-category totals from the local encrypted "
            "source data. Results remain provisional until the proposed account scope is reviewed. "
            "Does not contact or modify Monarch."
        ),
        annotations=local_read_annotations,
        structured_output=True,
    )
    async def money_get_spending_details(
        months: Annotated[
            int,
            Field(
                ge=1,
                le=MAX_ANALYTICS_MONTHS,
                strict=True,
                description=(
                    "Calendar months ending at the last successful sync date "
                    f"(1..{MAX_ANALYTICS_MONTHS})."
                ),
            ),
        ] = 12,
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
    ) -> dict[str, object]:
        try:
            report = await _resolve(run_spending(months, limit))
            return {
                "ok": True,
                "monarch_read_only": True,
                "report": _safe_analytics_payload(report),
            }
        except Exception as exc:
            return _error_result(exc)

    @server.tool(
        name="money_get_subscription_review",
        description=(
            "Return bounded possible recurring charges derived from posted, native-recurring, "
            "local encrypted transactions. Candidates are observations, not cancellation advice. "
            "Does not contact or modify Monarch."
        ),
        annotations=local_read_annotations,
        structured_output=True,
    )
    async def money_get_subscription_review(
        months: Annotated[
            int,
            Field(
                ge=1,
                le=MAX_ANALYTICS_MONTHS,
                strict=True,
                description=(
                    "Calendar months ending at the last successful sync date "
                    f"(1..{MAX_ANALYTICS_MONTHS})."
                ),
            ),
        ] = MAX_ANALYTICS_MONTHS,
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
        try:
            report = await _resolve(run_subscription_review(months, limit))
            return {
                "ok": True,
                "monarch_read_only": True,
                "report": _safe_analytics_payload(report),
            }
        except Exception as exc:
            return _error_result(exc)

    @server.tool(
        name="money_get_accounts",
        description=(
            f"List sanitized Monarch accounts. Returns at most {MAX_ACCOUNTS} records and never "
            "returns credentials."
        ),
        annotations=monarch_read_annotations,
        structured_output=True,
    )
    async def money_get_accounts() -> dict[str, object]:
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

    @server.tool(
        name="money_get_transactions",
        description=(
            "List sanitized Monarch transactions for an optional inclusive ISO-date range; "
            "start_date and end_date must be supplied together or both omitted. "
            f"Limit is {1}..{MAX_TRANSACTIONS}; results are capped again by the facade."
        ),
        annotations=monarch_read_annotations,
        structured_output=True,
    )
    async def money_get_transactions(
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
            raw_result = await adapter.get_transactions(
                limit=limit,
                start_date=start_date,
                end_date=end_date,
            )
            items, total_count, truncated = _bounded_items(
                raw_result,
                maximum=limit,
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

    return server


mcp = create_server()


def main() -> None:
    """Run the MCP server over standard input/output."""
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
