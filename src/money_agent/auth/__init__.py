"""Authentication and macOS Keychain-only secure session storage."""

from money_agent.auth.authenticate import (
    AuthenticationResult,
    authenticate_cookie_header,
)
from money_agent.auth.errors import (
    AuthenticationError,
    AuthenticationRequiredError,
    InvalidCookieHeaderError,
    KeychainUnavailableError,
    SessionStorageError,
)
from money_agent.auth.keychain import KeychainSessionStore
from money_agent.auth.session import CookieSession, parse_cookie_header
from money_agent.auth.status import AuthStatus, authentication_status

__all__ = [
    "AuthStatus",
    "AuthenticationError",
    "AuthenticationRequiredError",
    "AuthenticationResult",
    "CookieSession",
    "InvalidCookieHeaderError",
    "KeychainSessionStore",
    "KeychainUnavailableError",
    "SessionStorageError",
    "authenticate_cookie_header",
    "authentication_status",
    "parse_cookie_header",
]
