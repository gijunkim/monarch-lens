"""Security regressions for authentication and credential persistence."""

from __future__ import annotations

import builtins
import logging
import pickle
from typing import Any

import pytest
from gql.transport.exceptions import TransportQueryError, TransportServerError

from monarch_lens.auth import (
    AuthenticationError,
    AuthenticationRequiredError,
    CookieSession,
    InvalidCookieHeaderError,
    authenticate_cookie_header,
    parse_cookie_header,
)
from monarch_lens.auth.community import (
    HardenedMonarchClient,
    UnsafeSessionPersistenceError,
)
from monarch_lens.auth.keychain import KeychainSessionStore


def test_cookie_parser_preserves_equals_and_accepts_header_prefix() -> None:
    parsed = parse_cookie_header(
        "Cookie: session_id=session==; csrftoken=csrf==; cf_clearance=clearance"
    )
    assert parsed == {
        "session_id": "session==",
        "csrftoken": "csrf==",
        "cf_clearance": "clearance",
    }


@pytest.mark.parametrize("suffix", ["\n", "\r\n", ";", "; \r\n"])
def test_cookie_parser_accepts_browser_paste_boundaries(suffix: str) -> None:
    parsed = parse_cookie_header("\r\n Cookie: session_id=a; csrftoken=b" + suffix)
    assert parsed == {"session_id": "a", "csrftoken": "b"}


@pytest.mark.parametrize(
    "header",
    [
        "",
        "session_id=s",
        "csrftoken=c",
        "session_id=s; csrftoken=c; session_id=duplicate",
        "session_id=s; csrftoken=c\ninjected=value",
        "session_id=s; malformed; csrftoken=c",
        "session_id=s; csrftoken=c;;",
        "session_id=s;; csrftoken=c;",
        "session_id=s; csrftoken=c; malformed;",
        "session_id=s;\rcsrftoken=c",
        "session_id=s;\tcsrftoken=c",
        "session_id=s; csrftoken=c\x7f",
        "session_id=s; csrftoken=c\x00x",
    ],
)
def test_cookie_parser_rejects_ambiguous_or_incomplete_input(header: str) -> None:
    with pytest.raises(InvalidCookieHeaderError) as caught:
        parse_cookie_header(header)
    if header:
        assert header not in str(caught.value)


def test_session_repr_never_contains_cookie_material() -> None:
    session = CookieSession(cookies={"session_id": "session-secret", "csrftoken": "csrf-secret"})
    representation = repr(session)
    assert "session-secret" not in representation
    assert "csrf-secret" not in representation
    assert "session_id" not in representation
    assert "cookies=<redacted>" in representation


@pytest.mark.asyncio
async def test_authentication_probes_before_saving_and_never_calls_pickle_methods(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from monarch_lens.auth import authenticate as authenticate_module

    events: list[str] = []

    class Store:
        def save_session(self, session: CookieSession) -> None:
            events.append("save")
            assert dict(session.cookies) == {
                "session_id": "session-secret",
                "csrftoken": "csrf-secret",
            }

    class Client:
        def set_cookies(self, cookies: dict[str, str]) -> None:
            events.append("set_cookies")
            assert cookies["session_id"] == "session-secret"

        async def get_accounts(self) -> dict[str, Any]:
            events.append("probe")
            return {"accounts": [{"id": "one"}, {"id": "two"}]}

        def save_session(self, filename: str | None = None) -> None:
            raise AssertionError(filename)

        def load_session(self, filename: str | None = None) -> None:
            raise AssertionError(filename)

    client = Client()
    monkeypatch.setattr(
        authenticate_module,
        "create_hardened_community_client",
        lambda *, timeout_seconds: client,
    )

    result = await authenticate_cookie_header(
        "session_id=session-secret; csrftoken=csrf-secret",
        store=Store(),  # type: ignore[arg-type]
    )

    assert result.authenticated is True
    assert result.auth_mode == "cookie"
    assert result.account_count == 2
    assert events == ["set_cookies", "probe", "save"]


@pytest.mark.asyncio
async def test_failed_probe_never_stores_and_never_exposes_upstream_secret(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from monarch_lens.auth import authenticate as authenticate_module

    secret = "session_id=upstream-secret"
    saved = False

    class Store:
        def save_session(self, session: CookieSession) -> None:
            nonlocal saved
            del session
            saved = True

    class Client:
        def set_cookies(self, cookies: dict[str, str]) -> None:
            del cookies

        async def get_accounts(self) -> dict[str, Any]:
            raise RuntimeError(secret)

    monkeypatch.setattr(
        authenticate_module,
        "create_hardened_community_client",
        lambda *, timeout_seconds: Client(),
    )

    with caplog.at_level(logging.DEBUG), pytest.raises(AuthenticationError) as caught:
        await authenticate_cookie_header(
            "session_id=session-secret; csrftoken=csrf-secret",
            store=Store(),  # type: ignore[arg-type]
        )

    assert saved is False
    assert secret not in str(caught.value)
    assert "session-secret" not in caplog.text
    assert "csrf-secret" not in caplog.text
    assert secret not in caplog.text


def test_hardened_client_has_no_delete_surface_and_blocks_pickle_persistence() -> None:
    client = object.__new__(HardenedMonarchClient)

    assert not hasattr(client, "delete_session")
    with pytest.raises(UnsafeSessionPersistenceError):
        client.save_session()
    with pytest.raises(UnsafeSessionPersistenceError):
        client.load_session()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        TransportServerError("reflected-cookie-secret", code=401),
        TransportServerError("reflected-cookie-secret", code=403),
        TransportQueryError(
            "reflected-cookie-secret",
            errors=[{"extensions": {"code": "UNAUTHENTICATED"}}],
        ),
    ],
)
async def test_transport_auth_failures_are_classified_without_message_text(
    failure: Exception,
) -> None:
    class RawClient:
        async def get_accounts(self) -> dict[str, Any]:
            raise failure

    client = object.__new__(HardenedMonarchClient)
    client._client = RawClient()  # type: ignore[attr-defined]

    with pytest.raises(AuthenticationRequiredError) as caught:
        await client.get_accounts()

    assert "reflected-cookie-secret" not in str(caught.value)
    assert caught.value.__cause__ is None


@pytest.mark.asyncio
async def test_gql_debug_logging_cannot_emit_raw_financial_data(
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret = "raw-financial-response-secret"

    class RawClient:
        async def get_accounts(self) -> dict[str, Any]:
            logging.getLogger("gql.transport.aiohttp").debug(
                "raw response: %s",
                secret,
            )
            return {"accounts": []}

    client = object.__new__(HardenedMonarchClient)
    client._client = RawClient()  # type: ignore[attr-defined]

    with caplog.at_level(logging.DEBUG):
        assert await client.get_accounts() == {"accounts": []}

    assert secret not in caplog.text


def test_keychain_round_trip_never_uses_file_or_pickle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from monarch_lens import keychain

    class MacOSBackend:
        @staticmethod
        def set_password(service: str, username: str, value: str) -> None:
            values[(service, username)] = value

        @staticmethod
        def get_password(service: str, username: str) -> str | None:
            return values.get((service, username))

        @staticmethod
        def delete_password(service: str, username: str) -> None:
            values.pop((service, username), None)

    MacOSBackend.__module__ = "keyring.backends.macOS"
    values: dict[tuple[str, str], str] = {}
    backend = MacOSBackend()

    class InMemoryKeyring:
        @staticmethod
        def get_keyring() -> object:
            return backend

    monkeypatch.setattr(keychain, "keyring", InMemoryKeyring())
    monkeypatch.setattr(keychain.sys, "platform", "darwin")
    keychain_store = KeychainSessionStore()

    def forbidden(*args: object, **kwargs: object) -> None:
        del args, kwargs
        raise AssertionError("plaintext persistence attempted")

    monkeypatch.setattr(builtins, "open", forbidden)
    monkeypatch.setattr(pickle, "dump", forbidden)
    monkeypatch.setattr(pickle, "load", forbidden)

    session = CookieSession(cookies={"session_id": "session", "csrftoken": "csrf"})
    keychain_store.save_session(session)
    assert keychain_store.load_session() == session
