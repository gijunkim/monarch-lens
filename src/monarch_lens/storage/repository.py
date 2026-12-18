"""Transactional repository for normalized Monarch sync data.

The repository deliberately accepts only the normalized adapter records. It
never accepts or persists upstream response payloads.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Literal, TypeGuard, cast
from uuid import uuid4

from sqlcipher3 import dbapi2 as sqlcipher  # type: ignore[import-untyped]

from monarch_lens.storage.database import EncryptedDatabase
from monarch_lens.storage.errors import StorageError
from monarch_lens.storage.migrations import LATEST_SCHEMA_VERSION

if TYPE_CHECKING:
    from monarch_lens.monarch.sync_adapter import (
        SyncAccountRecord,
        SyncCategoryRecord,
        SyncHoldingRecord,
        SyncTransactionRecord,
    )

RunKind = Literal["full", "incremental", "backfill"]
RunState = Literal[
    "fetching",
    "validating",
    "committing",
    "succeeded",
    "failed",
    "abandoned",
]
EntityKind = Literal[
    "account",
    "balance_snapshot",
    "category_group",
    "category",
    "holding",
    "tag",
    "transaction",
]
IssueSeverity = Literal["info", "warning", "error"]

_RUN_KINDS = frozenset({"full", "incremental", "backfill"})
_ACTIVE_STATES = frozenset({"fetching", "validating", "committing"})
_ENTITY_KINDS = frozenset(
    {
        "account",
        "balance_snapshot",
        "category_group",
        "category",
        "holding",
        "tag",
        "transaction",
    }
)
_SEVERITIES = frozenset({"info", "warning", "error"})
_SAFE_CODE_RE = re.compile(r"[a-z][a-z0-9_.-]{0,63}\Z")
_SAFE_DETAIL_KEY_RE = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")
_MANAGED_ISSUE_CODES = frozenset(
    {
        "account_balance_missing",
        "category_group_conflict",
        "category_missing_group",
        "source_count_difference",
        "source_duplicate_records",
        "tag_id_missing",
        "tag_name_conflict",
        "transaction_account_missing",
        "transaction_category_missing",
        "transaction_missing_category",
    }
)


class RepositoryError(StorageError):
    """A normalized sync could not be safely stored."""


class ReconciliationError(RepositoryError):
    """Source counts do not support an atomic publication."""


class SyncAlreadyRunningError(RepositoryError):
    """A second sync was refused while another run remains active."""


@dataclass(frozen=True, slots=True)
class SyncEntityCounts:
    """Progress and reconciliation counters for one source entity."""

    entity_kind: EntityKind
    reported_count: int | None = None
    fetched_count: int = 0
    unique_count: int = 0
    inserted_count: int = 0
    updated_count: int = 0
    unchanged_count: int = 0
    missing_count: int = 0
    page_count: int = 0
    reconciled: bool = False


@dataclass(frozen=True, slots=True)
class DataQualityIssue:
    """Sanitized, deterministic data-quality observation."""

    issue_code: str
    severity: IssueSeverity = "warning"
    entity_kind: EntityKind | None = None
    source_id: str | None = field(default=None, repr=False)
    scope_start: date | None = None
    scope_end: date | None = None
    safe_details: Mapping[str, bool | int | float | None] = field(
        default_factory=dict,
        repr=False,
    )


@dataclass(frozen=True, slots=True)
class SyncRunStatus:
    """Public, payload-free sync status."""

    run_id: str
    kind: RunKind
    status: RunState
    range_start: date
    range_end: date
    snapshot_at: datetime
    started_at: datetime
    heartbeat_at: datetime
    finished_at: datetime | None
    failure_code: str | None
    retry_of_run_id: str | None
    counts: tuple[SyncEntityCounts, ...] = ()


@dataclass(slots=True)
class _ChangeTally:
    inserted: int = 0
    updated: int = 0
    unchanged: int = 0
    missing: int = 0

    def observe(self, disposition: str) -> None:
        if disposition == "inserted":
            self.inserted += 1
        elif disposition == "updated":
            self.updated += 1
        elif disposition == "unchanged":
            self.unchanged += 1
        else:
            raise RepositoryError("The repository produced an invalid change state.")


@dataclass(frozen=True, slots=True)
class _GroupRecord:
    id: str
    name: str | None
    group_type: str | None


@dataclass(frozen=True, slots=True)
class _TagRecord:
    id: str
    name: str | None


def _now() -> datetime:
    return datetime.now(UTC)


def _iso_datetime(value: datetime) -> str:
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise RepositoryError("Sync timestamps must include a timezone.")
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _parse_datetime(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise RepositoryError("Stored sync timestamps are invalid.")
    return parsed.astimezone(UTC)


def _require_date(value: date, *, label: str) -> date:
    if not isinstance(value, date) or isinstance(value, datetime):
        raise RepositoryError(f"{label} must be a calendar date.")
    return value


def _is_valid_identifier(value: object) -> TypeGuard[str]:
    return not (
        not isinstance(value, str)
        or not value
        or len(value) > 512
        or any(ord(character) < 0x20 or ord(character) == 0x7F for character in value)
    )


def _require_identifier(value: object, *, label: str) -> str:
    if not _is_valid_identifier(value):
        raise RepositoryError(f"{label} is invalid.")
    return value


def _validate_decimal(value: str | None, *, label: str) -> None:
    if value is None:
        return
    if not isinstance(value, str) or not value or len(value) > 128:
        raise RepositoryError(f"{label} is invalid.")
    try:
        parsed = Decimal(value)
    except InvalidOperation:
        raise RepositoryError(f"{label} is invalid.") from None
    if not parsed.is_finite():
        raise RepositoryError(f"{label} is invalid.")


def _canonical_hash(
    entity_kind: EntityKind,
    source_id: str,
    payload: Mapping[str, object],
) -> bytes:
    encoded = json.dumps(
        {
            "domain": f"local-money-agent/{entity_kind}/v1",
            "record": payload,
            "source_id": source_id,
        },
        ensure_ascii=True,
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return hashlib.sha256(encoded).digest()


def _safe_details_json(
    details: Mapping[str, bool | int | float | None],
) -> str:
    if len(details) > 32:
        raise RepositoryError("Data-quality issue details are too large.")
    normalized: dict[str, bool | int | float | None] = {}
    for key, value in details.items():
        if not isinstance(key, str) or _SAFE_DETAIL_KEY_RE.fullmatch(key) is None:
            raise RepositoryError("A data-quality issue detail key is invalid.")
        if isinstance(value, float) and (value != value or value in (float("inf"), -float("inf"))):
            raise RepositoryError("A data-quality issue detail value is invalid.")
        if value is not None and not isinstance(value, (bool, int, float)):
            raise RepositoryError("A data-quality issue detail value is invalid.")
        normalized[key] = value
    encoded = json.dumps(
        normalized,
        ensure_ascii=True,
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=True,
    )
    if len(encoded.encode("utf-8")) > 4096:
        raise RepositoryError("Data-quality issue details are too large.")
    return encoded


def _validate_count(count: SyncEntityCounts) -> None:
    if count.entity_kind not in _ENTITY_KINDS:
        raise ReconciliationError("A reconciliation entity is invalid.")
    values = (
        count.fetched_count,
        count.unique_count,
        count.inserted_count,
        count.updated_count,
        count.unchanged_count,
        count.missing_count,
        count.page_count,
    )
    if any(isinstance(value, bool) or not isinstance(value, int) or value < 0 for value in values):
        raise ReconciliationError("A reconciliation count is invalid.")
    if count.reported_count is not None and (
        isinstance(count.reported_count, bool)
        or not isinstance(count.reported_count, int)
        or count.reported_count < 0
    ):
        raise ReconciliationError("A reported reconciliation count is invalid.")
    if count.unique_count > count.fetched_count:
        raise ReconciliationError("Unique source records exceed fetched source records.")


class StorageRepository:
    """Store normalized source records through all-or-nothing publications."""

    def __init__(self, database: EncryptedDatabase) -> None:
        self._database = database

    def begin_run(
        self,
        *,
        kind: RunKind,
        range_start: date,
        range_end: date,
        snapshot_at: datetime,
        retry_of_run_id: str | None = None,
    ) -> SyncRunStatus:
        """Create the sole active run after validating its immutable scope."""

        if kind not in _RUN_KINDS:
            raise RepositoryError("The sync kind is invalid.")
        start = _require_date(range_start, label="range_start")
        end = _require_date(range_end, label="range_end")
        if start > end:
            raise RepositoryError("The sync date range is invalid.")
        snapshot_text = _iso_datetime(snapshot_at)
        if retry_of_run_id is not None:
            _require_identifier(retry_of_run_id, label="retry run identifier")

        run_id = str(uuid4())
        started = _now()
        started_text = _iso_datetime(started)
        try:
            with self._database.connection() as connection:
                connection.execute("BEGIN IMMEDIATE")
                try:
                    active_row = connection.execute(
                        """
                        SELECT 1
                        FROM sync_runs
                        WHERE status IN ('fetching', 'validating', 'committing')
                        LIMIT 1
                        """
                    ).fetchone()
                    if active_row is not None:
                        raise SyncAlreadyRunningError("Another sync run is already active.")
                    if retry_of_run_id is not None:
                        retry_row = connection.execute(
                            "SELECT status FROM sync_runs WHERE run_id = ?",
                            (retry_of_run_id,),
                        ).fetchone()
                        if retry_row is None or retry_row[0] not in {"failed", "abandoned"}:
                            raise RepositoryError(
                                "A retry must reference a failed or abandoned sync run."
                            )
                    connection.execute(
                        """
                        INSERT INTO sync_runs (
                            run_id, kind, status, range_start, range_end,
                            snapshot_at, started_at, heartbeat_at,
                            retry_of_run_id, schema_version
                        ) VALUES (?, ?, 'fetching', ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            run_id,
                            kind,
                            start.isoformat(),
                            end.isoformat(),
                            snapshot_text,
                            started_text,
                            started_text,
                            retry_of_run_id,
                            LATEST_SCHEMA_VERSION,
                        ),
                    )
                    status = self._status_for_run(connection, run_id)
                    connection.execute("COMMIT")
                except Exception:
                    connection.execute("ROLLBACK")
                    raise
                return status
        except RepositoryError:
            raise
        except StorageError:
            raise
        except Exception:
            raise RepositoryError("The sync run could not be started safely.") from None

    def recover_interrupted_runs(
        self,
        *,
        stale_before: datetime | None = None,
    ) -> int:
        """Mark active runs abandoned; callers restart from the first source page."""

        cutoff = _iso_datetime(stale_before or _now())
        finished = _iso_datetime(_now())
        try:
            with self._database.connection() as connection:
                connection.execute("BEGIN IMMEDIATE")
                try:
                    cursor = connection.execute(
                        """
                        UPDATE sync_runs
                        SET status = 'abandoned',
                            finished_at = ?,
                            heartbeat_at = ?,
                            failure_code = 'interrupted'
                        WHERE status IN ('fetching', 'validating', 'committing')
                          AND heartbeat_at <= ?
                        """,
                        (finished, finished, cutoff),
                    )
                    recovered = cursor.rowcount
                    connection.execute("COMMIT")
                except Exception:
                    connection.execute("ROLLBACK")
                    raise
            return int(recovered)
        except StorageError:
            raise
        except Exception:
            raise RepositoryError(
                "Interrupted sync recovery could not be completed safely."
            ) from None

    def heartbeat(
        self,
        run_id: str,
        *,
        counts: Sequence[SyncEntityCounts] = (),
    ) -> None:
        """Persist bounded, payload-free progress for an active fetch."""

        _require_identifier(run_id, label="run identifier")
        count_map = self._count_map(counts)
        heartbeat_text = _iso_datetime(_now())
        try:
            with self._database.connection() as connection:
                connection.execute("BEGIN IMMEDIATE")
                try:
                    cursor = connection.execute(
                        """
                        UPDATE sync_runs
                        SET heartbeat_at = ?
                        WHERE run_id = ?
                          AND status IN ('fetching', 'validating', 'committing')
                        """,
                        (heartbeat_text, run_id),
                    )
                    if cursor.rowcount != 1:
                        raise RepositoryError("The sync run is not active.")
                    for count in count_map.values():
                        connection.execute(
                            """
                            INSERT INTO sync_run_counts (
                                run_id, entity_kind, reported_count,
                                fetched_count, unique_count, page_count, reconciled
                            ) VALUES (?, ?, ?, ?, ?, ?, 0)
                            ON CONFLICT (run_id, entity_kind) DO UPDATE SET
                                reported_count = COALESCE(
                                    excluded.reported_count,
                                    sync_run_counts.reported_count
                                ),
                                fetched_count = MAX(
                                    sync_run_counts.fetched_count,
                                    excluded.fetched_count
                                ),
                                unique_count = MAX(
                                    sync_run_counts.unique_count,
                                    excluded.unique_count
                                ),
                                page_count = MAX(
                                    sync_run_counts.page_count,
                                    excluded.page_count
                                )
                            """,
                            (
                                run_id,
                                count.entity_kind,
                                count.reported_count,
                                count.fetched_count,
                                count.unique_count,
                                count.page_count,
                            ),
                        )
                    connection.execute("COMMIT")
                except Exception:
                    connection.execute("ROLLBACK")
                    raise
        except RepositoryError:
            raise
        except StorageError:
            raise
        except Exception:
            raise RepositoryError("The sync heartbeat could not be stored safely.") from None

    def publish(
        self,
        run_id: str,
        *,
        accounts: Sequence[SyncAccountRecord],
        categories: Sequence[SyncCategoryRecord],
        holdings: Sequence[SyncHoldingRecord] = (),
        transactions: Sequence[SyncTransactionRecord],
        reconciliation: Sequence[SyncEntityCounts],
        issues: Sequence[DataQualityIssue] = (),
    ) -> SyncRunStatus:
        """Atomically publish one completely fetched and reconciled sync."""

        _require_identifier(run_id, label="run identifier")
        account_records = tuple(accounts)
        category_records = tuple(categories)
        holding_records = tuple(holdings)
        transaction_records = tuple(transactions)
        issue_records = list(issues)

        account_ids = self._validate_accounts(account_records)
        category_ids = self._validate_categories(category_records)
        self._validate_holdings(holding_records, account_ids=account_ids)
        self._validate_transactions(transaction_records)
        groups, group_issues = self._derive_groups(category_records)
        tags, tag_issues = self._derive_tags(transaction_records)
        issue_records.extend(group_issues)
        issue_records.extend(tag_issues)

        snapshot_count = 0
        for account in account_records:
            if account.current_balance is None and account.display_balance is None:
                issue_records.append(
                    DataQualityIssue(
                        issue_code="account_balance_missing",
                        entity_kind="account",
                        source_id=account.id,
                    )
                )
            else:
                snapshot_count += 1

        for transaction in transaction_records:
            transaction_day = date.fromisoformat(transaction.date)
            if transaction.account_id not in account_ids:
                issue_records.append(
                    DataQualityIssue(
                        issue_code="transaction_account_missing",
                        entity_kind="transaction",
                        source_id=transaction.id,
                        scope_start=transaction_day,
                        scope_end=transaction_day,
                    )
                )
            if transaction.category_id is not None and transaction.category_id not in category_ids:
                issue_records.append(
                    DataQualityIssue(
                        issue_code="transaction_category_missing",
                        entity_kind="transaction",
                        source_id=transaction.id,
                        scope_start=transaction_day,
                        scope_end=transaction_day,
                    )
                )

        count_map = self._validate_reconciliation(
            reconciliation,
            actual_counts={
                "account": len(account_records),
                "balance_snapshot": snapshot_count,
                "category_group": len(groups),
                "category": len(category_records),
                "holding": len(holding_records),
                "tag": len(tags),
                "transaction": len(transaction_records),
            },
            issues=issue_records,
        )
        self._validate_issues(issue_records)

        tallies = {kind: _ChangeTally() for kind in _ENTITY_KINDS}
        try:
            with self._database.connection() as connection:
                connection.execute("BEGIN IMMEDIATE")
                try:
                    run_row = connection.execute(
                        """
                        SELECT kind, status, range_start, range_end, snapshot_at
                        FROM sync_runs
                        WHERE run_id = ?
                        """,
                        (run_id,),
                    ).fetchone()
                    if run_row is None or run_row["status"] != "fetching":
                        raise RepositoryError("The sync run is not ready for publication.")
                    run_start = date.fromisoformat(run_row["range_start"])
                    run_end = date.fromisoformat(run_row["range_end"])
                    for transaction in transaction_records:
                        transaction_day = date.fromisoformat(transaction.date)
                        if transaction_day < run_start or transaction_day > run_end:
                            raise RepositoryError(
                                "A transaction falls outside the declared sync range."
                            )

                    heartbeat_text = _iso_datetime(_now())
                    connection.execute(
                        """
                        UPDATE sync_runs
                        SET status = 'validating', heartbeat_at = ?
                        WHERE run_id = ?
                        """,
                        (heartbeat_text, run_id),
                    )

                    for account in account_records:
                        disposition = self._upsert_account(connection, run_id, account)
                        tallies["account"].observe(disposition)
                    for holding in holding_records:
                        disposition = self._upsert_holding(connection, run_id, holding)
                        tallies["holding"].observe(disposition)
                    for group in groups:
                        disposition = self._upsert_group(connection, run_id, group)
                        tallies["category_group"].observe(disposition)
                    for category in category_records:
                        disposition = self._upsert_category(connection, run_id, category)
                        tallies["category"].observe(disposition)
                    for tag in tags:
                        disposition = self._upsert_tag(connection, run_id, tag)
                        tallies["tag"].observe(disposition)
                    for account in account_records:
                        if account.current_balance is None and account.display_balance is None:
                            continue
                        disposition = self._insert_balance_snapshot(
                            connection,
                            run_id,
                            run_row["snapshot_at"],
                            account,
                        )
                        tallies["balance_snapshot"].observe(disposition)
                    for transaction in transaction_records:
                        disposition = self._upsert_transaction(
                            connection,
                            run_id,
                            transaction,
                        )
                        tallies["transaction"].observe(disposition)

                    run_kind = cast(RunKind, run_row["kind"])
                    self._mark_missing(
                        connection,
                        run_id=run_id,
                        run_kind=run_kind,
                        run_start=run_start,
                        run_end=run_end,
                        tallies=tallies,
                    )
                    self._store_issues(
                        connection,
                        run_id=run_id,
                        run_kind=run_kind,
                        run_start=run_start,
                        run_end=run_end,
                        issues=issue_records,
                    )

                    committing_cursor = connection.execute(
                        """
                        UPDATE sync_runs
                        SET status = 'committing', heartbeat_at = ?
                        WHERE run_id = ? AND status = 'validating'
                        """,
                        (_iso_datetime(_now()), run_id),
                    )
                    if committing_cursor.rowcount != 1:
                        raise RepositoryError("The sync publication state changed unexpectedly.")
                    self._store_final_counts(
                        connection,
                        run_id=run_id,
                        inputs=count_map,
                        tallies=tallies,
                    )
                    finished_text = _iso_datetime(_now())
                    cursor = connection.execute(
                        """
                        UPDATE sync_runs
                        SET status = 'succeeded',
                            heartbeat_at = ?,
                            finished_at = ?,
                            failure_code = NULL
                        WHERE run_id = ? AND status = 'committing'
                        """,
                        (finished_text, finished_text, run_id),
                    )
                    if cursor.rowcount != 1:
                        raise RepositoryError("The sync publication state changed unexpectedly.")
                    status = self._status_for_run(connection, run_id)
                    connection.execute("COMMIT")
                except Exception:
                    connection.execute("ROLLBACK")
                    raise
                return status
        except RepositoryError:
            raise
        except StorageError:
            raise
        except Exception:
            raise RepositoryError("The sync could not be published safely.") from None

    def mark_failed(self, run_id: str, *, failure_code: str) -> SyncRunStatus:
        """Finish an active run with a sanitized machine-readable failure code."""

        _require_identifier(run_id, label="run identifier")
        if not isinstance(failure_code, str) or _SAFE_CODE_RE.fullmatch(failure_code) is None:
            raise RepositoryError("The sync failure code is invalid.")
        finished_text = _iso_datetime(_now())
        try:
            with self._database.connection() as connection:
                connection.execute("BEGIN IMMEDIATE")
                try:
                    row = connection.execute(
                        "SELECT status, failure_code FROM sync_runs WHERE run_id = ?",
                        (run_id,),
                    ).fetchone()
                    if row is None:
                        raise RepositoryError("The sync run does not exist.")
                    if row["status"] in _ACTIVE_STATES:
                        connection.execute(
                            """
                            UPDATE sync_runs
                            SET status = 'failed',
                                heartbeat_at = ?,
                                finished_at = ?,
                                failure_code = ?
                            WHERE run_id = ?
                            """,
                            (finished_text, finished_text, failure_code, run_id),
                        )
                    elif row["status"] not in {"failed", "abandoned"}:
                        raise RepositoryError("A successful sync run cannot be marked failed.")
                    status = self._status_for_run(connection, run_id)
                    connection.execute("COMMIT")
                except Exception:
                    connection.execute("ROLLBACK")
                    raise
                return status
        except RepositoryError:
            raise
        except StorageError:
            raise
        except Exception:
            raise RepositoryError("The sync failure could not be stored safely.") from None

    def latest_status(self) -> SyncRunStatus | None:
        """Return the newest payload-free sync status."""

        return self._latest_status_where()

    def latest_successful_status(self) -> SyncRunStatus | None:
        """Return the newest successful sync for downstream freshness checks."""

        return self._latest_status_where(status="succeeded")

    def _latest_status_where(
        self,
        *,
        status: RunState | None = None,
    ) -> SyncRunStatus | None:
        try:
            with self._database.connection() as connection:
                return self.read_status(connection, status=status)
        except StorageError:
            raise
        except Exception:
            raise RepositoryError("The latest sync status could not be read safely.") from None

    def read_status(
        self, connection: sqlcipher.Connection, *, status: RunState | None = None
    ) -> SyncRunStatus | None:
        """Read within the caller's transaction so freshness and data agree."""
        if status is None:
            row = connection.execute(
                """
                SELECT run_id
                FROM sync_runs
                ORDER BY started_at DESC, run_id DESC
                LIMIT 1
                """
            ).fetchone()
        else:
            row = connection.execute(
                """
                SELECT run_id
                FROM sync_runs
                WHERE status = ?
                ORDER BY started_at DESC, run_id DESC
                LIMIT 1
                """,
                (status,),
            ).fetchone()
        if row is None:
            return None
        return self._status_for_run(connection, row["run_id"])

    @staticmethod
    def _count_map(
        counts: Sequence[SyncEntityCounts],
    ) -> dict[EntityKind, SyncEntityCounts]:
        result: dict[EntityKind, SyncEntityCounts] = {}
        for count in counts:
            _validate_count(count)
            if count.entity_kind in result:
                raise ReconciliationError("A reconciliation entity is duplicated.")
            result[count.entity_kind] = count
        return result

    def _validate_reconciliation(
        self,
        counts: Sequence[SyncEntityCounts],
        *,
        actual_counts: Mapping[EntityKind, int],
        issues: list[DataQualityIssue],
    ) -> dict[EntityKind, SyncEntityCounts]:
        supplied = self._count_map(counts)
        for required in ("account", "category", "holding", "transaction"):
            count = supplied.get(required)
            if count is None:
                raise ReconciliationError("Required source reconciliation is missing.")
            if not count.reconciled:
                raise ReconciliationError("A required source entity is not reconciled.")
            if (
                count.reported_count is None
                or count.reported_count != count.fetched_count
                or count.fetched_count != count.unique_count
            ):
                raise ReconciliationError("Required source counts do not reconcile exactly.")

        result: dict[EntityKind, SyncEntityCounts] = {}
        for entity_kind, actual in actual_counts.items():
            count = supplied.get(entity_kind)
            if count is None:
                count = SyncEntityCounts(
                    entity_kind=entity_kind,
                    reported_count=actual,
                    fetched_count=actual,
                    unique_count=actual,
                    page_count=1 if actual else 0,
                    reconciled=True,
                )
            if count.unique_count != actual:
                raise ReconciliationError(
                    "Normalized records do not match the reconciled unique count."
                )
            if not count.reconciled:
                raise ReconciliationError("A published source entity is not reconciled.")
            if count.reported_count is not None and count.reported_count != count.fetched_count:
                issues.append(
                    DataQualityIssue(
                        issue_code="source_count_difference",
                        severity="warning",
                        entity_kind=entity_kind,
                        safe_details={
                            "fetched_count": count.fetched_count,
                            "reported_count": count.reported_count,
                        },
                    )
                )
            if count.fetched_count != count.unique_count:
                issues.append(
                    DataQualityIssue(
                        issue_code="source_duplicate_records",
                        severity="warning",
                        entity_kind=entity_kind,
                        safe_details={
                            "fetched_count": count.fetched_count,
                            "unique_count": count.unique_count,
                        },
                    )
                )
            result[entity_kind] = count
        return result

    @staticmethod
    def _validate_accounts(accounts: Sequence[SyncAccountRecord]) -> set[str]:
        identifiers: set[str] = set()
        for account in accounts:
            account_id = _require_identifier(account.id, label="account identifier")
            if account_id in identifiers:
                raise ReconciliationError("Normalized accounts contain a duplicate identifier.")
            identifiers.add(account_id)
            _validate_decimal(account.current_balance, label="current account balance")
            _validate_decimal(account.display_balance, label="display account balance")
        return identifiers

    @staticmethod
    def _validate_categories(categories: Sequence[SyncCategoryRecord]) -> set[str]:
        identifiers: set[str] = set()
        for category in categories:
            category_id = _require_identifier(category.id, label="category identifier")
            if category_id in identifiers:
                raise ReconciliationError("Normalized categories contain a duplicate identifier.")
            identifiers.add(category_id)
            if not isinstance(category.name, str) or not category.name:
                raise RepositoryError("A normalized category name is invalid.")
            if category.group_id is not None:
                _require_identifier(category.group_id, label="category group identifier")
        return identifiers

    @staticmethod
    def _validate_holdings(
        holdings: Sequence[SyncHoldingRecord],
        *,
        account_ids: set[str],
    ) -> set[str]:
        identifiers: set[str] = set()
        for holding in holdings:
            holding_id = _require_identifier(holding.id, label="holding identifier")
            if holding_id in identifiers:
                raise ReconciliationError("Normalized holdings contain a duplicate identifier.")
            identifiers.add(holding_id)
            account_id = _require_identifier(
                holding.account_id,
                label="holding account identifier",
            )
            if account_id not in account_ids:
                raise ReconciliationError("A normalized holding references an unknown account.")
            if holding.security_id is not None:
                _require_identifier(holding.security_id, label="holding security identifier")
            for label, value in (
                ("holding quantity", holding.quantity),
                ("holding basis", holding.basis),
                ("holding value", holding.total_value),
                ("holding price", holding.current_price),
                ("holding one-day change", holding.one_day_change_dollars),
                ("holding one-day percentage change", holding.one_day_change_percent),
            ):
                _validate_decimal(value, label=label)
            if not isinstance(holding.is_manual, bool):
                raise RepositoryError("A normalized holding manual flag is invalid.")
        return identifiers

    @staticmethod
    def _validate_transactions(transactions: Sequence[SyncTransactionRecord]) -> set[str]:
        identifiers: set[str] = set()
        for transaction in transactions:
            transaction_id = _require_identifier(
                transaction.id,
                label="transaction identifier",
            )
            if transaction_id in identifiers:
                raise ReconciliationError("Normalized transactions contain a duplicate identifier.")
            identifiers.add(transaction_id)
            _require_identifier(transaction.account_id, label="transaction account identifier")
            try:
                transaction_day = date.fromisoformat(transaction.date)
            except (TypeError, ValueError):
                raise RepositoryError("A normalized transaction date is invalid.") from None
            if transaction_day.isoformat() != transaction.date:
                raise RepositoryError("A normalized transaction date is invalid.")
            _validate_decimal(transaction.amount, label="transaction amount")
        return identifiers

    @staticmethod
    def _derive_groups(
        categories: Sequence[SyncCategoryRecord],
    ) -> tuple[tuple[_GroupRecord, ...], list[DataQualityIssue]]:
        groups: dict[str, _GroupRecord] = {}
        issues: list[DataQualityIssue] = []
        for category in categories:
            if category.group_id is None:
                continue
            candidate = _GroupRecord(
                id=category.group_id,
                name=category.group_name,
                group_type=category.group_type,
            )
            existing = groups.get(candidate.id)
            if existing is None:
                groups[candidate.id] = candidate
            elif existing != candidate:
                choices = sorted(
                    (existing, candidate),
                    key=lambda item: (item.name or "", item.group_type or ""),
                )
                groups[candidate.id] = choices[0]
                issues.append(
                    DataQualityIssue(
                        issue_code="category_group_conflict",
                        entity_kind="category_group",
                        source_id=candidate.id,
                    )
                )
        return tuple(groups[key] for key in sorted(groups)), issues

    @staticmethod
    def _derive_tags(
        transactions: Sequence[SyncTransactionRecord],
    ) -> tuple[tuple[_TagRecord, ...], list[DataQualityIssue]]:
        tags: dict[str, _TagRecord] = {}
        issues: list[DataQualityIssue] = []
        for transaction in transactions:
            for tag in transaction.tags:
                tag_id = getattr(tag, "id", None)
                tag_name = getattr(tag, "name", None)
                if not _is_valid_identifier(tag_id):
                    issues.append(
                        DataQualityIssue(
                            issue_code="tag_id_missing",
                            entity_kind="transaction",
                            source_id=transaction.id,
                            scope_start=date.fromisoformat(transaction.date),
                            scope_end=date.fromisoformat(transaction.date),
                            safe_details={"tag_name_present": bool(tag_name)},
                        )
                    )
                    continue
                candidate = _TagRecord(id=tag_id, name=tag_name)
                existing = tags.get(tag_id)
                if existing is None:
                    tags[tag_id] = candidate
                elif (
                    existing.name is not None
                    and candidate.name is not None
                    and existing.name != candidate.name
                ):
                    tags[tag_id] = min((existing, candidate), key=lambda item: item.name or "")
                    issues.append(
                        DataQualityIssue(
                            issue_code="tag_name_conflict",
                            entity_kind="tag",
                            source_id=tag_id,
                        )
                    )
                elif existing.name is None and candidate.name is not None:
                    tags[tag_id] = candidate
        return tuple(tags[key] for key in sorted(tags)), issues

    @staticmethod
    def _validate_issues(issues: Sequence[DataQualityIssue]) -> None:
        for issue in issues:
            if (
                not isinstance(issue.issue_code, str)
                or issue.issue_code not in _MANAGED_ISSUE_CODES
            ):
                raise RepositoryError("A data-quality issue code is invalid.")
            if issue.severity not in _SEVERITIES:
                raise RepositoryError("A data-quality issue severity is invalid.")
            if issue.entity_kind is not None and issue.entity_kind not in _ENTITY_KINDS:
                raise RepositoryError("A data-quality issue entity is invalid.")
            if issue.source_id is not None:
                _require_identifier(issue.source_id, label="data-quality source identifier")
            if (issue.scope_start is None) != (issue.scope_end is None):
                raise RepositoryError("A data-quality issue scope is incomplete.")
            if issue.scope_start is not None and issue.scope_end is not None:
                _require_date(issue.scope_start, label="issue scope start")
                _require_date(issue.scope_end, label="issue scope end")
                if issue.scope_start > issue.scope_end:
                    raise RepositoryError("A data-quality issue scope is invalid.")
            _safe_details_json(issue.safe_details)

    @staticmethod
    def _source_record(
        connection: sqlcipher.Connection,
        *,
        run_id: str,
        entity_kind: EntityKind,
        source_id: str,
        source_hash: bytes,
        source_updated_at: str | None,
        table: str,
        id_column: str,
        current_source_column: str = "current_source_record_id",
        current_order_by: str = "",
    ) -> tuple[int, str]:
        current_query = f"""
            SELECT source_records.source_record_id, source_records.source_hash
            FROM {table}
            JOIN source_records
              ON source_records.source_record_id = {table}.{current_source_column}
            WHERE {table}.{id_column} = ?
            {current_order_by}
            LIMIT 1
            """  # noqa: S608 -- table names are internal constants.
        current = connection.execute(current_query, (source_id,)).fetchone()
        if current is None:
            disposition = "inserted"
        elif hmac.compare_digest(bytes(current[1]), source_hash):
            disposition = "unchanged"
        else:
            disposition = "updated"

        if disposition == "unchanged":
            source_record_id = int(current[0])
            connection.execute(
                """
                UPDATE source_records
                SET source_updated_at = COALESCE(?, source_updated_at),
                    last_seen_run_id = ?
                WHERE source_record_id = ?
                """,
                (source_updated_at, run_id, source_record_id),
            )
            return source_record_id, disposition

        cursor = connection.execute(
            """
            INSERT INTO source_records (
                entity_kind, source_id, source_hash, source_updated_at,
                first_seen_run_id, last_seen_run_id
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                entity_kind,
                source_id,
                source_hash,
                source_updated_at,
                run_id,
                run_id,
            ),
        )
        source_record_id = cursor.lastrowid
        if not isinstance(source_record_id, int) or source_record_id <= 0:
            raise RepositoryError("A normalized source record could not be versioned.")
        return source_record_id, disposition

    def _upsert_account(
        self,
        connection: sqlcipher.Connection,
        run_id: str,
        account: SyncAccountRecord,
    ) -> str:
        payload: dict[str, object] = {
            "created_at": account.created_at,
            "deactivated_at": account.deactivated_at,
            "display_last_updated_at": account.display_last_updated_at,
            "hide_from_list": account.hide_from_list,
            "hide_transactions_from_reports": account.hide_transactions_from_reports,
            "include_balance_in_net_worth": account.include_balance_in_net_worth,
            "include_in_net_worth": account.include_in_net_worth,
            "institution_name": account.institution_name,
            "is_active": account.is_active,
            "is_asset": account.is_asset,
            "is_hidden": account.is_hidden,
            "is_manual": account.is_manual,
            "name": account.name,
            "subtype_display": account.subtype_display,
            "subtype_name": account.subtype_name,
            "type_display": account.type_display,
            "type_name": account.type_name,
            "updated_at": account.updated_at,
        }
        source_record_id, disposition = self._source_record(
            connection,
            run_id=run_id,
            entity_kind="account",
            source_id=account.id,
            source_hash=_canonical_hash("account", account.id, payload),
            source_updated_at=account.updated_at,
            table="accounts",
            id_column="account_id",
        )
        connection.execute(
            """
            INSERT INTO accounts (
                account_id, current_source_record_id, display_name,
                type_name, type_display, subtype_name, subtype_display,
                institution_name, is_asset, is_active, is_hidden,
                hide_from_list, hide_transactions_from_reports,
                include_in_net_worth, include_balance_in_net_worth,
                is_manual, deactivated_at, created_at, updated_at,
                display_last_updated_at, first_seen_run_id, last_seen_run_id
            ) VALUES (
                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
            )
            ON CONFLICT (account_id) DO UPDATE SET
                current_source_record_id = excluded.current_source_record_id,
                display_name = excluded.display_name,
                type_name = excluded.type_name,
                type_display = excluded.type_display,
                subtype_name = excluded.subtype_name,
                subtype_display = excluded.subtype_display,
                institution_name = excluded.institution_name,
                is_asset = excluded.is_asset,
                is_active = excluded.is_active,
                is_hidden = excluded.is_hidden,
                hide_from_list = excluded.hide_from_list,
                hide_transactions_from_reports = excluded.hide_transactions_from_reports,
                include_in_net_worth = excluded.include_in_net_worth,
                include_balance_in_net_worth = excluded.include_balance_in_net_worth,
                is_manual = excluded.is_manual,
                deactivated_at = excluded.deactivated_at,
                created_at = excluded.created_at,
                updated_at = excluded.updated_at,
                display_last_updated_at = excluded.display_last_updated_at,
                last_seen_run_id = excluded.last_seen_run_id,
                missing_since_run_id = NULL
            """,
            (
                account.id,
                source_record_id,
                account.name,
                account.type_name,
                account.type_display,
                account.subtype_name,
                account.subtype_display,
                account.institution_name,
                int(account.is_asset),
                int(account.is_active),
                int(account.is_hidden),
                int(account.hide_from_list),
                int(account.hide_transactions_from_reports),
                int(account.include_in_net_worth),
                int(account.include_balance_in_net_worth),
                int(account.is_manual),
                account.deactivated_at,
                account.created_at,
                account.updated_at,
                account.display_last_updated_at,
                run_id,
                run_id,
            ),
        )
        return disposition

    def _upsert_holding(
        self,
        connection: sqlcipher.Connection,
        run_id: str,
        holding: SyncHoldingRecord,
    ) -> str:
        payload: dict[str, object] = {
            "account_id": holding.account_id,
            "basis": holding.basis,
            "current_price": holding.current_price,
            "is_manual": holding.is_manual,
            "last_synced_at": holding.last_synced_at,
            "name": holding.name,
            "one_day_change_dollars": holding.one_day_change_dollars,
            "one_day_change_percent": holding.one_day_change_percent,
            "price_updated_at": holding.price_updated_at,
            "quantity": holding.quantity,
            "security_id": holding.security_id,
            "security_type": holding.security_type,
            "security_type_display": holding.security_type_display,
            "ticker": holding.ticker,
            "total_value": holding.total_value,
        }
        source_hash = _canonical_hash("holding", holding.id, payload)
        current = connection.execute(
            """
            SELECT r.holding_source_record_id, r.source_hash
            FROM holdings AS h
            JOIN holding_source_records AS r
              ON r.holding_source_record_id = h.current_source_record_id
            WHERE h.holding_id = ?
            """,
            (holding.id,),
        ).fetchone()
        if current is None:
            disposition = "inserted"
        elif hmac.compare_digest(bytes(current["source_hash"]), source_hash):
            disposition = "unchanged"
        else:
            disposition = "updated"

        source_updated_at = holding.last_synced_at or holding.price_updated_at
        if disposition == "unchanged":
            source_record_id = int(current["holding_source_record_id"])
            connection.execute(
                """
                UPDATE holding_source_records
                SET source_updated_at = COALESCE(?, source_updated_at),
                    last_seen_run_id = ?
                WHERE holding_source_record_id = ?
                """,
                (source_updated_at, run_id, source_record_id),
            )
        else:
            cursor = connection.execute(
                """
                INSERT INTO holding_source_records (
                    holding_id, source_hash, source_updated_at,
                    first_seen_run_id, last_seen_run_id
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (
                    holding.id,
                    source_hash,
                    source_updated_at,
                    run_id,
                    run_id,
                ),
            )
            source_record_id = cursor.lastrowid
            if not isinstance(source_record_id, int) or source_record_id <= 0:
                raise RepositoryError("A normalized holding could not be versioned.")

        connection.execute(
            """
            INSERT INTO holdings (
                holding_id, current_source_record_id, account_id, security_id,
                security_name, ticker, security_type, security_type_display,
                quantity, basis, total_value, current_price, price_updated_at,
                one_day_change_dollars, one_day_change_percent, is_manual,
                last_synced_at, first_seen_run_id, last_seen_run_id
            ) VALUES (
                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
            )
            ON CONFLICT (holding_id) DO UPDATE SET
                current_source_record_id = excluded.current_source_record_id,
                account_id = excluded.account_id,
                security_id = excluded.security_id,
                security_name = excluded.security_name,
                ticker = excluded.ticker,
                security_type = excluded.security_type,
                security_type_display = excluded.security_type_display,
                quantity = excluded.quantity,
                basis = excluded.basis,
                total_value = excluded.total_value,
                current_price = excluded.current_price,
                price_updated_at = excluded.price_updated_at,
                one_day_change_dollars = excluded.one_day_change_dollars,
                one_day_change_percent = excluded.one_day_change_percent,
                is_manual = excluded.is_manual,
                last_synced_at = excluded.last_synced_at,
                last_seen_run_id = excluded.last_seen_run_id,
                missing_since_run_id = NULL
            """,
            (
                holding.id,
                source_record_id,
                holding.account_id,
                holding.security_id,
                holding.name,
                holding.ticker,
                holding.security_type,
                holding.security_type_display,
                holding.quantity,
                holding.basis,
                holding.total_value,
                holding.current_price,
                holding.price_updated_at,
                holding.one_day_change_dollars,
                holding.one_day_change_percent,
                int(holding.is_manual),
                holding.last_synced_at,
                run_id,
                run_id,
            ),
        )
        return disposition

    def _upsert_group(
        self,
        connection: sqlcipher.Connection,
        run_id: str,
        group: _GroupRecord,
    ) -> str:
        payload: dict[str, object] = {"group_type": group.group_type, "name": group.name}
        source_record_id, disposition = self._source_record(
            connection,
            run_id=run_id,
            entity_kind="category_group",
            source_id=group.id,
            source_hash=_canonical_hash("category_group", group.id, payload),
            source_updated_at=None,
            table="category_groups",
            id_column="category_group_id",
        )
        connection.execute(
            """
            INSERT INTO category_groups (
                category_group_id, current_source_record_id, name, group_type,
                first_seen_run_id, last_seen_run_id
            ) VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT (category_group_id) DO UPDATE SET
                current_source_record_id = excluded.current_source_record_id,
                name = excluded.name,
                group_type = excluded.group_type,
                last_seen_run_id = excluded.last_seen_run_id,
                missing_since_run_id = NULL
            """,
            (group.id, source_record_id, group.name, group.group_type, run_id, run_id),
        )
        return disposition

    def _upsert_category(
        self,
        connection: sqlcipher.Connection,
        run_id: str,
        category: SyncCategoryRecord,
    ) -> str:
        payload: dict[str, object] = {
            "created_at": category.created_at,
            "group_id": category.group_id,
            "group_name": category.group_name,
            "group_type": category.group_type,
            "is_disabled": category.is_disabled,
            "is_system_category": category.is_system_category,
            "name": category.name,
            "order": category.order,
            "system_category": category.system_category,
            "updated_at": category.updated_at,
        }
        source_record_id, disposition = self._source_record(
            connection,
            run_id=run_id,
            entity_kind="category",
            source_id=category.id,
            source_hash=_canonical_hash("category", category.id, payload),
            source_updated_at=category.updated_at,
            table="categories",
            id_column="category_id",
        )
        connection.execute(
            """
            INSERT INTO categories (
                category_id, current_source_record_id, category_group_id,
                name, sort_order, system_category, is_system_category,
                is_disabled, created_at, updated_at,
                first_seen_run_id, last_seen_run_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (category_id) DO UPDATE SET
                current_source_record_id = excluded.current_source_record_id,
                category_group_id = excluded.category_group_id,
                name = excluded.name,
                sort_order = excluded.sort_order,
                system_category = excluded.system_category,
                is_system_category = excluded.is_system_category,
                is_disabled = excluded.is_disabled,
                created_at = excluded.created_at,
                updated_at = excluded.updated_at,
                last_seen_run_id = excluded.last_seen_run_id,
                missing_since_run_id = NULL
            """,
            (
                category.id,
                source_record_id,
                category.group_id,
                category.name,
                category.order,
                category.system_category,
                int(category.is_system_category),
                int(category.is_disabled),
                category.created_at,
                category.updated_at,
                run_id,
                run_id,
            ),
        )
        return disposition

    def _upsert_tag(
        self,
        connection: sqlcipher.Connection,
        run_id: str,
        tag: _TagRecord,
    ) -> str:
        payload: dict[str, object] = {"name": tag.name}
        source_record_id, disposition = self._source_record(
            connection,
            run_id=run_id,
            entity_kind="tag",
            source_id=tag.id,
            source_hash=_canonical_hash("tag", tag.id, payload),
            source_updated_at=None,
            table="tags",
            id_column="tag_id",
        )
        connection.execute(
            """
            INSERT INTO tags (
                tag_id, current_source_record_id, name,
                first_seen_run_id, last_seen_run_id
            ) VALUES (?, ?, ?, ?, ?)
            ON CONFLICT (tag_id) DO UPDATE SET
                current_source_record_id = excluded.current_source_record_id,
                name = excluded.name,
                last_seen_run_id = excluded.last_seen_run_id,
                missing_since_run_id = NULL
            """,
            (tag.id, source_record_id, tag.name, run_id, run_id),
        )
        return disposition

    def _insert_balance_snapshot(
        self,
        connection: sqlcipher.Connection,
        run_id: str,
        snapshot_at: str,
        account: SyncAccountRecord,
    ) -> str:
        payload: dict[str, object] = {
            "account_id": account.id,
            "current_balance": account.current_balance,
            "display_balance": account.display_balance,
            "source_balance_at": account.display_last_updated_at,
        }
        source_record_id, _ = self._source_record(
            connection,
            run_id=run_id,
            entity_kind="balance_snapshot",
            source_id=account.id,
            source_hash=_canonical_hash("balance_snapshot", account.id, payload),
            source_updated_at=account.display_last_updated_at,
            table="account_balance_snapshots",
            id_column="account_id",
            current_source_column="source_record_id",
            current_order_by="ORDER BY snapshot_id DESC",
        )
        existing = connection.execute(
            """
            SELECT source_record_id
            FROM account_balance_snapshots
            WHERE account_id = ? AND sync_run_id = ?
            """,
            (account.id, run_id),
        ).fetchone()
        disposition = (
            "inserted"
            if existing is None
            else ("unchanged" if int(existing[0]) == source_record_id else "updated")
        )
        connection.execute(
            """
            INSERT INTO account_balance_snapshots (
                account_id, sync_run_id, source_record_id, snapshot_at,
                source_balance_at, current_balance, display_balance, currency_code
            ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL)
            ON CONFLICT (account_id, sync_run_id) DO UPDATE SET
                source_record_id = excluded.source_record_id,
                snapshot_at = excluded.snapshot_at,
                source_balance_at = excluded.source_balance_at,
                current_balance = excluded.current_balance,
                display_balance = excluded.display_balance
            """,
            (
                account.id,
                run_id,
                source_record_id,
                snapshot_at,
                account.display_last_updated_at,
                account.current_balance,
                account.display_balance,
            ),
        )
        return disposition

    def _upsert_transaction(
        self,
        connection: sqlcipher.Connection,
        run_id: str,
        transaction: SyncTransactionRecord,
    ) -> str:
        valid_tags = sorted(
            (
                {"id": tag.id, "name": tag.name}
                for tag in transaction.tags
                if _is_valid_identifier(getattr(tag, "id", None))
            ),
            key=lambda item: cast(str, item["id"]),
        )
        payload: dict[str, object] = {
            "account_id": transaction.account_id,
            "account_name": transaction.account_name,
            "amount": transaction.amount,
            "category_id": transaction.category_id,
            "category_name": transaction.category_name,
            "created_at": transaction.created_at,
            "date": transaction.date,
            "hide_from_reports": transaction.hide_from_reports,
            "is_pending": transaction.is_pending,
            "is_recurring": transaction.is_recurring,
            "is_split_transaction": transaction.is_split_transaction,
            "merchant_id": transaction.merchant_id,
            "merchant_name": transaction.merchant_name,
            "needs_review": transaction.needs_review,
            "review_status": transaction.review_status,
            "statement_name": transaction.statement_name,
            "tags": valid_tags,
            "updated_at": transaction.updated_at,
        }
        source_record_id, disposition = self._source_record(
            connection,
            run_id=run_id,
            entity_kind="transaction",
            source_id=transaction.id,
            source_hash=_canonical_hash("transaction", transaction.id, payload),
            source_updated_at=transaction.updated_at,
            table="transactions",
            id_column="transaction_id",
        )
        connection.execute(
            """
            INSERT INTO transactions (
                transaction_id, current_source_record_id, source_account_id,
                transaction_date, amount, account_name, merchant_id,
                merchant_name, statement_name, category_id, category_name,
                is_pending, is_recurring, is_split, hide_from_reports,
                needs_review, review_status, created_at, updated_at,
                first_seen_run_id, last_seen_run_id
            ) VALUES (
                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
            )
            ON CONFLICT (transaction_id) DO UPDATE SET
                current_source_record_id = excluded.current_source_record_id,
                source_account_id = excluded.source_account_id,
                transaction_date = excluded.transaction_date,
                amount = excluded.amount,
                account_name = excluded.account_name,
                merchant_id = excluded.merchant_id,
                merchant_name = excluded.merchant_name,
                statement_name = excluded.statement_name,
                category_id = excluded.category_id,
                category_name = excluded.category_name,
                is_pending = excluded.is_pending,
                is_recurring = excluded.is_recurring,
                is_split = excluded.is_split,
                hide_from_reports = excluded.hide_from_reports,
                needs_review = excluded.needs_review,
                review_status = excluded.review_status,
                created_at = excluded.created_at,
                updated_at = excluded.updated_at,
                last_seen_run_id = excluded.last_seen_run_id,
                missing_since_run_id = NULL
            """,
            (
                transaction.id,
                source_record_id,
                transaction.account_id,
                transaction.date,
                transaction.amount,
                transaction.account_name,
                transaction.merchant_id,
                transaction.merchant_name,
                transaction.statement_name,
                transaction.category_id,
                transaction.category_name,
                int(transaction.is_pending),
                int(transaction.is_recurring),
                int(transaction.is_split_transaction),
                int(transaction.hide_from_reports),
                int(transaction.needs_review),
                transaction.review_status,
                transaction.created_at,
                transaction.updated_at,
                run_id,
                run_id,
            ),
        )
        connection.execute(
            "DELETE FROM transaction_tags WHERE transaction_id = ?",
            (transaction.id,),
        )
        for tag in valid_tags:
            connection.execute(
                """
                INSERT INTO transaction_tags (transaction_id, tag_id)
                VALUES (?, ?)
                """,
                (transaction.id, tag["id"]),
            )
        return disposition

    @staticmethod
    def _mark_missing(
        connection: sqlcipher.Connection,
        *,
        run_id: str,
        run_kind: RunKind,
        run_start: date,
        run_end: date,
        tallies: Mapping[str, _ChangeTally],
    ) -> None:
        transaction_cursor = connection.execute(
            """
            UPDATE transactions
            SET missing_since_run_id = ?
            WHERE transaction_date BETWEEN ? AND ?
              AND last_seen_run_id <> ?
              AND is_pending = 0
              AND missing_since_run_id IS NULL
            """,
            (run_id, run_start.isoformat(), run_end.isoformat(), run_id),
        )
        tallies["transaction"].missing = int(transaction_cursor.rowcount)

        if run_kind != "full":
            return
        for table, kind in (
            ("accounts", "account"),
            ("category_groups", "category_group"),
            ("categories", "category"),
            ("holdings", "holding"),
        ):
            missing_query = f"""
                UPDATE {table}
                SET missing_since_run_id = ?
                WHERE last_seen_run_id <> ?
                  AND missing_since_run_id IS NULL
                """  # noqa: S608 -- table names are internal constants.
            cursor = connection.execute(missing_query, (run_id, run_id))
            tallies[kind].missing = int(cursor.rowcount)

    @staticmethod
    def _issue_fingerprint(issue: DataQualityIssue, details_json: str) -> bytes:
        return hashlib.sha256(
            json.dumps(
                {
                    "details": json.loads(details_json),
                    "entity_kind": issue.entity_kind,
                    "issue_code": issue.issue_code,
                    "scope_end": (
                        issue.scope_end.isoformat() if issue.scope_end is not None else None
                    ),
                    "scope_start": (
                        issue.scope_start.isoformat() if issue.scope_start is not None else None
                    ),
                    "source_id": issue.source_id,
                },
                ensure_ascii=True,
                separators=(",", ":"),
                sort_keys=True,
            ).encode("utf-8")
        ).digest()

    def _store_issues(
        self,
        connection: sqlcipher.Connection,
        *,
        run_id: str,
        run_kind: RunKind,
        run_start: date,
        run_end: date,
        issues: Sequence[DataQualityIssue],
    ) -> None:
        seen: set[bytes] = set()
        for issue in issues:
            details_json = _safe_details_json(issue.safe_details)
            fingerprint = self._issue_fingerprint(issue, details_json)
            if fingerprint in seen:
                continue
            seen.add(fingerprint)
            connection.execute(
                """
                INSERT INTO data_quality_issues (
                    fingerprint, issue_code, severity, entity_kind, source_id,
                    scope_start, scope_end, safe_details_json, status,
                    first_detected_run_id, last_detected_run_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?)
                ON CONFLICT (fingerprint) DO UPDATE SET
                    severity = excluded.severity,
                    status = 'open',
                    last_detected_run_id = excluded.last_detected_run_id,
                    resolved_run_id = NULL,
                    detected_count = data_quality_issues.detected_count + 1
                """,
                (
                    fingerprint,
                    issue.issue_code,
                    issue.severity,
                    issue.entity_kind,
                    issue.source_id,
                    issue.scope_start.isoformat() if issue.scope_start is not None else None,
                    issue.scope_end.isoformat() if issue.scope_end is not None else None,
                    details_json,
                    run_id,
                    run_id,
                ),
            )

        placeholders = ",".join("?" for _ in _MANAGED_ISSUE_CODES)
        candidates_query = f"""
            SELECT fingerprint, scope_start, scope_end
            FROM data_quality_issues
            WHERE status = 'open'
              AND issue_code IN ({placeholders})
            """  # noqa: S608 -- values remain bound parameters.
        candidates = connection.execute(
            candidates_query,
            tuple(sorted(_MANAGED_ISSUE_CODES)),
        ).fetchall()
        for row in candidates:
            fingerprint = bytes(row["fingerprint"])
            if fingerprint in seen:
                continue
            scope_start = row["scope_start"]
            scope_end = row["scope_end"]
            in_scope = (
                scope_start is not None
                and scope_end is not None
                and run_start.isoformat() <= scope_start
                and scope_end <= run_end.isoformat()
            )
            inventory_scope = scope_start is None and scope_end is None and run_kind == "full"
            if in_scope or inventory_scope:
                connection.execute(
                    """
                    UPDATE data_quality_issues
                    SET status = 'resolved', resolved_run_id = ?
                    WHERE fingerprint = ? AND status = 'open'
                    """,
                    (run_id, fingerprint),
                )

    @staticmethod
    def _store_final_counts(
        connection: sqlcipher.Connection,
        *,
        run_id: str,
        inputs: Mapping[EntityKind, SyncEntityCounts],
        tallies: Mapping[str, _ChangeTally],
    ) -> None:
        for entity_kind in sorted(inputs):
            count = inputs[entity_kind]
            tally = tallies[entity_kind]
            if tally.inserted + tally.updated + tally.unchanged != count.unique_count:
                raise ReconciliationError(
                    "Published changes do not reconcile to normalized source records."
                )
            connection.execute(
                """
                INSERT INTO sync_run_counts (
                    run_id, entity_kind, reported_count, fetched_count,
                    unique_count, inserted_count, updated_count,
                    unchanged_count, missing_count, page_count, reconciled
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
                ON CONFLICT (run_id, entity_kind) DO UPDATE SET
                    reported_count = excluded.reported_count,
                    fetched_count = excluded.fetched_count,
                    unique_count = excluded.unique_count,
                    inserted_count = excluded.inserted_count,
                    updated_count = excluded.updated_count,
                    unchanged_count = excluded.unchanged_count,
                    missing_count = excluded.missing_count,
                    page_count = excluded.page_count,
                    reconciled = 1
                """,
                (
                    run_id,
                    entity_kind,
                    count.reported_count,
                    count.fetched_count,
                    count.unique_count,
                    tally.inserted,
                    tally.updated,
                    tally.unchanged,
                    tally.missing,
                    count.page_count,
                ),
            )

    def _status_for_run(
        self,
        connection: sqlcipher.Connection,
        run_id: str,
    ) -> SyncRunStatus:
        row = connection.execute(
            """
            SELECT run_id, kind, status, range_start, range_end, snapshot_at,
                   started_at, heartbeat_at, finished_at, failure_code,
                   retry_of_run_id
            FROM sync_runs
            WHERE run_id = ?
            """,
            (run_id,),
        ).fetchone()
        if row is None:
            raise RepositoryError("The sync run does not exist.")
        count_rows = connection.execute(
            """
            SELECT entity_kind, reported_count, fetched_count, unique_count,
                   inserted_count, updated_count, unchanged_count,
                   missing_count, page_count, reconciled
            FROM sync_run_counts
            WHERE run_id = ?
            ORDER BY entity_kind
            """,
            (run_id,),
        ).fetchall()
        counts = tuple(
            SyncEntityCounts(
                entity_kind=cast(EntityKind, count_row["entity_kind"]),
                reported_count=count_row["reported_count"],
                fetched_count=count_row["fetched_count"],
                unique_count=count_row["unique_count"],
                inserted_count=count_row["inserted_count"],
                updated_count=count_row["updated_count"],
                unchanged_count=count_row["unchanged_count"],
                missing_count=count_row["missing_count"],
                page_count=count_row["page_count"],
                reconciled=bool(count_row["reconciled"]),
            )
            for count_row in count_rows
        )
        return SyncRunStatus(
            run_id=row["run_id"],
            kind=cast(RunKind, row["kind"]),
            status=cast(RunState, row["status"]),
            range_start=date.fromisoformat(row["range_start"]),
            range_end=date.fromisoformat(row["range_end"]),
            snapshot_at=_parse_datetime(row["snapshot_at"]),
            started_at=_parse_datetime(row["started_at"]),
            heartbeat_at=_parse_datetime(row["heartbeat_at"]),
            finished_at=(
                _parse_datetime(row["finished_at"]) if row["finished_at"] is not None else None
            ),
            failure_code=row["failure_code"],
            retry_of_run_id=row["retry_of_run_id"],
            counts=counts,
        )
