"""Immutable SQLCipher schema migrations."""

from __future__ import annotations

import hashlib
import hmac
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol

from money_agent.storage.errors import MigrationError


class _Connection(Protocol):
    def execute(
        self,
        sql: str,
        parameters: tuple[object, ...] = (),
    ) -> _Cursor:
        """Execute one SQL statement."""


class _Cursor(Protocol):
    def fetchone(self) -> tuple[object, ...] | None:
        """Return one row."""

    def fetchall(self) -> list[tuple[object, ...]]:
        """Return all rows."""


@dataclass(frozen=True, slots=True)
class Migration:
    """One immutable, transaction-safe schema migration."""

    version: int
    name: str
    statements: tuple[str, ...]

    @property
    def checksum(self) -> bytes:
        payload = (
            f"{self.version}\n{self.name}\n" + "\n-- statement --\n".join(self.statements)
        ).encode()
        return hashlib.sha256(payload).digest()


_BOOLEAN_CHECK = "CHECK ({column} IN (0, 1))"
_NONNEGATIVE_COUNTS = (
    "CHECK (fetched_count >= 0)",
    "CHECK (unique_count >= 0)",
    "CHECK (inserted_count >= 0)",
    "CHECK (updated_count >= 0)",
    "CHECK (unchanged_count >= 0)",
    "CHECK (missing_count >= 0)",
    "CHECK (page_count >= 0)",
    "CHECK (reported_count IS NULL OR reported_count >= 0)",
)

MIGRATIONS: tuple[Migration, ...] = (
    Migration(
        version=1,
        name="phase_2_encrypted_sync",
        statements=(
            """
            CREATE TABLE schema_migrations (
                version INTEGER PRIMARY KEY CHECK (version > 0),
                name TEXT NOT NULL UNIQUE,
                migration_sha256 BLOB NOT NULL CHECK (length(migration_sha256) = 32),
                applied_at TEXT NOT NULL,
                app_version TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE sync_runs (
                run_id TEXT PRIMARY KEY,
                kind TEXT NOT NULL CHECK (kind IN ('full', 'incremental', 'backfill')),
                status TEXT NOT NULL
                    CHECK (status IN (
                        'fetching', 'validating', 'committing',
                        'succeeded', 'failed', 'abandoned'
                    )),
                range_start TEXT NOT NULL,
                range_end TEXT NOT NULL,
                snapshot_at TEXT NOT NULL,
                started_at TEXT NOT NULL,
                heartbeat_at TEXT NOT NULL,
                finished_at TEXT,
                retry_of_run_id TEXT REFERENCES sync_runs(run_id),
                schema_version INTEGER NOT NULL CHECK (schema_version > 0),
                failure_code TEXT,
                CHECK (range_start <= range_end),
                CHECK (
                    (status IN ('succeeded', 'failed', 'abandoned') AND finished_at IS NOT NULL)
                    OR
                    (status IN ('fetching', 'validating', 'committing') AND finished_at IS NULL)
                ),
                CHECK (
                    (status IN ('failed', 'abandoned') AND failure_code IS NOT NULL)
                    OR
                    (status NOT IN ('failed', 'abandoned') AND failure_code IS NULL)
                )
            )
            """,
            """
            CREATE UNIQUE INDEX sync_runs_one_active
            ON sync_runs ((1))
            WHERE status IN ('fetching', 'validating', 'committing')
            """,
            """
            CREATE INDEX sync_runs_started_at_idx
            ON sync_runs (started_at DESC)
            """,
            f"""
            CREATE TABLE sync_run_counts (
                run_id TEXT NOT NULL REFERENCES sync_runs(run_id) ON DELETE CASCADE,
                entity_kind TEXT NOT NULL
                    CHECK (entity_kind IN (
                        'account', 'balance_snapshot', 'category_group',
                        'category', 'tag', 'transaction'
                    )),
                reported_count INTEGER,
                fetched_count INTEGER NOT NULL DEFAULT 0,
                unique_count INTEGER NOT NULL DEFAULT 0,
                inserted_count INTEGER NOT NULL DEFAULT 0,
                updated_count INTEGER NOT NULL DEFAULT 0,
                unchanged_count INTEGER NOT NULL DEFAULT 0,
                missing_count INTEGER NOT NULL DEFAULT 0,
                page_count INTEGER NOT NULL DEFAULT 0,
                reconciled INTEGER NOT NULL DEFAULT 0
                    {_BOOLEAN_CHECK.format(column="reconciled")},
                PRIMARY KEY (run_id, entity_kind),
                {", ".join(_NONNEGATIVE_COUNTS)}
            )
            """,
            """
            CREATE TABLE source_records (
                source_record_id INTEGER PRIMARY KEY,
                entity_kind TEXT NOT NULL
                    CHECK (entity_kind IN (
                        'account', 'balance_snapshot', 'category_group',
                        'category', 'tag', 'transaction'
                    )),
                source_id TEXT NOT NULL CHECK (length(source_id) BETWEEN 1 AND 512),
                source_hash BLOB NOT NULL CHECK (length(source_hash) = 32),
                source_updated_at TEXT,
                first_seen_run_id TEXT NOT NULL REFERENCES sync_runs(run_id),
                last_seen_run_id TEXT NOT NULL REFERENCES sync_runs(run_id),
                UNIQUE (entity_kind, source_id, first_seen_run_id)
            )
            """,
            """
            CREATE INDEX source_records_current_lookup_idx
            ON source_records (entity_kind, source_id, last_seen_run_id)
            """,
            f"""
            CREATE TABLE accounts (
                account_id TEXT PRIMARY KEY CHECK (length(account_id) BETWEEN 1 AND 512),
                current_source_record_id INTEGER NOT NULL UNIQUE
                    REFERENCES source_records(source_record_id),
                display_name TEXT,
                type_name TEXT,
                type_display TEXT,
                subtype_name TEXT,
                subtype_display TEXT,
                institution_name TEXT,
                is_asset INTEGER NOT NULL CHECK (is_asset IN (0, 1)),
                is_active INTEGER NOT NULL {_BOOLEAN_CHECK.format(column="is_active")},
                is_hidden INTEGER NOT NULL {_BOOLEAN_CHECK.format(column="is_hidden")},
                hide_from_list INTEGER NOT NULL CHECK (hide_from_list IN (0, 1)),
                hide_transactions_from_reports INTEGER NOT NULL
                    CHECK (hide_transactions_from_reports IN (0, 1)),
                include_in_net_worth INTEGER NOT NULL
                    {_BOOLEAN_CHECK.format(column="include_in_net_worth")},
                include_balance_in_net_worth INTEGER NOT NULL
                    CHECK (include_balance_in_net_worth IN (0, 1)),
                is_manual INTEGER NOT NULL CHECK (is_manual IN (0, 1)),
                deactivated_at TEXT,
                created_at TEXT,
                updated_at TEXT,
                display_last_updated_at TEXT,
                first_seen_run_id TEXT NOT NULL REFERENCES sync_runs(run_id),
                last_seen_run_id TEXT NOT NULL REFERENCES sync_runs(run_id),
                missing_since_run_id TEXT REFERENCES sync_runs(run_id)
            )
            """,
            """
            CREATE INDEX accounts_last_seen_idx ON accounts (last_seen_run_id)
            """,
            """
            CREATE INDEX accounts_missing_idx
            ON accounts (missing_since_run_id)
            WHERE missing_since_run_id IS NOT NULL
            """,
            """
            CREATE TABLE category_groups (
                category_group_id TEXT PRIMARY KEY
                    CHECK (length(category_group_id) BETWEEN 1 AND 512),
                current_source_record_id INTEGER NOT NULL UNIQUE
                    REFERENCES source_records(source_record_id),
                name TEXT,
                group_type TEXT,
                first_seen_run_id TEXT NOT NULL REFERENCES sync_runs(run_id),
                last_seen_run_id TEXT NOT NULL REFERENCES sync_runs(run_id),
                missing_since_run_id TEXT REFERENCES sync_runs(run_id)
            )
            """,
            """
            CREATE TABLE categories (
                category_id TEXT PRIMARY KEY CHECK (length(category_id) BETWEEN 1 AND 512),
                current_source_record_id INTEGER NOT NULL UNIQUE
                    REFERENCES source_records(source_record_id),
                category_group_id TEXT REFERENCES category_groups(category_group_id),
                name TEXT NOT NULL,
                sort_order INTEGER,
                system_category TEXT,
                is_system_category INTEGER NOT NULL
                    CHECK (is_system_category IN (0, 1)),
                is_disabled INTEGER NOT NULL CHECK (is_disabled IN (0, 1)),
                created_at TEXT,
                updated_at TEXT,
                first_seen_run_id TEXT NOT NULL REFERENCES sync_runs(run_id),
                last_seen_run_id TEXT NOT NULL REFERENCES sync_runs(run_id),
                missing_since_run_id TEXT REFERENCES sync_runs(run_id)
            )
            """,
            """
            CREATE INDEX categories_group_idx ON categories (category_group_id)
            """,
            """
            CREATE TABLE tags (
                tag_id TEXT PRIMARY KEY CHECK (length(tag_id) BETWEEN 1 AND 512),
                current_source_record_id INTEGER NOT NULL UNIQUE
                    REFERENCES source_records(source_record_id),
                name TEXT,
                first_seen_run_id TEXT NOT NULL REFERENCES sync_runs(run_id),
                last_seen_run_id TEXT NOT NULL REFERENCES sync_runs(run_id),
                missing_since_run_id TEXT REFERENCES sync_runs(run_id)
            )
            """,
            """
            CREATE TABLE account_balance_snapshots (
                snapshot_id INTEGER PRIMARY KEY,
                account_id TEXT NOT NULL REFERENCES accounts(account_id),
                sync_run_id TEXT NOT NULL REFERENCES sync_runs(run_id),
                source_record_id INTEGER NOT NULL REFERENCES source_records(source_record_id),
                snapshot_at TEXT NOT NULL,
                source_balance_at TEXT,
                current_balance TEXT,
                display_balance TEXT,
                currency_code TEXT,
                UNIQUE (account_id, sync_run_id),
                CHECK (current_balance IS NOT NULL OR display_balance IS NOT NULL)
            )
            """,
            """
            CREATE INDEX account_balance_snapshots_time_idx
            ON account_balance_snapshots (snapshot_at, account_id)
            """,
            f"""
            CREATE TABLE transactions (
                transaction_id TEXT PRIMARY KEY
                    CHECK (length(transaction_id) BETWEEN 1 AND 512),
                current_source_record_id INTEGER NOT NULL UNIQUE
                    REFERENCES source_records(source_record_id),
                source_account_id TEXT,
                transaction_date TEXT NOT NULL,
                amount TEXT NOT NULL,
                account_name TEXT,
                merchant_id TEXT,
                merchant_name TEXT,
                statement_name TEXT,
                category_id TEXT,
                category_name TEXT,
                is_pending INTEGER NOT NULL {_BOOLEAN_CHECK.format(column="is_pending")},
                is_recurring INTEGER NOT NULL {_BOOLEAN_CHECK.format(column="is_recurring")},
                is_split INTEGER NOT NULL {_BOOLEAN_CHECK.format(column="is_split")},
                hide_from_reports INTEGER NOT NULL
                    {_BOOLEAN_CHECK.format(column="hide_from_reports")},
                needs_review INTEGER NOT NULL {_BOOLEAN_CHECK.format(column="needs_review")},
                review_status TEXT,
                created_at TEXT,
                updated_at TEXT,
                first_seen_run_id TEXT NOT NULL REFERENCES sync_runs(run_id),
                last_seen_run_id TEXT NOT NULL REFERENCES sync_runs(run_id),
                missing_since_run_id TEXT REFERENCES sync_runs(run_id)
            )
            """,
            """
            CREATE INDEX transactions_date_idx ON transactions (transaction_date)
            """,
            """
            CREATE INDEX transactions_account_date_idx
            ON transactions (source_account_id, transaction_date)
            """,
            """
            CREATE INDEX transactions_category_date_idx
            ON transactions (category_id, transaction_date)
            """,
            """
            CREATE INDEX transactions_last_seen_idx ON transactions (last_seen_run_id)
            """,
            """
            CREATE INDEX transactions_pending_idx
            ON transactions (is_pending)
            WHERE is_pending = 1
            """,
            """
            CREATE TABLE transaction_tags (
                transaction_id TEXT NOT NULL
                    REFERENCES transactions(transaction_id) ON DELETE CASCADE,
                tag_id TEXT NOT NULL REFERENCES tags(tag_id),
                PRIMARY KEY (transaction_id, tag_id)
            )
            """,
            """
            CREATE INDEX transaction_tags_tag_idx ON transaction_tags (tag_id)
            """,
            """
            CREATE TABLE data_quality_issues (
                issue_id INTEGER PRIMARY KEY,
                fingerprint BLOB NOT NULL UNIQUE CHECK (length(fingerprint) = 32),
                issue_code TEXT NOT NULL,
                severity TEXT NOT NULL CHECK (severity IN ('info', 'warning', 'error')),
                entity_kind TEXT,
                source_id TEXT,
                scope_start TEXT,
                scope_end TEXT,
                safe_details_json TEXT NOT NULL DEFAULT '{}'
                    CHECK (json_valid(safe_details_json)),
                status TEXT NOT NULL CHECK (status IN ('open', 'resolved')),
                first_detected_run_id TEXT NOT NULL REFERENCES sync_runs(run_id),
                last_detected_run_id TEXT NOT NULL REFERENCES sync_runs(run_id),
                resolved_run_id TEXT REFERENCES sync_runs(run_id),
                detected_count INTEGER NOT NULL DEFAULT 1 CHECK (detected_count > 0)
            )
            """,
            """
            CREATE INDEX data_quality_issues_open_idx
            ON data_quality_issues (severity, issue_code)
            WHERE status = 'open'
            """,
        ),
    ),
    Migration(
        version=2,
        name="phase_4_local_proposals",
        statements=(
            """
            CREATE TABLE proposals (
                proposal_id TEXT PRIMARY KEY CHECK (length(proposal_id) BETWEEN 1 AND 128),
                proposal_kind TEXT NOT NULL
                    CHECK (proposal_kind IN ('budget', 'category', 'tag', 'rule')),
                state TEXT NOT NULL
                    CHECK (state IN (
                        'draft', 'presented', 'approved', 'applying',
                        'verified', 'failed', 'expired'
                    )),
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                evidence_range_start TEXT NOT NULL,
                evidence_range_end TEXT NOT NULL,
                method_version TEXT NOT NULL CHECK (length(method_version) BETWEEN 1 AND 128),
                proposal_hash BLOB NOT NULL CHECK (length(proposal_hash) = 32),
                payload_json TEXT NOT NULL CHECK (json_valid(payload_json)),
                CHECK (evidence_range_start <= evidence_range_end),
                CHECK (created_at <= expires_at)
            )
            """,
            """
            CREATE INDEX proposals_state_created_idx
            ON proposals (state, created_at DESC)
            """,
            """
            CREATE TABLE proposal_events (
                event_id INTEGER PRIMARY KEY,
                proposal_id TEXT NOT NULL REFERENCES proposals(proposal_id) ON DELETE CASCADE,
                from_state TEXT
                    CHECK (from_state IS NULL OR from_state IN (
                        'draft', 'presented', 'approved', 'applying',
                        'verified', 'failed', 'expired'
                    )),
                to_state TEXT NOT NULL
                    CHECK (to_state IN (
                        'draft', 'presented', 'approved', 'applying',
                        'verified', 'failed', 'expired'
                    )),
                occurred_at TEXT NOT NULL,
                actor TEXT NOT NULL CHECK (length(actor) BETWEEN 1 AND 64),
                details_json TEXT NOT NULL CHECK (json_valid(details_json))
            )
            """,
            """
            CREATE INDEX proposal_events_proposal_time_idx
            ON proposal_events (proposal_id, occurred_at, event_id)
            """,
        ),
    ),
)

LATEST_SCHEMA_VERSION = MIGRATIONS[-1].version
REQUIRED_TABLES = frozenset(
    {
        "account_balance_snapshots",
        "accounts",
        "categories",
        "category_groups",
        "data_quality_issues",
        "proposal_events",
        "proposals",
        "schema_migrations",
        "source_records",
        "sync_run_counts",
        "sync_runs",
        "tags",
        "transaction_tags",
        "transactions",
    }
)


def _applied_migrations(connection: _Connection) -> dict[int, tuple[str, bytes]]:
    exists_cursor = connection.execute(
        """
        SELECT 1
        FROM sqlite_master
        WHERE type = 'table' AND name = 'schema_migrations'
        """
    )
    if exists_cursor.fetchone() is None:
        return {}

    rows_cursor = connection.execute(
        "SELECT version, name, migration_sha256 FROM schema_migrations ORDER BY version"
    )
    result: dict[int, tuple[str, bytes]] = {}
    for version, name, checksum in rows_cursor.fetchall():
        if not isinstance(version, int) or not isinstance(name, str):
            raise MigrationError("The migration ledger is malformed.")
        if not isinstance(checksum, bytes):
            raise MigrationError("The migration ledger is malformed.")
        result[version] = (name, checksum)
    return result


def apply_migrations(
    connection: _Connection,
    *,
    app_version: str,
    applied_at: datetime | None = None,
) -> None:
    """Verify applied migration hashes and advance atomically to schema head."""

    try:
        _apply_migrations(
            connection,
            app_version=app_version,
            applied_at=applied_at,
        )
    except MigrationError:
        raise
    except Exception:
        raise MigrationError(
            "The encrypted database schema could not be migrated safely."
        ) from None


def _apply_migrations(
    connection: _Connection,
    *,
    app_version: str,
    applied_at: datetime | None,
) -> None:
    expected = {migration.version: migration for migration in MIGRATIONS}
    applied = _applied_migrations(connection)
    if applied and max(applied) > LATEST_SCHEMA_VERSION:
        raise MigrationError("The encrypted database schema is newer than this application.")
    if set(applied) - set(expected):
        raise MigrationError("The migration ledger contains an unknown schema version.")
    if applied and set(applied) != set(range(1, max(applied) + 1)):
        raise MigrationError("The migration ledger is not contiguous.")

    for version, (name, checksum) in applied.items():
        migration = expected[version]
        if name != migration.name or not hmac.compare_digest(checksum, migration.checksum):
            raise MigrationError("An applied database migration does not match this build.")

    version_row = connection.execute("PRAGMA user_version").fetchone()
    if (
        version_row is None
        or not isinstance(version_row[0], int)
        or version_row[0] != (max(applied) if applied else 0)
    ):
        raise MigrationError("The database schema version does not match its migration ledger.")

    now = (applied_at or datetime.now(UTC)).isoformat().replace("+00:00", "Z")
    for migration in MIGRATIONS:
        if migration.version in applied:
            continue
        connection.execute("BEGIN EXCLUSIVE")
        try:
            for statement in migration.statements:
                connection.execute(statement)
            connection.execute(
                """
                INSERT INTO schema_migrations (
                    version, name, migration_sha256, applied_at, app_version
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (
                    migration.version,
                    migration.name,
                    migration.checksum,
                    now,
                    app_version,
                ),
            )
            connection.execute(f"PRAGMA user_version = {migration.version}")
            connection.execute("COMMIT")
        except Exception:
            connection.execute("ROLLBACK")
            raise
