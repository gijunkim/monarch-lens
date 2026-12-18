"""Shared, fail-closed transport for independent native Keychain identities."""

from __future__ import annotations

import hmac
import sys
from collections.abc import Callable
from typing import Protocol, cast
from uuid import uuid4

import keyring


class _KeyringBackend(Protocol):
    """Small structural type for backend identity inspection."""

    def set_password(self, service: str, username: str, password: str) -> None: ...

    def get_password(self, service: str, username: str) -> str | None: ...

    def delete_password(self, service: str, username: str) -> None: ...


class NativeKeychain:
    """Retain only the backend that passed the platform and round-trip checks."""

    __slots__ = ("_backend",)

    def __init__(
        self, service: str, probe_prefix: str, sample: Callable[[], str], error: type[Exception]
    ) -> None:
        if sys.platform != "darwin":
            raise error("The native macOS Keychain is required.")
        try:
            backend = keyring.get_keyring()
            if type(backend).__module__ != "keyring.backends.macOS":
                raise error
            self._backend = cast(_KeyringBackend, backend)
            expected = sample()
            username = f"{probe_prefix}:{uuid4()}"
            try:
                self._backend.set_password(service, username, expected)
                observed = self._backend.get_password(service, username)
                if not isinstance(observed, str) or not hmac.compare_digest(observed, expected):
                    raise error
            finally:
                self._backend.delete_password(service, username)
                if self._backend.get_password(service, username) is not None:
                    raise error
        except Exception:
            raise error("The native macOS Keychain failed secure verification.") from None
