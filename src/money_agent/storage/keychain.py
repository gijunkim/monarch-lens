"""Native-macOS-Keychain-only storage for the SQLCipher database key."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import sys
from pathlib import Path
from typing import Final, Protocol, cast
from uuid import uuid4

import keyring

from money_agent.storage.errors import (
    DatabaseKeychainUnavailableError,
    DatabaseKeyStorageError,
)

DATABASE_KEY_BYTES: Final = 32
DATABASE_KEY_VERSION: Final = 1
DATABASE_KEYCHAIN_SERVICE: Final = "com.openai.local-money-agent.database"
# Retained only as a legacy identifier for compatibility checks. New keys are
# always stored under a path-derived identity.
DATABASE_KEYCHAIN_USERNAME: Final = "sqlcipher-database-key-v1"
DATABASE_KEYCHAIN_PATH_USERNAME_PREFIX: Final = "sqlcipher-database-key-path-v1"
DEFAULT_DATABASE_RELATIVE_PATH: Final = Path(".private") / "money.db"

_MAX_KEYCHAIN_VALUE_LENGTH: Final = 256
_PROBE_USERNAME_PREFIX: Final = "__money_agent_database_key_probe__"
_MACOS_BACKEND_MODULE: Final = "keyring.backends.macOS"
_KEY_HEX_RE: Final = re.compile(r"[0-9a-f]{64}\Z")
_DATABASE_PATH_DOMAIN: Final = b"local-money-agent/sqlcipher-key-path/v1\x00"


class _KeyringBackend(Protocol):
    """Narrow interface retained after validating backend identity."""

    def set_password(self, service: str, username: str, password: str) -> None: ...

    def get_password(self, service: str, username: str) -> str | None: ...

    def delete_password(self, service: str, username: str) -> None: ...


def _is_macos_keychain_backend(backend: object) -> bool:
    return type(backend).__module__ == _MACOS_BACKEND_MODULE


def database_keychain_username(database_path: Path | str) -> str:
    """Derive a non-reversible Keychain identity from one canonical DB path."""

    if not isinstance(database_path, (Path, str)):
        raise ValueError("Invalid encrypted database path.")
    raw_path = os.fspath(database_path)
    if not raw_path or "\x00" in raw_path:
        raise ValueError("Invalid encrypted database path.")
    canonical_path = os.path.abspath(os.path.normpath(raw_path))
    path_digest = hashlib.sha256(_DATABASE_PATH_DOMAIN + os.fsencode(canonical_path)).hexdigest()
    return f"{DATABASE_KEYCHAIN_PATH_USERNAME_PREFIX}:{path_digest}"


def _encode_database_key(key: bytes) -> str:
    if not isinstance(key, bytes) or len(key) != DATABASE_KEY_BYTES:
        raise ValueError("A database key must be exactly 32 bytes.")
    return json.dumps(
        {"key_hex": key.hex(), "version": DATABASE_KEY_VERSION},
        sort_keys=True,
        separators=(",", ":"),
    )


def _decode_database_key(raw: str) -> bytes:
    if not isinstance(raw, str) or not raw or len(raw) > _MAX_KEYCHAIN_VALUE_LENGTH:
        raise ValueError("Invalid stored database key.")
    try:
        parsed: object = json.loads(raw)
    except (json.JSONDecodeError, RecursionError):
        raise ValueError("Invalid stored database key.") from None
    if not isinstance(parsed, dict) or set(parsed) != {"key_hex", "version"}:
        raise ValueError("Invalid stored database key.")

    version = parsed["version"]
    key_hex = parsed["key_hex"]
    if (
        isinstance(version, bool)
        or not isinstance(version, int)
        or version != DATABASE_KEY_VERSION
        or not isinstance(key_hex, str)
        or _KEY_HEX_RE.fullmatch(key_hex) is None
    ):
        raise ValueError("Invalid stored database key.")

    key = bytes.fromhex(key_hex)
    if len(key) != DATABASE_KEY_BYTES:
        raise ValueError("Invalid stored database key.")
    return key


class DatabaseKeyStore:
    """Return a persistent random SQLCipher key from native macOS Keychain.

    Construction verifies the platform, validates the exact backend identity,
    retains that backend object, and performs a representative versioned
    set/get/delete round trip. There is no alternate backend or file fallback.
    """

    __slots__ = ("_backend", "_username")

    def __init__(self, database_path: Path | str | None = None) -> None:
        try:
            self._username = database_keychain_username(
                Path.cwd() / DEFAULT_DATABASE_RELATIVE_PATH
                if database_path is None
                else database_path
            )
        except (OSError, ValueError):
            raise DatabaseKeyStorageError(
                "The database-key identity could not be derived safely."
            ) from None
        if sys.platform != "darwin":
            raise DatabaseKeychainUnavailableError(
                "Database encryption requires the native macOS Keychain."
            )
        try:
            backend = keyring.get_keyring()
        except Exception:
            raise DatabaseKeychainUnavailableError(
                "macOS Keychain is unavailable for database encryption."
            ) from None
        if not _is_macos_keychain_backend(backend):
            raise DatabaseKeychainUnavailableError(
                "The active database-key backend is not the native macOS Keychain."
            )

        # The module-level keyring dispatcher is mutable. All subsequent secret
        # operations must use the exact backend object whose identity was checked.
        self._backend = cast(_KeyringBackend, backend)
        self._probe_round_trip()

    def __repr__(self) -> str:
        return "DatabaseKeyStore(backend=<validated native macOS Keychain>)"

    def _probe_round_trip(self) -> None:
        username = f"{_PROBE_USERNAME_PREFIX}:{uuid4()}"
        try:
            expected_key = secrets.token_bytes(DATABASE_KEY_BYTES)
            expected_raw = _encode_database_key(expected_key)
        except Exception:
            raise DatabaseKeychainUnavailableError(
                "Could not run the database-key Keychain security probe."
            ) from None
        operation_failed = False

        try:
            self._backend.set_password(
                DATABASE_KEYCHAIN_SERVICE,
                username,
                expected_raw,
            )
            observed_raw = self._backend.get_password(
                DATABASE_KEYCHAIN_SERVICE,
                username,
            )
            if not isinstance(observed_raw, str) or not hmac.compare_digest(
                observed_raw,
                expected_raw,
            ):
                operation_failed = True
            else:
                try:
                    observed_key = _decode_database_key(observed_raw)
                except ValueError:
                    operation_failed = True
                else:
                    if not hmac.compare_digest(observed_key, expected_key):
                        operation_failed = True
        except Exception:
            operation_failed = True
        finally:
            try:
                self._backend.delete_password(DATABASE_KEYCHAIN_SERVICE, username)
                if self._backend.get_password(DATABASE_KEYCHAIN_SERVICE, username) is not None:
                    operation_failed = True
            except Exception:
                operation_failed = True

        if operation_failed:
            raise DatabaseKeychainUnavailableError(
                "macOS Keychain failed the database-key security probe."
            )

    def load_existing_key(self) -> bytes | None:
        """Load a current-version 256-bit key without creating one."""

        try:
            raw = self._backend.get_password(
                DATABASE_KEYCHAIN_SERVICE,
                self._username,
            )
        except Exception:
            raise DatabaseKeyStorageError(
                "Could not read the database encryption key from Keychain."
            ) from None
        if raw is None:
            return None
        if not isinstance(raw, str):
            raise DatabaseKeyStorageError("The stored database encryption key is invalid.")
        try:
            return _decode_database_key(raw)
        except ValueError:
            raise DatabaseKeyStorageError(
                "The stored database encryption key is invalid."
            ) from None

    def get_or_create_key(self) -> bytes:
        """Return the existing key or create, store, and verify 32 random bytes."""

        existing = self.load_existing_key()
        if existing is not None:
            return existing

        try:
            created = secrets.token_bytes(DATABASE_KEY_BYTES)
        except Exception:
            raise DatabaseKeyStorageError(
                "Could not generate the database encryption key safely."
            ) from None
        if not isinstance(created, bytes) or len(created) != DATABASE_KEY_BYTES:
            raise DatabaseKeyStorageError("Could not generate the database encryption key safely.")
        raw = _encode_database_key(created)

        try:
            self._backend.set_password(
                DATABASE_KEYCHAIN_SERVICE,
                self._username,
                raw,
            )
            observed_raw = self._backend.get_password(
                DATABASE_KEYCHAIN_SERVICE,
                self._username,
            )
        except Exception:
            raise DatabaseKeyStorageError(
                "Could not store the database encryption key in Keychain."
            ) from None

        if not isinstance(observed_raw, str) or not hmac.compare_digest(
            observed_raw,
            raw,
        ):
            raise DatabaseKeyStorageError("Keychain did not preserve the database encryption key.")
        try:
            observed = _decode_database_key(observed_raw)
        except ValueError:
            raise DatabaseKeyStorageError(
                "Keychain did not preserve the database encryption key."
            ) from None
        if not hmac.compare_digest(observed, created):
            raise DatabaseKeyStorageError("Keychain did not preserve the database encryption key.")
        return observed
