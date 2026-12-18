"""Fail-closed SQLCipher database connection management."""

from __future__ import annotations

import fcntl
import os
import stat
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Protocol

from sqlcipher3 import dbapi2 as sqlcipher  # type: ignore[import-untyped]

from monarch_lens import __version__
from monarch_lens.storage.errors import (
    DatabaseKeyError,
    DatabaseUnavailableError,
    MigrationError,
)
from monarch_lens.storage.migrations import (
    LATEST_SCHEMA_VERSION,
    REQUIRED_TABLES,
    apply_migrations,
)
from monarch_lens.storage.schema_attestation import attest_schema

DATABASE_KEY_BYTES = 32


class DatabaseKeyProvider(Protocol):
    """Structural boundary for the Keychain-backed database key."""

    def load_existing_key(self) -> bytes | None:
        """Return an existing 256-bit key without creating one."""

    def get_or_create_key(self) -> bytes:
        """Return exactly 256 bits of raw key material."""


def _default_key_store(database_path: Path) -> DatabaseKeyProvider:
    from monarch_lens.storage.keychain import DatabaseKeyStore

    return DatabaseKeyStore(database_path)


class EncryptedDatabase:
    """Open an encrypted local database without any plaintext fallback."""

    def __init__(
        self,
        path: Path,
        *,
        key_store: DatabaseKeyProvider | None = None,
    ) -> None:
        self.path = path.absolute()
        self._init_lock_path = self.path.with_suffix(f"{self.path.suffix}.init.lock")
        self._key_store = key_store
        self._migration_lock = threading.RLock()
        self._attested: tuple[object, ...] | None = None

    def _prepare_path(self) -> None:
        parent = self.path.parent
        protected_parents = {Path(self.path.anchor), Path.home().absolute()}
        if parent in protected_parents:
            raise DatabaseUnavailableError(
                "The encrypted database requires a dedicated private directory."
            )
        if any(candidate.is_symlink() for candidate in (self.path, *self.path.parents)):
            raise DatabaseUnavailableError("Refusing to use a symlinked database path.")
        try:
            parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            if any(candidate.is_symlink() for candidate in (self.path, *self.path.parents)):
                raise DatabaseUnavailableError("Refusing to use a symlinked database path.")
            os.chmod(parent, 0o700)
        except DatabaseUnavailableError:
            raise
        except OSError:
            raise DatabaseUnavailableError(
                "The encrypted database directory is unavailable."
            ) from None

    def _key(self, *, existing_database: bool) -> bytes:
        with self._migration_lock:
            if self._key_store is None:
                self._key_store = _default_key_store(self.path)
            key_store = self._key_store
        try:
            if existing_database:
                key = key_store.load_existing_key()
                if key is None:
                    raise DatabaseKeyError("The existing encrypted database key is unavailable.")
            else:
                key = key_store.get_or_create_key()
        except (DatabaseKeyError, DatabaseUnavailableError):
            raise
        except Exception:
            raise DatabaseKeyError("The encrypted database key is unavailable.") from None
        if not isinstance(key, bytes) or len(key) != DATABASE_KEY_BYTES:
            raise DatabaseKeyError("The encrypted database key is invalid.")
        return key

    def _validate_sidecars(self, *, existing_database: bool) -> None:
        for sidecar_path in (Path(f"{self.path}-wal"), Path(f"{self.path}-shm")):
            try:
                os.lstat(sidecar_path)
            except FileNotFoundError:
                continue
            except OSError:
                raise DatabaseUnavailableError(
                    "An encrypted database sidecar could not be validated."
                ) from None
            raise DatabaseUnavailableError("An unexpected encrypted database sidecar is present.")

        journal_path = Path(f"{self.path}-journal")
        try:
            journal_metadata = os.lstat(journal_path)
        except FileNotFoundError:
            return
        except OSError:
            raise DatabaseUnavailableError(
                "The encrypted database journal could not be validated."
            ) from None
        if (
            not existing_database
            or not stat.S_ISREG(journal_metadata.st_mode)
            or journal_metadata.st_nlink != 1
        ):
            raise DatabaseUnavailableError("The encrypted database journal is unsafe.")
        try:
            os.chmod(journal_path, 0o600, follow_symlinks=False)
        except OSError:
            raise DatabaseUnavailableError(
                "The encrypted database journal permissions are unsafe."
            ) from None

    @contextmanager
    def _initialization_lock(self) -> Iterator[None]:
        flags = os.O_CREAT | os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW
        try:
            file_descriptor = os.open(self._init_lock_path, flags, 0o600)
        except OSError:
            raise DatabaseUnavailableError(
                "The encrypted database initialization lock is unavailable."
            ) from None
        try:
            metadata = os.fstat(file_descriptor)
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
                raise DatabaseUnavailableError(
                    "The encrypted database initialization lock is unsafe."
                )
            os.fchmod(file_descriptor, 0o600)
            fcntl.flock(file_descriptor, fcntl.LOCK_EX)
            yield
        except DatabaseUnavailableError:
            raise
        except OSError:
            raise DatabaseUnavailableError(
                "The encrypted database initialization lock failed."
            ) from None
        finally:
            try:
                fcntl.flock(file_descriptor, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(file_descriptor)
            except OSError:
                pass

    def _open_connection_locked(self) -> sqlcipher.Connection:
        if self.path.is_symlink():
            raise DatabaseUnavailableError("Refusing to use a symlinked database path.")
        existing_database = self.path.exists()
        if existing_database:
            try:
                database_metadata = os.lstat(self.path)
            except OSError:
                raise DatabaseUnavailableError(
                    "The encrypted database file could not be validated."
                ) from None
            if not stat.S_ISREG(database_metadata.st_mode) or database_metadata.st_nlink != 1:
                raise DatabaseUnavailableError("The encrypted database file is unsafe.")
        self._validate_sidecars(existing_database=existing_database)
        key = self._key(existing_database=existing_database)
        connection: sqlcipher.Connection | None = None
        try:
            connection = sqlcipher.connect(
                str(self.path),
                isolation_level=None,
                timeout=5.0,
            )
            connection.row_factory = sqlcipher.Row
            # The value interpolated here is always exactly 64 locally generated hex
            # characters. Parameter binding is not supported by PRAGMA key.
            connection.execute(f"""PRAGMA key = "x'{key.hex()}'" """)
            connection.execute("PRAGMA cipher_memory_security = ON")
            connection.execute("PRAGMA cipher_plaintext_header_size = 0")
            connection.execute("PRAGMA temp_store = MEMORY")
            connection.execute("PRAGMA secure_delete = ON")
            connection.execute("PRAGMA foreign_keys = ON")

            cipher_row = connection.execute("PRAGMA cipher_version").fetchone()
            if cipher_row is None or not isinstance(cipher_row[0], str) or not cipher_row[0]:
                raise DatabaseUnavailableError("SQLCipher is unavailable.")

            # This is the first schema read and therefore validates both existing
            # ciphertext and the supplied raw key.
            connection.execute("SELECT count(*) FROM sqlite_master").fetchone()
            connection.execute("PRAGMA journal_mode = DELETE")
            connection.execute("PRAGMA synchronous = FULL")
            connection.execute("PRAGMA busy_timeout = 5000")
            expected_pragmas = {
                "busy_timeout": "5000",
                "cipher_memory_security": "1",
                "cipher_plaintext_header_size": "0",
                "foreign_keys": "1",
                "journal_mode": "delete",
                "secure_delete": "1",
                "synchronous": "2",
                "temp_store": "2",
            }
            for pragma, expected_value in expected_pragmas.items():
                row = connection.execute(f"PRAGMA {pragma}").fetchone()
                if (
                    row is None
                    or not isinstance(row[0], (int, str))
                    or str(row[0]).lower() != expected_value
                ):
                    raise DatabaseUnavailableError(
                        "A required encrypted-database safety setting is unavailable."
                    )
        except DatabaseUnavailableError:
            if connection is not None:
                connection.close()
            raise
        except Exception:
            if connection is not None:
                connection.close()
            raise DatabaseUnavailableError(
                "The encrypted database could not be opened safely."
            ) from None
        finally:
            del key

        try:
            database_metadata = os.lstat(self.path)
            if not stat.S_ISREG(database_metadata.st_mode) or database_metadata.st_nlink != 1:
                raise DatabaseUnavailableError("The encrypted database file is unsafe.")
            os.chmod(self.path, 0o600, follow_symlinks=False)
            self._validate_sidecars(existing_database=True)
        except DatabaseUnavailableError:
            if connection is not None:
                connection.close()
            raise
        except OSError:
            if connection is not None:
                connection.close()
            raise DatabaseUnavailableError(
                "The encrypted database permissions could not be secured."
            ) from None
        if connection is None:
            raise DatabaseUnavailableError("The encrypted database could not be opened safely.")
        return connection

    @contextmanager
    def _connection(
        self,
        *,
        verify_after_migration: bool,
    ) -> Iterator[sqlcipher.Connection]:
        """Open with mandatory pre-migration integrity verification."""

        self._prepare_path()
        with self._initialization_lock():
            connection = self._open_connection_locked()
            try:
                with self._migration_lock:
                    self._verify_integrity(connection)
                    apply_migrations(connection, app_version=__version__)
                    # Always verify ciphertext and migration hashes. Cache only the
                    # expensive reconstruction, keyed by the entire persistent DDL.
                    connection.execute("BEGIN")
                    try:
                        metadata = self.path.stat()
                        stamp = (
                            self.path,
                            metadata.st_dev,
                            metadata.st_ino,
                            connection.execute("PRAGMA schema_version").fetchone()[0],
                            tuple(
                                tuple(row)
                                for row in connection.execute(
                                    "SELECT type, name, tbl_name, rootpage, sql FROM sqlite_schema "
                                    "ORDER BY type, name"
                                )
                            ),
                        )
                        if verify_after_migration or self._attested != stamp:
                            self._verify_schema_head(connection)
                            self._attested = stamp
                    finally:
                        connection.rollback()
                    if verify_after_migration:
                        self._verify_integrity(connection)
            except Exception:
                connection.close()
                raise
        try:
            yield connection
        finally:
            connection.close()

    @contextmanager
    def connection(self) -> Iterator[sqlcipher.Connection]:
        """Open an integrity-verified, migrated SQLCipher connection."""

        with self._connection(verify_after_migration=False) as connection:
            yield connection

    @contextmanager
    def read_transaction(self) -> Iterator[sqlcipher.Connection]:
        """Pin a single database snapshot and prevent writes through this handle."""
        with self.connection() as connection:
            connection.execute("PRAGMA query_only = ON")
            connection.execute("BEGIN")
            try:
                yield connection
            finally:
                connection.rollback()

    @staticmethod
    def _verify_schema_head(connection: sqlcipher.Connection) -> None:
        try:
            version_row = connection.execute("PRAGMA user_version").fetchone()
            ledger_row = connection.execute(
                "SELECT count(*), max(version) FROM schema_migrations"
            ).fetchone()
            table_rows = connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
            tables = {row[0] for row in table_rows if isinstance(row[0], str)}
            if (
                version_row is None
                or version_row[0] != LATEST_SCHEMA_VERSION
                or ledger_row is None
                or ledger_row[0] != LATEST_SCHEMA_VERSION
                or ledger_row[1] != LATEST_SCHEMA_VERSION
                or not REQUIRED_TABLES.issubset(tables)
            ):
                raise MigrationError("The encrypted database schema is incomplete.")
            attest_schema(connection)
        except MigrationError:
            raise
        except Exception:
            raise MigrationError(
                "The encrypted database schema could not be verified safely."
            ) from None

    @staticmethod
    def _verify_integrity(connection: sqlcipher.Connection) -> None:
        cipher_problems = connection.execute("PRAGMA cipher_integrity_check").fetchall()
        quick_check = connection.execute("PRAGMA quick_check").fetchall()
        foreign_key_problems = connection.execute("PRAGMA foreign_key_check").fetchall()
        if (
            cipher_problems
            or len(quick_check) != 1
            or quick_check[0][0] != "ok"
            or foreign_key_problems
        ):
            raise DatabaseUnavailableError("The encrypted database failed its integrity check.")

    def initialize(self) -> None:
        """Create or verify the encrypted schema."""

        with self._connection(verify_after_migration=True):
            pass
