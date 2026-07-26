"""Security regressions for the separate SQLCipher database-key boundary."""

from __future__ import annotations

import builtins
import json
import pickle
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from money_agent.auth.keychain import KEYCHAIN_SERVICE as MONARCH_KEYCHAIN_SERVICE
from money_agent.storage.errors import (
    DatabaseKeychainUnavailableError,
    DatabaseKeyStorageError,
)
from money_agent.storage.keychain import (
    DATABASE_KEY_BYTES,
    DATABASE_KEY_VERSION,
    DATABASE_KEYCHAIN_PATH_USERNAME_PREFIX,
    DATABASE_KEYCHAIN_SERVICE,
    DATABASE_KEYCHAIN_USERNAME,
    DEFAULT_DATABASE_RELATIVE_PATH,
    DatabaseKeyStore,
    database_keychain_username,
)


class MacOSKeychainBackend:
    """Native-backend identity stand-in whose behavior is held by its owner."""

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
        self.raise_on_set: Exception | None = None
        self.raise_on_get: Exception | None = None
        self.raise_on_delete: Exception | None = None
        self.drop_writes = False

    def get_keyring(self) -> object:
        return self.backend

    def set_password(self, service: str, username: str, value: str) -> None:
        self.set_calls.append((service, username, value))
        if self.raise_on_set is not None:
            raise self.raise_on_set
        if not self.drop_writes:
            self.values[(service, username)] = value

    def get_password(self, service: str, username: str) -> str | None:
        self.get_calls.append((service, username))
        if self.raise_on_get is not None:
            raise self.raise_on_get
        return self.values.get((service, username))

    def delete_password(self, service: str, username: str) -> None:
        self.delete_calls.append((service, username))
        if self.raise_on_delete is not None:
            raise self.raise_on_delete
        self.values.pop((service, username), None)


def _default_keychain_username() -> str:
    return database_keychain_username(Path.cwd() / DEFAULT_DATABASE_RELATIVE_PATH)


@pytest.fixture
def fake_keyring(monkeypatch: pytest.MonkeyPatch) -> FakeKeyring:
    from money_agent.storage import keychain

    fake = FakeKeyring()
    monkeypatch.setattr(keychain, "keyring", fake)
    monkeypatch.setattr(keychain.sys, "platform", "darwin")
    return fake


def test_constructor_uses_representative_versioned_probe_and_removes_it(
    fake_keyring: FakeKeyring,
) -> None:
    store = DatabaseKeyStore()

    assert len(fake_keyring.set_calls) == 1
    service, probe_username, raw = fake_keyring.set_calls[0]
    assert service == DATABASE_KEYCHAIN_SERVICE
    assert probe_username != _default_keychain_username()
    parsed = json.loads(raw)
    assert parsed["version"] == DATABASE_KEY_VERSION
    assert len(bytes.fromhex(parsed["key_hex"])) == DATABASE_KEY_BYTES
    assert fake_keyring.delete_calls == [(DATABASE_KEYCHAIN_SERVICE, probe_username)]
    assert fake_keyring.values == {}
    assert "key_hex" not in repr(store)


@pytest.mark.parametrize("failure", ["set", "get", "delete", "drop"])
def test_any_representative_probe_failure_fails_closed(
    fake_keyring: FakeKeyring,
    failure: str,
) -> None:
    reflected_secret = "probe-error-must-not-escape"
    if failure == "set":
        fake_keyring.raise_on_set = RuntimeError(reflected_secret)
    elif failure == "get":
        fake_keyring.raise_on_get = RuntimeError(reflected_secret)
    elif failure == "delete":
        fake_keyring.raise_on_delete = RuntimeError(reflected_secret)
    else:
        fake_keyring.drop_writes = True

    with pytest.raises(DatabaseKeychainUnavailableError) as caught:
        DatabaseKeyStore()
    assert reflected_secret not in str(caught.value)
    assert reflected_secret not in repr(caught.value)


def test_get_or_create_round_trip_is_exactly_32_random_bytes_and_separate(
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from money_agent.storage import keychain

    generated_sizes: list[int] = []

    def synthetic_random(size: int) -> bytes:
        generated_sizes.append(size)
        return bytes([len(generated_sizes)]) * size

    monkeypatch.setattr(keychain.secrets, "token_bytes", synthetic_random)
    store = DatabaseKeyStore()

    created = store.get_or_create_key()
    loaded = store.get_or_create_key()

    assert generated_sizes == [DATABASE_KEY_BYTES, DATABASE_KEY_BYTES]
    assert created == loaded
    assert len(created) == DATABASE_KEY_BYTES
    assert DATABASE_KEYCHAIN_SERVICE != MONARCH_KEYCHAIN_SERVICE
    raw = fake_keyring.values[(DATABASE_KEYCHAIN_SERVICE, _default_keychain_username())]
    assert json.loads(raw) == {
        "key_hex": created.hex(),
        "version": DATABASE_KEY_VERSION,
    }


def test_database_paths_use_distinct_non_reversible_keychain_identities(
    fake_keyring: FakeKeyring,
    tmp_path: Path,
) -> None:
    first_path = tmp_path / "checkout-a" / ".private" / "money.db"
    second_path = tmp_path / "checkout-b" / ".private" / "money.db"
    first_store = DatabaseKeyStore(first_path)
    second_store = DatabaseKeyStore(second_path)

    first_key = first_store.get_or_create_key()
    second_key = second_store.get_or_create_key()

    stored = {
        username: raw
        for (service, username), raw in fake_keyring.values.items()
        if service == DATABASE_KEYCHAIN_SERVICE
    }
    assert len(stored) == 2
    assert all(
        username.startswith(f"{DATABASE_KEYCHAIN_PATH_USERNAME_PREFIX}:") for username in stored
    )
    assert all(str(tmp_path) not in username for username in stored)
    assert first_key != second_key
    assert (
        DatabaseKeyStore(first_path.parent / "." / first_path.name).load_existing_key() == first_key
    )


def test_concurrent_first_creation_at_different_paths_cannot_share_or_overwrite_keys(
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from money_agent.storage import keychain

    first_store = DatabaseKeyStore(tmp_path / "one" / "money.db")
    second_store = DatabaseKeyStore(tmp_path / "two" / "money.db")
    actual_usernames = {
        keychain.database_keychain_username(tmp_path / "one" / "money.db"),
        keychain.database_keychain_username(tmp_path / "two" / "money.db"),
    }
    barrier = threading.Barrier(2)
    original_get = fake_keyring.get_password

    def synchronized_get(service: str, username: str) -> str | None:
        value = original_get(service, username)
        if username in actual_usernames and value is None:
            barrier.wait(timeout=5)
        return value

    generated = iter((b"\x61" * DATABASE_KEY_BYTES, b"\x62" * DATABASE_KEY_BYTES))
    generated_lock = threading.Lock()

    def synthetic_random(size: int) -> bytes:
        assert size == DATABASE_KEY_BYTES
        with generated_lock:
            return next(generated)

    monkeypatch.setattr(fake_keyring, "get_password", synchronized_get)
    monkeypatch.setattr(keychain.secrets, "token_bytes", synthetic_random)
    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = (
            executor.submit(first_store.get_or_create_key),
            executor.submit(second_store.get_or_create_key),
        )
        keys = {future.result(timeout=10) for future in futures}

    assert keys == {b"\x61" * DATABASE_KEY_BYTES, b"\x62" * DATABASE_KEY_BYTES}
    assert {
        username
        for service, username in fake_keyring.values
        if service == DATABASE_KEYCHAIN_SERVICE
    } == actual_usernames


@pytest.mark.parametrize(
    "raw",
    [
        "not-json",
        '{"key_hex":"00","version":1}',
        '{"key_hex":"' + ("00" * 32) + '","version":0}',
        '{"extra":true,"key_hex":"' + ("00" * 32) + '","version":1}',
    ],
)
def test_corrupt_or_unsupported_keychain_values_fail_closed(
    fake_keyring: FakeKeyring,
    raw: str,
) -> None:
    store = DatabaseKeyStore()
    fake_keyring.values[(DATABASE_KEYCHAIN_SERVICE, _default_keychain_username())] = raw

    with pytest.raises(DatabaseKeyStorageError):
        store.load_existing_key()


def test_non_native_backend_and_non_macos_platform_fail_before_secret_storage(
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from money_agent.storage import keychain

    monkeypatch.setattr(keychain.sys, "platform", "linux")
    with pytest.raises(DatabaseKeychainUnavailableError):
        DatabaseKeyStore()
    assert fake_keyring.set_calls == []

    monkeypatch.setattr(keychain.sys, "platform", "darwin")

    class OtherBackend:
        pass

    monkeypatch.setattr(fake_keyring, "get_keyring", lambda: OtherBackend())
    with pytest.raises(DatabaseKeychainUnavailableError):
        DatabaseKeyStore()
    assert fake_keyring.set_calls == []


def test_validated_backend_is_retained_and_dispatcher_replacement_is_ignored(
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from money_agent.storage import keychain

    store = DatabaseKeyStore()

    class ReplacementDispatcher:
        @staticmethod
        def get_keyring() -> object:
            raise AssertionError("replacement dispatcher was consulted")

        @staticmethod
        def set_password(service: str, username: str, value: str) -> None:
            del service, username, value
            raise AssertionError("replacement backend received key material")

        @staticmethod
        def get_password(service: str, username: str) -> str | None:
            del service, username
            raise AssertionError("replacement backend was queried")

    monkeypatch.setattr(keychain, "keyring", ReplacementDispatcher())

    created = store.get_or_create_key()
    assert len(created) == DATABASE_KEY_BYTES
    assert (
        DATABASE_KEYCHAIN_SERVICE,
        _default_keychain_username(),
    ) in fake_keyring.values


def test_keychain_failures_have_no_plaintext_or_secret_bearing_fallback(
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = DatabaseKeyStore()
    reflected_secret = "database-key-must-not-appear"
    fake_keyring.raise_on_set = RuntimeError(reflected_secret)

    def forbidden(*args: object, **kwargs: object) -> None:
        del args, kwargs
        raise AssertionError("plaintext persistence attempted")

    monkeypatch.setattr(builtins, "open", forbidden)
    monkeypatch.setattr(pickle, "dump", forbidden)
    monkeypatch.setattr(pickle, "load", forbidden)

    with pytest.raises(DatabaseKeyStorageError) as caught:
        store.get_or_create_key()

    assert reflected_secret not in str(caught.value)
    assert reflected_secret not in repr(caught.value)
    assert (
        DATABASE_KEYCHAIN_SERVICE,
        _default_keychain_username(),
    ) not in fake_keyring.values
    assert (
        DATABASE_KEYCHAIN_SERVICE,
        DATABASE_KEYCHAIN_USERNAME,
    ) not in fake_keyring.values


def test_entropy_errors_are_sanitized_for_probe_and_key_creation(
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from money_agent.storage import keychain

    reflected_secret = "entropy-error-must-not-escape"

    def fail_entropy(size: int) -> bytes:
        del size
        raise RuntimeError(reflected_secret)

    with monkeypatch.context() as probe_patch:
        probe_patch.setattr(keychain.secrets, "token_bytes", fail_entropy)
        with pytest.raises(DatabaseKeychainUnavailableError) as probe_error:
            DatabaseKeyStore()
    assert reflected_secret not in str(probe_error.value)

    store = DatabaseKeyStore()
    monkeypatch.setattr(keychain.secrets, "token_bytes", fail_entropy)

    with pytest.raises(DatabaseKeyStorageError) as creation_error:
        store.get_or_create_key()
    assert reflected_secret not in str(creation_error.value)


def test_backend_lookup_error_is_sanitized(
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reflected_secret = "reflected-database-key"

    def fail() -> object:
        raise RuntimeError(reflected_secret)

    monkeypatch.setattr(fake_keyring, "get_keyring", fail)

    with pytest.raises(DatabaseKeychainUnavailableError) as caught:
        DatabaseKeyStore()
    assert reflected_secret not in str(caught.value)
    assert reflected_secret not in repr(caught.value)
