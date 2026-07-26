"""Encrypted-storage errors with deliberately non-sensitive messages."""

from __future__ import annotations


class StorageError(RuntimeError):
    """A local encrypted-storage operation failed safely."""


class DatabaseUnavailableError(StorageError):
    """The SQLCipher database cannot be opened or used safely."""


class MigrationError(StorageError):
    """An encrypted-database migration failed closed."""


class DatabaseKeyError(StorageError):
    """A database encryption key operation failed safely."""


class DatabaseKeychainUnavailableError(DatabaseKeyError):
    """The database key cannot use the native macOS Keychain."""


class DatabaseKeyStorageError(DatabaseKeyError):
    """A database key Keychain operation failed closed."""
