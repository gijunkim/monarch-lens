"""Deterministic attestation of the complete persistent SQLCipher schema."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache
from typing import Protocol

from sqlcipher3 import dbapi2 as sqlcipher  # type: ignore[import-untyped]

from monarch_lens.storage.errors import MigrationError
from monarch_lens.storage.migrations import apply_migrations

_ATTESTATION_ERROR = "The encrypted database schema could not be verified safely."
_SAVEPOINT = "monarch_lens_schema_attestation"


class SchemaConnection(Protocol):
    """The read-only connection surface required for schema attestation."""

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
class _SchemaObject:
    object_type: str
    name: str
    table_name: str
    sql: str | None


@dataclass(frozen=True, slots=True)
class _Column:
    object_name: str
    cid: int
    name: str
    declared_type: str
    not_null: int
    default_sql: str | None
    primary_key_position: int
    hidden: int


@dataclass(frozen=True, slots=True)
class _ForeignKey:
    table_name: str
    constraint_id: int
    sequence: int
    target_table: str
    source_column: str
    target_column: str | None
    on_update: str
    on_delete: str
    match: str


@dataclass(frozen=True, slots=True)
class _IndexMetadata:
    table_name: str
    sequence: int
    index_name: str
    unique: int
    origin: str
    partial: int


@dataclass(frozen=True, slots=True)
class _IndexColumn:
    index_name: str
    sequence: int
    cid: int
    column_name: str | None
    descending: int
    collation: str | None
    key_column: int


@dataclass(frozen=True, slots=True)
class _SchemaSnapshot:
    objects: tuple[_SchemaObject, ...]
    columns: tuple[_Column, ...]
    foreign_keys: tuple[_ForeignKey, ...]
    indexes: tuple[_IndexMetadata, ...]
    index_columns: tuple[_IndexColumn, ...]


def attest_schema(connection: SchemaConnection) -> None:
    """Fail closed unless ``main`` exactly matches the immutable migrations."""

    try:
        live_schema = _capture_consistent_snapshot(connection)
        expected_schema = _reference_schema()
    except Exception:
        raise MigrationError(_ATTESTATION_ERROR) from None
    if live_schema != expected_schema:
        raise MigrationError(_ATTESTATION_ERROR)


@lru_cache(maxsize=1)
def _reference_schema() -> _SchemaSnapshot:
    connection: sqlcipher.Connection | None = None
    try:
        connection = sqlcipher.connect(":memory:", isolation_level=None)
        reference_key = bytes(range(32))
        # PRAGMA key cannot use a bound parameter. This is fixed, synthetic,
        # process-local material used only for an ephemeral reference database.
        connection.execute(f"""PRAGMA key = "x'{reference_key.hex()}'" """)
        connection.execute("PRAGMA cipher_memory_security = ON")
        cipher_row = connection.execute("PRAGMA cipher_version").fetchone()
        if cipher_row is None or not isinstance(cipher_row[0], str) or not cipher_row[0]:
            raise RuntimeError
        apply_migrations(
            connection,
            app_version="schema-attestation-reference",
            applied_at=datetime(2000, 1, 1, tzinfo=UTC),
        )
        return _capture_consistent_snapshot(connection)
    finally:
        if connection is not None:
            connection.close()


def _capture_consistent_snapshot(connection: SchemaConnection) -> _SchemaSnapshot:
    connection.execute(f"SAVEPOINT {_SAVEPOINT}")
    try:
        snapshot = _capture_snapshot(connection)
    except Exception:
        try:
            connection.execute(f"ROLLBACK TO {_SAVEPOINT}")
        finally:
            connection.execute(f"RELEASE {_SAVEPOINT}")
        raise
    connection.execute(f"RELEASE {_SAVEPOINT}")
    return snapshot


def _capture_snapshot(connection: SchemaConnection) -> _SchemaSnapshot:
    object_rows = connection.execute(
        """
        SELECT type, name, tbl_name, sql
        FROM main.sqlite_schema
        ORDER BY type COLLATE BINARY, name COLLATE BINARY, tbl_name COLLATE BINARY
        """
    ).fetchall()
    objects = tuple(
        _SchemaObject(
            object_type=_text(row, 0),
            name=_text(row, 1),
            table_name=_text(row, 2),
            sql=_optional_text(row, 3),
        )
        for row in object_rows
    )

    table_names = tuple(item.name for item in objects if item.object_type in {"table", "view"})
    columns = tuple(
        _Column(
            object_name=object_name,
            cid=_integer(row, 0),
            name=_text(row, 1),
            declared_type=_text(row, 2),
            not_null=_integer(row, 3),
            default_sql=_optional_text(row, 4),
            primary_key_position=_integer(row, 5),
            hidden=_integer(row, 6),
        )
        for object_name in table_names
        for row in connection.execute(
            """
            SELECT cid, name, type, "notnull", dflt_value, pk, hidden
            FROM pragma_table_xinfo(?, 'main')
            ORDER BY cid
            """,
            (object_name,),
        ).fetchall()
    )

    persistent_table_names = tuple(item.name for item in objects if item.object_type == "table")
    foreign_keys = tuple(
        _ForeignKey(
            table_name=table_name,
            constraint_id=_integer(row, 0),
            sequence=_integer(row, 1),
            target_table=_text(row, 2),
            source_column=_text(row, 3),
            target_column=_optional_text(row, 4),
            on_update=_text(row, 5),
            on_delete=_text(row, 6),
            match=_text(row, 7),
        )
        for table_name in persistent_table_names
        for row in connection.execute(
            """
            SELECT id, seq, "table", "from", "to", on_update, on_delete, match
            FROM pragma_foreign_key_list(?, 'main')
            ORDER BY id, seq
            """,
            (table_name,),
        ).fetchall()
    )

    indexes = tuple(
        _IndexMetadata(
            table_name=table_name,
            sequence=_integer(row, 0),
            index_name=_text(row, 1),
            unique=_integer(row, 2),
            origin=_text(row, 3),
            partial=_integer(row, 4),
        )
        for table_name in persistent_table_names
        for row in connection.execute(
            """
            SELECT seq, name, "unique", origin, partial
            FROM pragma_index_list(?, 'main')
            ORDER BY seq, name COLLATE BINARY
            """,
            (table_name,),
        ).fetchall()
    )

    index_names = tuple(item.name for item in objects if item.object_type == "index")
    index_columns = tuple(
        _IndexColumn(
            index_name=index_name,
            sequence=_integer(row, 0),
            cid=_integer(row, 1),
            column_name=_optional_text(row, 2),
            descending=_integer(row, 3),
            collation=_optional_text(row, 4),
            key_column=_integer(row, 5),
        )
        for index_name in index_names
        for row in connection.execute(
            """
            SELECT seqno, cid, name, "desc", coll, key
            FROM pragma_index_xinfo(?, 'main')
            ORDER BY seqno
            """,
            (index_name,),
        ).fetchall()
    )
    return _SchemaSnapshot(
        objects=objects,
        columns=columns,
        foreign_keys=foreign_keys,
        indexes=indexes,
        index_columns=index_columns,
    )


def _value(row: tuple[object, ...], index: int) -> object:
    if len(row) <= index:
        raise ValueError
    return row[index]


def _text(row: tuple[object, ...], index: int) -> str:
    value = _value(row, index)
    if not isinstance(value, str):
        raise ValueError
    return value


def _optional_text(row: tuple[object, ...], index: int) -> str | None:
    value = _value(row, index)
    if value is not None and not isinstance(value, str):
        raise ValueError
    return value


def _integer(row: tuple[object, ...], index: int) -> int:
    value = _value(row, index)
    if type(value) is not int:
        raise ValueError
    return value
