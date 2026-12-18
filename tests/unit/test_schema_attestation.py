from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime

import pytest
from sqlcipher3 import dbapi2 as sqlcipher  # type: ignore[import-untyped]

from monarch_lens.storage.errors import MigrationError
from monarch_lens.storage.migrations import MIGRATIONS, apply_migrations
from monarch_lens.storage.schema_attestation import attest_schema

_ATTESTATION_ERROR = "The encrypted database schema could not be verified safely."


@pytest.fixture
def encrypted_schema() -> Iterator[sqlcipher.Connection]:
    connection = sqlcipher.connect(":memory:", isolation_level=None)
    synthetic_key = bytes(reversed(range(32)))
    connection.execute(f"""PRAGMA key = "x'{synthetic_key.hex()}'" """)
    connection.execute("PRAGMA cipher_memory_security = ON")
    connection.execute("PRAGMA foreign_keys = ON")
    apply_migrations(
        connection,
        app_version="synthetic-test",
        applied_at=datetime(2000, 1, 1, tzinfo=UTC),
    )
    try:
        yield connection
    finally:
        connection.close()


def _assert_rejected(connection: sqlcipher.Connection) -> None:
    with pytest.raises(MigrationError, match=f"^{_ATTESTATION_ERROR}$"):
        attest_schema(connection)


def test_current_immutable_schema_passes(
    encrypted_schema: sqlcipher.Connection,
) -> None:
    attest_schema(encrypted_schema)


def test_version_two_database_migrates_holdings_schema_without_losing_sync_counts() -> None:
    connection = sqlcipher.connect(":memory:", isolation_level=None)
    synthetic_key = b"\x59" * 32
    connection.execute(f"""PRAGMA key = "x'{synthetic_key.hex()}'" """)
    connection.execute("PRAGMA cipher_memory_security = ON")
    connection.execute("PRAGMA foreign_keys = ON")
    applied_at = "2026-07-26T12:00:00Z"
    try:
        for migration in MIGRATIONS[:2]:
            connection.execute("BEGIN EXCLUSIVE")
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
                    applied_at,
                    "synthetic-v2",
                ),
            )
            connection.execute(f"PRAGMA user_version = {migration.version}")
            connection.execute("COMMIT")

        connection.execute(
            """
            INSERT INTO sync_runs (
                run_id, kind, status, range_start, range_end, snapshot_at,
                started_at, heartbeat_at, finished_at, retry_of_run_id,
                schema_version, failure_code
            ) VALUES (
                'synthetic-v2-run', 'full', 'succeeded',
                '2026-07-01', '2026-07-26', ?, ?, ?, ?, NULL, 2, NULL
            )
            """,
            (applied_at, applied_at, applied_at, applied_at),
        )
        connection.execute(
            """
            INSERT INTO sync_run_counts (
                run_id, entity_kind, reported_count, fetched_count,
                unique_count, inserted_count, page_count, reconciled
            ) VALUES ('synthetic-v2-run', 'transaction', 3, 3, 3, 3, 1, 1)
            """
        )

        apply_migrations(
            connection,
            app_version="synthetic-v3",
            applied_at=datetime(2026, 7, 29, tzinfo=UTC),
        )

        assert connection.execute("PRAGMA user_version").fetchone()[0] == 4
        assert tuple(
            connection.execute(
                """
                    SELECT entity_kind, reported_count, unique_count, reconciled
                    FROM sync_run_counts
                    WHERE run_id = 'synthetic-v2-run'
                    """
            ).fetchone()
        ) == ("transaction", 3, 3, 1)
        assert (
            connection.execute(
                "SELECT count(*) FROM sqlite_schema WHERE type = 'table' AND name = 'holdings'"
            ).fetchone()[0]
            == 1
        )
        assert (
            connection.execute(
                """
                SELECT count(*) FROM sqlite_schema
                WHERE type = 'table' AND name = 'category_write_authorizations'
                """
            ).fetchone()[0]
            == 1
        )
        attest_schema(connection)
    finally:
        connection.close()


def test_dropped_index_is_rejected(
    encrypted_schema: sqlcipher.Connection,
) -> None:
    encrypted_schema.execute("DROP INDEX transactions_date_idx")

    _assert_rejected(encrypted_schema)


def test_altered_index_is_rejected(
    encrypted_schema: sqlcipher.Connection,
) -> None:
    encrypted_schema.execute("DROP INDEX transactions_date_idx")
    encrypted_schema.execute("CREATE INDEX transactions_date_idx ON transactions (amount)")

    _assert_rejected(encrypted_schema)


@pytest.mark.parametrize(
    "extra_schema_sql",
    (
        "CREATE TABLE synthetic_extra_table (value TEXT)",
        "CREATE INDEX synthetic_extra_index ON transactions (amount)",
        "CREATE VIEW synthetic_extra_view AS SELECT transaction_id FROM transactions",
        """
        CREATE TRIGGER synthetic_extra_trigger
        AFTER INSERT ON transactions
        BEGIN
            SELECT 1;
        END
        """,
    ),
)
def test_extra_persistent_schema_object_is_rejected(
    encrypted_schema: sqlcipher.Connection,
    extra_schema_sql: str,
) -> None:
    encrypted_schema.execute(extra_schema_sql)

    _assert_rejected(encrypted_schema)


def test_added_table_column_is_rejected(
    encrypted_schema: sqlcipher.Connection,
) -> None:
    encrypted_schema.execute("ALTER TABLE accounts ADD COLUMN synthetic_extra TEXT")

    _assert_rejected(encrypted_schema)


def test_rebuilt_table_with_altered_constraint_is_rejected(
    encrypted_schema: sqlcipher.Connection,
) -> None:
    row = encrypted_schema.execute(
        "SELECT sql FROM sqlite_schema WHERE type = 'table' AND name = 'tags'"
    ).fetchone()
    assert row is not None
    assert isinstance(row[0], str)
    replacement_sql = (
        row[0]
        .replace(
            "CREATE TABLE tags",
            "CREATE TABLE tags_rebuilt",
            1,
        )
        .replace(
            "length(tag_id) BETWEEN 1 AND 512",
            "length(tag_id) BETWEEN 1 AND 513",
            1,
        )
    )
    assert replacement_sql != row[0]

    encrypted_schema.execute("PRAGMA foreign_keys = OFF")
    encrypted_schema.execute(replacement_sql)
    encrypted_schema.execute("DROP TABLE tags")
    encrypted_schema.execute("ALTER TABLE tags_rebuilt RENAME TO tags")

    _assert_rejected(encrypted_schema)


def test_schema_four_checksum_matches_pre_rebrand_ledger(
    encrypted_schema: sqlcipher.Connection,
) -> None:
    digest = bytes.fromhex("6d7b04585f2a6c5e54fd0372ce12b738f40155d3885b62babc4fca1d4e8a64a5")
    assert MIGRATIONS[3].version == 4
    assert MIGRATIONS[3].checksum == digest
    row = encrypted_schema.execute(
        "SELECT migration_sha256 FROM schema_migrations WHERE version = 4"
    ).fetchone()
    assert row[0] == digest
    apply_migrations(encrypted_schema, app_version="0.3.0")
    attest_schema(encrypted_schema)
