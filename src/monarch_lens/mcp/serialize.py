"""Bounded, fail-closed MCP serialization and sanitized errors."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from uuid import UUID

from monarch_lens.analytics.repository import AnalyticsDataError
from monarch_lens.auth.errors import (
    AuthenticationRequiredError,
    KeychainUnavailableError,
    SessionStorageError,
)
from monarch_lens.monarch.errors import (
    AdapterTimeoutError,
    AdapterUpstreamError,
    AdapterValidationError,
    UpstreamSchemaError,
)
from monarch_lens.monarch.normalize import calendar_date
from monarch_lens.monarch.reads import MAX_POINTS
from monarch_lens.proposals import ProposalError
from monarch_lens.storage import SyncEntityCounts, SyncRunStatus
from monarch_lens.storage.errors import StorageError
from monarch_lens.sync import HistoricalSyncError

MAX_TEXT_LENGTH = 4_096
MAX_NESTED_ITEMS = 200
MAX_NESTING_DEPTH = 8
_SAFE_CODE_PATTERN = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")
_SAFE_RUN_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}\Z")
_RUN_KINDS = frozenset({"backfill", "full", "incremental"})
_RUN_STATES = frozenset(
    {"abandoned", "committing", "failed", "fetching", "succeeded", "validating"}
)
_ENTITY_KINDS = frozenset(
    {
        "account",
        "balance_snapshot",
        "category",
        "category_group",
        "holding",
        "tag",
        "transaction",
    }
)
_SYNC_FAILURE_MESSAGES = {
    "authentication_required": ("Authenticate using the local terminal command, then try again."),
    "internal_error": "Monarch Lens could not complete the sync safely.",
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
        "device_uuid",
        "cookies",
        "mfa_code",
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
JsonScalar = str | int | float | bool | None
JsonValue = JsonScalar | list["JsonValue"] | dict[str, "JsonValue"]
JsonObject = dict[str, JsonValue]


class _UnsafeAdapterResultError(RuntimeError):
    """Raised internally when an adapter result is not safe to serialize."""


def _normalized_key(key: str) -> str:
    snake_case_key = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", key)
    return snake_case_key.strip().casefold().replace("-", "_").replace(" ", "_")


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
        "auth_mode": auth_mode
        if isinstance(auth_mode, str) and auth_mode in {"cookie", "token"}
        else None,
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


def _analytics_json_safe(
    value: object, *, depth: int = 0, proposal: bool = False, limit: int = MAX_NESTED_ITEMS
) -> JsonValue:
    """Serialize a report only if it contains no identifiers or credentials."""

    if depth > MAX_NESTING_DEPTH:
        raise _UnsafeAdapterResultError
    if isinstance(value, Enum):
        return _analytics_json_safe(value.value, depth=depth + 1, proposal=proposal)
    if isinstance(value, Mapping):
        result: JsonObject = {}
        for index, (raw_key, item) in enumerate(value.items()):
            if index >= MAX_NESTED_ITEMS or not isinstance(raw_key, str):
                raise _UnsafeAdapterResultError
            normalized = _normalized_key(raw_key)
            identifier = normalized in {"id", "ids"} or normalized.endswith(("_id", "_ids"))
            if _is_sensitive_key(raw_key) or (
                identifier and not (proposal and normalized == "proposal_id")
            ):
                raise _UnsafeAdapterResultError
            bound = (
                MAX_POINTS
                if depth == 0 and raw_key == "points" and not proposal
                else MAX_NESTED_ITEMS
            )
            result[raw_key] = _analytics_json_safe(
                item, depth=depth + 1, proposal=proposal, limit=bound
            )
        return result
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        if len(value) > limit:
            raise _UnsafeAdapterResultError
        return [_analytics_json_safe(item, depth=depth + 1, proposal=proposal) for item in value]
    return _json_safe(value, depth=depth)


def _safe_analytics_payload(payload: Mapping[str, object]) -> JsonObject:
    safe = _analytics_json_safe(payload)
    if not isinstance(safe, dict):
        raise _UnsafeAdapterResultError
    return safe


def _safe_proposal_payload(payload: Mapping[str, object]) -> JsonObject:
    safe = _analytics_json_safe(payload, proposal=True)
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
        message = "Monarch Lens could not complete the request safely."

    return {"ok": False, "error": {"code": code, "message": message}}


def _parse_calendar_date(value: str | None) -> date | None:
    return calendar_date(value, field_name="date")


def _bounded_items(
    raw_result: Mapping[str, object],
    *,
    maximum: int,
    offset: int = 0,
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
        total_count is not None and total_count > offset + len(items)
    )
    return items, total_count, truncated
