"""Authentication and macOS Keychain-only secure session storage."""

from monarch_lens.auth.authenticate import (
    AuthenticationResult,
    authenticate_cookie_header,
    authenticate_login,
)
from monarch_lens.auth.errors import (
    AuthenticationError,
    AuthenticationRequiredError,
    InvalidCookieHeaderError,
    KeychainUnavailableError,
    SessionStorageError,
)
from monarch_lens.auth.keychain import KeychainSessionStore
from monarch_lens.auth.session import CookieSession, TokenSession, parse_cookie_header
from monarch_lens.auth.status import AuthStatus, authentication_status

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
    "TokenSession",
    "authenticate_cookie_header",
    "authenticate_login",
    "authentication_status",
    "parse_cookie_header",
]
