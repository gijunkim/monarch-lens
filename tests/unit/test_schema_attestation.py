from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime

import pytest
from sqlcipher3 import dbapi2 as sqlcipher  # type: ignore[import-untyped]

from money_agent.storage.errors import MigrationError
from money_agent.storage.migrations import apply_migrations
from money_agent.storage.schema_attestation import attest_schema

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
