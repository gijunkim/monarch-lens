"""macOS Keychain-only Monarch session storage."""

from __future__ import annotations

import hmac
import secrets
from typing import Final

from monarch_lens.auth.errors import KeychainUnavailableError, SessionStorageError
from monarch_lens.auth.session import Session, decode_session
from monarch_lens.keychain import NativeKeychain

KEYCHAIN_SERVICE: Final = "com.openai.local-money-agent.monarch"
KEYCHAIN_USERNAME: Final = "cookie-session-v1"
_PROBE_USERNAME_PREFIX: Final = "__monarch_lens_keychain_probe__"


class KeychainSessionStore(NativeKeychain):
    """Store Monarch sessions exclusively in the native macOS Keychain.

    Construction validates the platform, verifies the exact backend identity,
    and performs a representative set/get/delete round trip. There is no
    alternate backend or filesystem path.
    """

    def __init__(self) -> None:
        super().__init__(
            KEYCHAIN_SERVICE,
            _PROBE_USERNAME_PREFIX,
            lambda: secrets.token_urlsafe(32),
            KeychainUnavailableError,
        )

    def save_session(self, session: Session) -> None:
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

    def load_session(self) -> Session | None:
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
            return decode_session(raw)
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
