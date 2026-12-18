from __future__ import annotations

import warnings
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from typer.testing import CliRunner

from monarch_lens import cli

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


@pytest.fixture
def cookie_auth(monkeypatch):
    authenticate = AsyncMock(
        return_value=SimpleNamespace(authenticated=True, auth_mode="cookie", account_count=1)
    )
    monkeypatch.setattr(cli, "authenticate_cookie_header", authenticate)
    monkeypatch.setattr(cli.getpass, "getpass", lambda _: pytest.fail("Unexpected prompt"))
    return authenticate


@pytest.mark.parametrize("failure", [None, "read", "empty", "auth", "clear"])
def test_clipboard_always_attempts_cleanup(monkeypatch, cookie_auth, failure) -> None:
    header = "session_id=" + "x" * 2048 + "; csrftoken=synthetic-secret;\r\n"
    read = SimpleNamespace(stdout="  \n" if failure == "empty" else header)
    if failure == "auth":
        cookie_auth.side_effect = RuntimeError(header)
    run = Mock(
        side_effect=[
            FileNotFoundError(header) if failure == "read" else read,
            OSError(header) if failure == "clear" else None,
        ]
    )
    monkeypatch.setattr(cli, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(cli.subprocess, "run", run)

    result = runner.invoke(cli.app, ["auth", "-c" if failure else "--clipboard"])

    assert result.exit_code == (1 if failure in {"read", "empty", "auth"} else 0)
    paste, clear = run.call_args_list
    assert paste.args == (["/usr/bin/pbpaste"],)
    assert clear.args == (["/usr/bin/pbcopy"],)
    assert clear.kwargs["input"] == b""
    assert paste.kwargs["check"] and clear.kwargs["check"]
    if failure in {"read", "empty"}:
        cookie_auth.assert_not_awaited()
    else:
        cookie_auth.assert_awaited_once_with(header)
    assert ("could not clear" if failure == "clear" else "Clipboard cleared.") in result.output
    assert "synthetic-secret" not in result.output


@pytest.mark.parametrize(
    "options", [["--login", "--clipboard"], ["--stdin", "--login"], ["--stdin", "-c"]]
)
def test_auth_rejects_conflicts_before_reading(monkeypatch, cookie_auth, options) -> None:
    run = Mock()
    monkeypatch.setattr(cli.subprocess, "run", run)
    result = runner.invoke(cli.app, ["auth", *options])
    assert result.exit_code == 1
    assert "Use only one" in result.output
    run.assert_not_called()
    cookie_auth.assert_not_awaited()


def test_clipboard_requires_macos(monkeypatch, cookie_auth) -> None:
    monkeypatch.setattr(cli, "sys", SimpleNamespace(platform="linux"))
    run = Mock()
    monkeypatch.setattr(cli.subprocess, "run", run)
    result = runner.invoke(cli.app, ["auth", "--clipboard"])
    assert result.exit_code == 1
    assert "requires macOS" in result.output
    run.assert_not_called()
    cookie_auth.assert_not_awaited()


@pytest.mark.parametrize("mode", ["pipe", "tty", "oversized", "empty"])
def test_auth_stdin_is_bounded_and_never_reads_a_terminal(monkeypatch, cookie_auth, mode) -> None:
    stream = Mock()
    stream.isatty.return_value = mode == "tty"
    header = "session_id=synthetic-secret; csrftoken=b;\n"
    if mode == "oversized":
        header = header.ljust(cli.MAX_SESSION_JSON_LENGTH + 1)
    stream.read.return_value = "" if mode == "empty" else header
    monkeypatch.setattr(cli, "sys", SimpleNamespace(stdin=stream))

    result = runner.invoke(cli.app, ["auth", "--stdin"])

    assert result.exit_code == (0 if mode == "pipe" else 1)
    assert "synthetic-secret" not in result.output
    if mode == "tty":
        stream.read.assert_not_called()
    else:
        stream.read.assert_called_once_with(cli.MAX_SESSION_JSON_LENGTH + 1)
    if mode == "pipe":
        cookie_auth.assert_awaited_once_with(header)
    else:
        cookie_auth.assert_not_awaited()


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
