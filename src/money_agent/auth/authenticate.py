"""Terminal-oriented cookie authentication with no persistence side effects."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass

from money_agent.auth.community import (
    create_hardened_community_client,
    validate_timeout,
)
from money_agent.auth.errors import AuthenticationError
from money_agent.auth.keychain import KeychainSessionStore
from money_agent.auth.session import AUTH_MODE_COOKIE, CookieSession, parse_cookie_header


@dataclass(frozen=True, slots=True)
class AuthenticationResult:
    """Non-secret result of a successful connection probe."""

    authenticated: bool
    auth_mode: str
    account_count: int


async def authenticate_cookie_header(
    cookie_header: str,
    *,
    store: KeychainSessionStore | None = None,
    timeout_seconds: float = 20.0,
) -> AuthenticationResult:
    """Validate browser cookies against Monarch and save them to Keychain.

    The caller must collect ``cookie_header`` through hidden terminal input.
    This function never prints or logs it and never invokes the community
    client's pickle-backed ``save_session`` or ``load_session`` methods.
    """

    validated_timeout = validate_timeout(timeout_seconds)
    cookies = parse_cookie_header(cookie_header)
    del cookie_header
    session = CookieSession(cookies=cookies)

    # Fail before making a network request when secure storage is unavailable.
    session_store = store or KeychainSessionStore()
    client = create_hardened_community_client(timeout_seconds=timeout_seconds)
    client.set_cookies(dict(session.cookies))

    try:
        response = await asyncio.wait_for(
            client.get_accounts(),
            timeout=validated_timeout,
        )
    except TimeoutError:
        raise AuthenticationError("Monarch authentication timed out.") from None
    except Exception:
        raise AuthenticationError("Monarch rejected the browser session.") from None

    if not isinstance(response, Mapping):
        raise AuthenticationError("Monarch returned an unsupported authentication response.")
    accounts = response.get("accounts")
    if not isinstance(accounts, list):
        raise AuthenticationError("Monarch returned an unsupported authentication response.")

    session_store.save_session(session)
    return AuthenticationResult(
        authenticated=True,
        auth_mode=AUTH_MODE_COOKIE,
        account_count=len(accounts),
    )
