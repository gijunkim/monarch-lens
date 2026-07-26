"""Unit tests for native-Keychain-only session storage."""

from __future__ import annotations

import json

import pytest

from money_agent.auth.errors import KeychainUnavailableError, SessionStorageError
from money_agent.auth.keychain import (
    KEYCHAIN_SERVICE,
    KEYCHAIN_USERNAME,
    KeychainSessionStore,
)
from money_agent.auth.session import CookieSession


class MacOSKeychainBackend:
    """Backend identity stand-in; behavior lives on ``FakeKeyring``."""

    def __init__(self, owner: FakeKeyring) -> None:
        self._owner = owner

    def set_password(self, service: str, username: str, value: str) -> None:
        self._owner.set_password(service, username, value)

    def get_password(self, service: str, username: str) -> str | None:
        return self._owner.get_password(service, username)

    def delete_password(self, service: str, username: str) -> None:
        self._owner.delete_password(service, username)


MacOSKeychainBackend.__module__ = "keyring.backends.macOS"


class FakeKeyring:
    def __init__(self) -> None:
        self.backend = MacOSKeychainBackend(self)
        self.values: dict[tuple[str, str], str] = {}
        self.set_calls: list[tuple[str, str, str]] = []
        self.get_calls: list[tuple[str, str]] = []
        self.delete_calls: list[tuple[str, str]] = []
        self.raise_on_set = False
        self.raise_on_get = False
        self.raise_on_delete = False
        self.drop_writes = False

    def get_keyring(self) -> object:
        return self.backend

    def set_password(self, service: str, username: str, value: str) -> None:
        self.set_calls.append((service, username, value))
        if self.raise_on_set:
            raise RuntimeError("unavailable")
        if not self.drop_writes:
            self.values[(service, username)] = value

    def get_password(self, service: str, username: str) -> str | None:
        self.get_calls.append((service, username))
        if self.raise_on_get:
            raise RuntimeError("unavailable")
        return self.values.get((service, username))

    def delete_password(self, service: str, username: str) -> None:
        self.delete_calls.append((service, username))
        if self.raise_on_delete:
            raise RuntimeError("unavailable")
        self.values.pop((service, username), None)


@pytest.fixture
def fake_keyring(monkeypatch: pytest.MonkeyPatch) -> FakeKeyring:
    from money_agent.auth import keychain

    fake = FakeKeyring()
    monkeypatch.setattr(keychain, "keyring", fake)
    monkeypatch.setattr(keychain.sys, "platform", "darwin")
    return fake


@pytest.fixture
def keychain_store(fake_keyring: FakeKeyring) -> KeychainSessionStore:
    return KeychainSessionStore()


def cookie_session() -> CookieSession:
    return CookieSession(
        cookies={
            "session_id": "session-secret",
            "csrftoken": "csrf-secret",
            "cf_clearance": "clearance-secret",
        }
    )


def test_constructor_runs_isolated_set_get_delete_probe(fake_keyring: FakeKeyring) -> None:
    KeychainSessionStore()

    assert len(fake_keyring.set_calls) == 1
    probe_service, probe_username, probe_value = fake_keyring.set_calls[0]
    assert probe_service == KEYCHAIN_SERVICE
    assert probe_username != KEYCHAIN_USERNAME
    assert probe_value
    assert fake_keyring.get_calls == [(KEYCHAIN_SERVICE, probe_username)]
    assert fake_keyring.delete_calls == [(KEYCHAIN_SERVICE, probe_username)]
    assert fake_keyring.values == {}


def test_non_macos_platform_fails_before_touching_backend(
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from money_agent.auth import keychain

    monkeypatch.setattr(keychain.sys, "platform", "linux")

    with pytest.raises(KeychainUnavailableError):
        KeychainSessionStore()
    assert fake_keyring.set_calls == []


def test_non_macos_keyring_backend_is_rejected(
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class OtherBackend:
        pass

    monkeypatch.setattr(fake_keyring, "get_keyring", lambda: OtherBackend())

    with pytest.raises(KeychainUnavailableError):
        KeychainSessionStore()
    assert fake_keyring.set_calls == []


@pytest.mark.parametrize("failure", ["set", "get", "delete", "drop"])
def test_any_probe_failure_fails_closed(
    fake_keyring: FakeKeyring,
    failure: str,
) -> None:
    if failure == "set":
        fake_keyring.raise_on_set = True
    elif failure == "get":
        fake_keyring.raise_on_get = True
    elif failure == "delete":
        fake_keyring.raise_on_delete = True
    else:
        fake_keyring.drop_writes = True

    with pytest.raises(KeychainUnavailableError):
        KeychainSessionStore()


def test_versioned_cookie_session_round_trip(
    keychain_store: KeychainSessionStore,
    fake_keyring: FakeKeyring,
) -> None:
    expected = cookie_session()

    keychain_store.save_session(expected)
    raw = fake_keyring.values[(KEYCHAIN_SERVICE, KEYCHAIN_USERNAME)]
    stored = json.loads(raw)

    assert stored == {
        "version": 1,
        "auth_mode": "cookie",
        "cookies": {
            "session_id": "session-secret",
            "csrftoken": "csrf-secret",
            "cf_clearance": "clearance-secret",
        },
    }
    assert keychain_store.load_session() == expected
    assert keychain_store.has_session() is True
    assert "session-secret" not in repr(expected)
    assert "csrf-secret" not in repr(expected)


def test_save_verification_failure_does_not_fall_back(
    keychain_store: KeychainSessionStore,
    fake_keyring: FakeKeyring,
) -> None:
    fake_keyring.drop_writes = True

    with pytest.raises(SessionStorageError):
        keychain_store.save_session(cookie_session())

    assert (KEYCHAIN_SERVICE, KEYCHAIN_USERNAME) not in fake_keyring.values


def test_corrupt_or_legacy_entry_fails_closed(
    keychain_store: KeychainSessionStore,
    fake_keyring: FakeKeyring,
) -> None:
    fake_keyring.values[(KEYCHAIN_SERVICE, KEYCHAIN_USERNAME)] = json.dumps(
        {
            "version": 0,
            "auth_mode": "cookie",
            "cookies": {"session_id": "s", "csrftoken": "c"},
        }
    )

    with pytest.raises(SessionStorageError):
        keychain_store.load_session()


def test_delete_session_is_verified(
    keychain_store: KeychainSessionStore,
    fake_keyring: FakeKeyring,
) -> None:
    assert keychain_store.delete_session() is False
    keychain_store.save_session(cookie_session())
    assert keychain_store.delete_session() is True
    assert keychain_store.delete_session() is False
    assert (KEYCHAIN_SERVICE, KEYCHAIN_USERNAME) not in fake_keyring.values


def test_backend_lookup_exception_is_sanitized(
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "session_id=do-not-leak"

    def fail() -> object:
        raise RuntimeError(secret)

    monkeypatch.setattr(fake_keyring, "get_keyring", fail)

    with pytest.raises(KeychainUnavailableError) as caught:
        KeychainSessionStore()
    assert secret not in str(caught.value)


def test_validated_backend_cannot_be_replaced_before_storage(
    keychain_store: KeychainSessionStore,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from money_agent.auth import keychain

    class ReplacementDispatcher:
        @staticmethod
        def set_password(service: str, username: str, value: str) -> None:
            del service, username, value
            raise AssertionError("replacement backend received credential material")

        @staticmethod
        def get_password(service: str, username: str) -> str | None:
            del service, username
            raise AssertionError("replacement backend was queried")

        @staticmethod
        def delete_password(service: str, username: str) -> None:
            del service, username
            raise AssertionError("replacement backend was mutated")

    monkeypatch.setattr(keychain, "keyring", ReplacementDispatcher())

    expected = cookie_session()
    keychain_store.save_session(expected)

    assert fake_keyring.values[(KEYCHAIN_SERVICE, KEYCHAIN_USERNAME)] == (
        expected.to_storage_json()
    )
