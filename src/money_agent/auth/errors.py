"""Authentication errors with deliberately non-sensitive messages."""

from __future__ import annotations


class AuthenticationError(RuntimeError):
    """A Monarch session could not be authenticated safely."""


class AuthenticationRequiredError(AuthenticationError):
    """No usable Monarch session exists in macOS Keychain."""


class InvalidCookieHeaderError(AuthenticationError, ValueError):
    """A browser Cookie header is malformed or lacks required cookies."""


class KeychainUnavailableError(AuthenticationError):
    """The active credential backend is not a usable macOS Keychain."""


class SessionStorageError(AuthenticationError):
    """A Keychain session operation failed closed."""
