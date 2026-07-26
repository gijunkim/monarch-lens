"""Authenticated hardened Monarch client and adapter factories."""

from __future__ import annotations

from money_agent.auth.community import (
    HardenedMonarchClient,
    create_hardened_community_client,
    validate_timeout,
)
from money_agent.auth.errors import AuthenticationRequiredError
from money_agent.auth.keychain import KeychainSessionStore
from money_agent.monarch.adapter import MonarchReadAdapter
from money_agent.monarch.sync_adapter import MonarchSyncAdapter


def build_authenticated_client(
    *,
    store: KeychainSessionStore | None = None,
    timeout_seconds: float = 20.0,
) -> HardenedMonarchClient:
    """Construct a cookie-auth client from Keychain without network activity."""

    validated_timeout = validate_timeout(timeout_seconds)
    session_store = store or KeychainSessionStore()
    session = session_store.load_session()
    if session is None:
        raise AuthenticationRequiredError("No Monarch session exists in macOS Keychain.")

    client = create_hardened_community_client(timeout_seconds=validated_timeout)
    client.set_cookies(dict(session.cookies))
    return client


def create_authenticated_adapter(
    *,
    store: KeychainSessionStore | None = None,
    timeout_seconds: float = 20.0,
) -> MonarchReadAdapter:
    """Create the bounded read adapter from a Keychain session."""

    client = build_authenticated_client(
        store=store,
        timeout_seconds=timeout_seconds,
    )
    return MonarchReadAdapter(client, timeout_seconds=timeout_seconds)


def create_authenticated_sync_adapter(
    *,
    store: KeychainSessionStore | None = None,
    timeout_seconds: float = 20.0,
) -> MonarchSyncAdapter:
    """Create the internal normalized sync adapter from a Keychain session."""

    client = build_authenticated_client(
        store=store,
        timeout_seconds=timeout_seconds,
    )
    return MonarchSyncAdapter(client, timeout_seconds=timeout_seconds)
