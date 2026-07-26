"""macOS Keychain-only Monarch session storage."""

from __future__ import annotations

import hmac
import secrets
import sys
from typing import Final, Protocol, cast
from uuid import uuid4

import keyring

from money_agent.auth.errors import KeychainUnavailableError, SessionStorageError
from money_agent.auth.session import CookieSession

KEYCHAIN_SERVICE: Final = "com.openai.local-money-agent.monarch"
KEYCHAIN_USERNAME: Final = "cookie-session-v1"
_PROBE_USERNAME_PREFIX: Final = "__money_agent_keychain_probe__"
_MACOS_BACKEND_MODULE: Final = "keyring.backends.macOS"


class _KeyringBackend(Protocol):
    """Small structural type for backend identity inspection."""

    def set_password(self, service: str, username: str, password: str) -> None: ...

    def get_password(self, service: str, username: str) -> str | None: ...

    def delete_password(self, service: str, username: str) -> None: ...


def _is_macos_keychain_backend(backend: object) -> bool:
    return type(backend).__module__ == _MACOS_BACKEND_MODULE


class KeychainSessionStore:
    """Store Monarch cookies exclusively in the native macOS Keychain.

    Construction validates the platform, verifies the exact backend identity,
    and performs a representative set/get/delete round trip. There is no
    alternate backend or filesystem path.
    """

    def __init__(self) -> None:
        if sys.platform != "darwin":
            raise KeychainUnavailableError(
                "Monarch authentication requires the native macOS Keychain."
            )
        try:
            backend = keyring.get_keyring()
        except Exception:
            raise KeychainUnavailableError("macOS Keychain is unavailable.") from None
        if not _is_macos_keychain_backend(backend):
            raise KeychainUnavailableError(
                "The active credential backend is not the native macOS Keychain."
            )
        # Retain the exact backend object that passed identity validation. The
        # module-level keyring dispatcher is mutable and must not be consulted
        # again after this point.
        self._backend = cast(_KeyringBackend, backend)
        self._probe_round_trip()

    def _probe_round_trip(self) -> None:
        username = f"{_PROBE_USERNAME_PREFIX}:{uuid4()}"
        expected = secrets.token_urlsafe(32)
        wrote_probe = False
        operation_failed = False
        try:
            self._backend.set_password(KEYCHAIN_SERVICE, username, expected)
            wrote_probe = True
            observed = self._backend.get_password(KEYCHAIN_SERVICE, username)
            if not isinstance(observed, str) or not hmac.compare_digest(observed, expected):
                operation_failed = True
        except Exception:
            operation_failed = True
        finally:
            if wrote_probe:
                try:
                    self._backend.delete_password(KEYCHAIN_SERVICE, username)
                except Exception:
                    operation_failed = True

        if operation_failed:
            raise KeychainUnavailableError("macOS Keychain failed a secure round-trip probe.")

    def save_session(self, session: CookieSession) -> None:
        """Save and verify a versioned session value."""

        raw = session.to_storage_json()
        try:
            self._backend.set_password(KEYCHAIN_SERVICE, KEYCHAIN_USERNAME, raw)
            observed = self._backend.get_password(KEYCHAIN_SERVICE, KEYCHAIN_USERNAME)
            if not isinstance(observed, str) or not hmac.compare_digest(observed, raw):
                self._backend.delete_password(KEYCHAIN_SERVICE, KEYCHAIN_USERNAME)
                raise SessionStorageError("The Keychain did not preserve the session.")
        except SessionStorageError:
            raise
        except Exception:
            raise SessionStorageError("Could not save the Monarch session to Keychain.") from None

    def load_session(self) -> CookieSession | None:
        """Load a session, treating malformed entries as a hard storage error."""

        try:
            raw = self._backend.get_password(KEYCHAIN_SERVICE, KEYCHAIN_USERNAME)
        except Exception:
            raise SessionStorageError("Could not read the Monarch session from Keychain.") from None
        if raw is None:
            return None
        if not isinstance(raw, str):
            raise SessionStorageError("The stored Monarch session is invalid.")
        try:
            return CookieSession.from_storage_json(raw)
        except ValueError:
            raise SessionStorageError("The stored Monarch session is invalid.") from None

    def has_session(self) -> bool:
        """Return whether a valid current-version session exists."""

        return self.load_session() is not None

    def delete_session(self) -> bool:
        """Delete the Keychain session and verify removal."""

        try:
            existing = self._backend.get_password(KEYCHAIN_SERVICE, KEYCHAIN_USERNAME)
            if existing is None:
                return False
            self._backend.delete_password(KEYCHAIN_SERVICE, KEYCHAIN_USERNAME)
            if self._backend.get_password(KEYCHAIN_SERVICE, KEYCHAIN_USERNAME) is not None:
                raise SessionStorageError("The Monarch session could not be removed.")
        except SessionStorageError:
            raise
        except Exception:
            raise SessionStorageError(
                "Could not delete the Monarch session from Keychain."
            ) from None
        return True
