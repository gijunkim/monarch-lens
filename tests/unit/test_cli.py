from __future__ import annotations

import warnings
from pathlib import Path
from types import SimpleNamespace

from typer.testing import CliRunner

from money_agent import cli

runner = CliRunner()


def test_auth_collects_secret_with_hidden_prompt_and_never_echoes_it(
    monkeypatch,
) -> None:
    cookie_header = "session-cookie=synthetic-secret"
    received: list[str] = []

    async def fake_authenticate(value: str) -> SimpleNamespace:
        received.append(value)
        return SimpleNamespace(authenticated=True, auth_mode="cookie", account_count=3)

    monkeypatch.setattr(cli.getpass, "getpass", lambda _prompt: cookie_header)
    monkeypatch.setattr(cli, "authenticate_cookie_header", fake_authenticate)

    result = runner.invoke(cli.app, ["auth"])

    assert result.exit_code == 0
    assert received == [cookie_header]
    assert cookie_header not in result.output
    assert "verified read access to 3 account(s)" in result.output


def test_auth_never_returns_upstream_exception_text(monkeypatch) -> None:
    cookie_header = "session-cookie=synthetic-secret"

    async def fail_authentication(_value: str) -> SimpleNamespace:
        raise RuntimeError(f"upstream reflected {cookie_header}")

    monkeypatch.setattr(cli.getpass, "getpass", lambda _prompt: cookie_header)
    monkeypatch.setattr(cli, "authenticate_cookie_header", fail_authentication)

    result = runner.invoke(cli.app, ["auth"])

    assert result.exit_code == 1
    assert "Authentication failed safely" in result.output
    assert cookie_header not in result.output
    assert "upstream reflected" not in result.output


def test_auth_fails_instead_of_using_getpass_echo_fallback(monkeypatch) -> None:
    authenticate_called = False

    def unsafe_prompt(_prompt: str) -> str:
        warnings.warn(
            "terminal cannot disable echo",
            cli.getpass.GetPassWarning,
            stacklevel=2,
        )
        return "session-cookie=must-not-be-read"

    async def fake_authenticate(_value: str) -> SimpleNamespace:
        nonlocal authenticate_called
        authenticate_called = True
        return SimpleNamespace(authenticated=True, auth_mode="cookie", account_count=1)

    monkeypatch.setattr(cli.getpass, "getpass", unsafe_prompt)
    monkeypatch.setattr(cli, "authenticate_cookie_header", fake_authenticate)

    result = runner.invoke(cli.app, ["auth"])

    assert result.exit_code == 1
    assert "requires a terminal that can disable input echo" in result.output
    assert "must-not-be-read" not in result.output
    assert authenticate_called is False


def test_auth_status_returns_only_safe_metadata(monkeypatch) -> None:
    monkeypatch.setattr(
        cli,
        "authentication_status",
        lambda: SimpleNamespace(
            authenticated=True,
            auth_mode="browser_cookie",
            session_version=1,
        ),
    )

    result = runner.invoke(cli.app, ["auth-status"])

    assert result.exit_code == 0
    assert "Stored session: yes (mode=browser_cookie, session_version=1)" in result.output
    assert "Live validity is checked on the next Monarch read." in result.output


def test_clear_auth_requires_confirmation(monkeypatch) -> None:
    constructor_calls = 0

    class FakeStore:
        def __init__(self) -> None:
            nonlocal constructor_calls
            constructor_calls += 1

        def delete_session(self) -> bool:
            raise AssertionError("delete_session must not run after rejection")

    monkeypatch.setattr(cli, "KeychainSessionStore", FakeStore)

    result = runner.invoke(cli.app, ["clear-auth"], input="n\n")

    assert result.exit_code == 0
    assert "No changes made." in result.output
    assert constructor_calls == 0


def test_sync_status_verifies_encrypted_database_before_reading(
    monkeypatch,
    tmp_path: Path,
) -> None:
    database_path = tmp_path / "money.db"
    database_path.touch()
    events: list[str] = []

    class FakeDatabase:
        def __init__(self, path: Path) -> None:
            assert path == database_path
            events.append("constructed")

        def initialize(self) -> None:
            events.append("initialized")

    class FakeRepository:
        def __init__(self, _database: FakeDatabase) -> None:
            assert events == ["constructed", "initialized"]
            events.append("repository")

        def latest_status(self) -> None:
            events.append("latest")
            return None

        def latest_successful_status(self) -> None:
            events.append("latest_successful")
            return None

    monkeypatch.setattr(cli, "_database_path", lambda: database_path)
    monkeypatch.setattr(cli, "EncryptedDatabase", FakeDatabase)
    monkeypatch.setattr(cli, "StorageRepository", FakeRepository)

    result = runner.invoke(cli.app, ["sync-status"])

    assert result.exit_code == 0
    assert result.output == "The encrypted database has no sync runs yet.\n"
    assert events == [
        "constructed",
        "initialized",
        "repository",
        "latest",
        "latest_successful",
    ]
