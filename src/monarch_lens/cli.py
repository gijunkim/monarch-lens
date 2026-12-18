"""Terminal-only administration for the Monarch Lens."""

from __future__ import annotations

import asyncio
import getpass
import json
import subprocess
import sys
import warnings
from pathlib import Path
from typing import NoReturn

import typer

from monarch_lens.app_context import AppContext
from monarch_lens.auth import (
    AuthenticationError,
    AuthenticationRequiredError,
    InvalidCookieHeaderError,
    KeychainSessionStore,
    KeychainUnavailableError,
    SessionStorageError,
    authenticate_cookie_header,
    authenticate_login,
    authentication_status,
)
from monarch_lens.auth.session import MAX_SESSION_JSON_LENGTH
from monarch_lens.client_config import ClientConfigError, configure_antigravity, configure_codex
from monarch_lens.storage import EncryptedDatabase, StorageRepository, SyncRunStatus
from monarch_lens.storage.errors import StorageError
from monarch_lens.storage.keychain import DEFAULT_DATABASE_RELATIVE_PATH
from monarch_lens.sync import HistoricalSyncConfig, HistoricalSyncError, synchronize_history

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="Administer the local, read-only Monarch connection and encrypted analytical store.",
)


def _fail(message: str) -> NoReturn:
    typer.echo(message, err=True)
    raise typer.Exit(code=1)


def _database_path() -> Path:
    return Path.cwd() / DEFAULT_DATABASE_RELATIVE_PATH


def _echo_sync_status(status: SyncRunStatus, *, label: str) -> None:
    typer.echo(
        f"{label}: status={status.status}, run_id={status.run_id}, "
        f"range={status.range_start.isoformat()}..{status.range_end.isoformat()}"
    )
    if status.finished_at is not None:
        typer.echo(f"Finished: {status.finished_at.isoformat()}")
    if status.failure_code is not None:
        typer.echo(f"Failure code: {status.failure_code}")
    for count in sorted(status.counts, key=lambda item: item.entity_kind):
        reported = "unknown" if count.reported_count is None else str(count.reported_count)
        typer.echo(
            f"{count.entity_kind}: reported={reported}, unique={count.unique_count}, "
            f"inserted={count.inserted_count}, updated={count.updated_count}, "
            f"unchanged={count.unchanged_count}, missing={count.missing_count}, "
            f"reconciled={'yes' if count.reconciled else 'no'}"
        )


def _read_clipboard() -> str:
    if sys.platform != "darwin":
        _fail("--clipboard requires macOS.")
    try:
        return subprocess.run(
            ["/usr/bin/pbpaste"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=True,
            timeout=5,
            encoding="utf-8",
        ).stdout
    except (OSError, subprocess.SubprocessError, UnicodeError):
        _fail("Could not read the macOS clipboard.")
    finally:
        try:
            subprocess.run(
                ["/usr/bin/pbcopy"],
                input=b"",
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=True,
                timeout=5,
            )
        except (OSError, subprocess.SubprocessError):
            typer.echo("Warning: could not clear the clipboard. Clear it manually now.", err=True)
        else:
            typer.echo("Clipboard cleared.")


def _read_cookie_header(clipboard: bool, stdin: bool) -> str:
    if clipboard:
        return _read_clipboard()
    if stdin:
        if sys.stdin.isatty():
            _fail("--stdin refuses terminal input. Use --clipboard or the hidden prompt.")
        return sys.stdin.read(MAX_SESSION_JSON_LENGTH + 1)
    return getpass.getpass(
        "Monarch Cookie header (hidden, use --clipboard if macOS truncates at 1,024 bytes): "
    )


@app.command()
def auth(
    login: bool = typer.Option(
        False, "--login", help="Use hidden email, password and optional MFA prompts."
    ),
    clipboard: bool = typer.Option(
        False, "--clipboard", "-c", help="Read the macOS clipboard and clear it after reading."
    ),
    stdin: bool = typer.Option(False, "--stdin", help="Read a Cookie header from non-TTY stdin."),
) -> None:
    """Verify a browser Cookie header or login and store only in macOS Keychain."""
    if sum((login, clipboard, stdin)) > 1:
        _fail("Use only one of --login, --clipboard or --stdin.")
    typer.echo("Input is hidden. Never paste credentials into chat, files or arguments.")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            if login:
                email = getpass.getpass("Monarch email (hidden): ")
                password = getpass.getpass("Password (hidden): ")
                code = getpass.getpass("MFA/TOTP code (hidden, optional): ").strip()
            else:
                cookie_header = _read_cookie_header(clipboard, stdin)
        if login:
            result = asyncio.run(authenticate_login(email, password, code or None))
        else:
            if len(cookie_header) > MAX_SESSION_JSON_LENGTH:
                _fail("Authentication failed: the Cookie header is too long.")
            if not cookie_header.strip():
                _fail("Authentication cancelled: no Cookie header was provided.")
            result = asyncio.run(authenticate_cookie_header(cookie_header))
    except typer.Exit:
        raise
    except getpass.GetPassWarning:
        _fail("Authentication requires a terminal that can disable input echo.")
    except (EOFError, KeyboardInterrupt):
        _fail("Authentication cancelled before any session was stored.")
    except InvalidCookieHeaderError:
        _fail("Authentication failed: the Cookie header is invalid or expired.")
    except KeychainUnavailableError:
        _fail("Authentication failed closed: macOS Keychain is unavailable.")
    except SessionStorageError:
        _fail("Authentication succeeded upstream but could not be stored safely in Keychain.")
    except AuthenticationError:
        _fail("Authentication failed: Monarch rejected the session.")
    except Exception:
        _fail("Authentication failed safely. No session was stored.")
    finally:
        # Python strings cannot be zeroed in place, but dropping this reference promptly
        # avoids retaining the secret beyond the authentication call.
        cookie_header = email = password = code = ""

    if not result.authenticated:
        _fail("Authentication failed safely. No session was stored.")

    typer.echo(
        f"Authenticated with {result.auth_mode}; verified read access to "
        f"{result.account_count} account(s)."
    )
    typer.echo("The session is stored only in macOS Keychain.")


@app.command("auth-status")
def auth_status() -> None:
    """Report safe session metadata without contacting Monarch."""
    try:
        status = authentication_status()
    except KeychainUnavailableError:
        _fail("Authentication status unavailable: macOS Keychain failed closed.")
    except SessionStorageError:
        _fail("Authentication status unavailable: Keychain could not be read safely.")
    except Exception:
        _fail("Authentication status unavailable.")

    if not status.authenticated:
        _fail("No stored session. Run `uv run monarch-lens auth` in this repository.")

    typer.echo(
        f"Stored session: yes (mode={status.auth_mode}, session_version={status.session_version})"
    )
    typer.echo("Live validity is checked on the next Monarch read.")


@app.command("clear-auth")
def clear_auth(
    yes: bool = typer.Option(
        False,
        "--yes",
        help="Delete the Keychain session without an interactive confirmation.",
    ),
) -> None:
    """Delete the local Monarch session from macOS Keychain."""
    if not yes and not typer.confirm("Delete the Monarch session from macOS Keychain?"):
        typer.echo("No changes made.")
        return

    try:
        deleted = KeychainSessionStore().delete_session()
    except KeychainUnavailableError:
        _fail("Session was not changed: macOS Keychain failed closed.")
    except SessionStorageError:
        _fail("Session was not changed: Keychain could not be updated safely.")
    except Exception:
        _fail("Session was not changed.")

    if deleted:
        typer.echo("Deleted the Monarch session from macOS Keychain.")
    else:
        typer.echo("No Monarch session was present in macOS Keychain.")


@app.command("configure-codex")
def configure_codex_command() -> None:
    """Generate the absolute project-scoped MCP config for this checkout."""
    try:
        config_path = configure_codex(Path.cwd())
    except ClientConfigError as exc:
        _fail(str(exc))
    typer.echo(f"Wrote generated Codex MCP config: {config_path}")


@app.command("configure-antigravity")
def configure_antigravity_command() -> None:
    """Generate the workspace Antigravity MCP configuration."""
    try:
        config_path = configure_antigravity(Path.cwd())
    except ClientConfigError as exc:
        _fail(str(exc))
    typer.echo(f"Wrote generated Antigravity MCP config: {config_path}")


@app.command("sync")
def sync_history(
    months: int = typer.Option(
        24,
        "--months",
        min=1,
        max=24,
        help="Calendar months to synchronize, including the current partial month.",
    ),
    clipboard: bool = typer.Option(
        False, "--clipboard", "-c", help="Read the macOS clipboard and clear it after reading."
    ),
    stdin: bool = typer.Option(False, "--stdin", help="Read a Cookie header from non-TTY stdin."),
) -> None:
    """Verify and atomically store bounded Monarch history in SQLCipher."""

    try:
        database = EncryptedDatabase(_database_path())
        database.initialize()
        repository = StorageRepository(database)

        from monarch_lens.monarch.client import create_authenticated_sync_adapter

        adapter = create_authenticated_sync_adapter()
        status = asyncio.run(
            synchronize_history(
                adapter=adapter,
                repository=repository,
                config=HistoricalSyncConfig(months=months),
            )
        )
    except AuthenticationRequiredError:
        _fail("Sync requires a current Monarch session. Run `uv run monarch-lens auth`.")
    except HistoricalSyncError as exc:
        if exc.failure_code == "authentication_required":
            _fail("Sync stopped: the Monarch session is no longer accepted. Re-authenticate.")
        if exc.failure_code == "reconciliation_failed":
            _fail("Sync stopped safely: Monarch source pages did not reconcile.")
        if exc.failure_code == "upstream_timeout":
            _fail("Sync stopped safely: Monarch did not respond within the timeout.")
        if exc.failure_code == "upstream_schema_changed":
            _fail("Sync stopped safely: Monarch returned an unsupported data shape.")
        if exc.failure_code == "storage_unavailable":
            _fail("Sync stopped safely: encrypted local storage is unavailable.")
        if exc.failure_code == "sync_already_running":
            _fail("Sync stopped safely: another local sync is already running.")
        if exc.failure_code == "sync_deadline_exceeded":
            _fail("Sync stopped safely after reaching its 30-minute deadline.")
        _fail("Sync stopped safely before publication.")
    except StorageError:
        _fail("Sync stopped safely: encrypted local storage is unavailable.")
    except Exception:
        _fail("Sync stopped safely before publication.")

    _echo_sync_status(status, label="Historical sync")
    typer.echo("Monarch remained read-only; only the local encrypted database changed.")


@app.command("sync-status")
def sync_status() -> None:
    """Show payload-free freshness and reconciliation status."""

    database_path = _database_path()
    if not database_path.exists():
        typer.echo("No encrypted sync database exists yet. Run `uv run monarch-lens sync`.")
        return

    try:
        database = EncryptedDatabase(database_path)
        database.initialize()
        repository = StorageRepository(database)
        latest = repository.latest_status()
        latest_successful = repository.latest_successful_status()
    except StorageError:
        _fail("Sync status is unavailable: encrypted local storage failed closed.")
    except Exception:
        _fail("Sync status is unavailable.")

    if latest is None:
        typer.echo("The encrypted database has no sync runs yet.")
        return
    _echo_sync_status(latest, label="Latest sync")
    if latest.status != "succeeded" and latest_successful is not None:
        _echo_sync_status(latest_successful, label="Last successful sync")


@app.command("brief-page-data")
def brief_page_data(
    month: str | None = None, policy: Path | None = None, pretty: bool = False
) -> None:
    """Print four local spending report declarations. Output contains private data."""
    try:
        page = AppContext(_database_path()).brief_page(month, policy)
        if page is None:
            _fail("No Brief policy configured.")
        blocks = (
            ("CFO", "Cfo", page.cfo),
            ("RENEWALS", "Renewals", page.renewals),
            ("TXNS", "Txns", page.txns),
            ("BRIEF", "Brief | null", page.brief),
        )
        lines = []
        for name, kind, value in blocks:
            data = json.dumps(value, allow_nan=False, separators=None if pretty else (",", ":"))
            lines.append(f"const {name}: {kind} = " + data.replace("<", "\\u003c") + ";")
        reconciled = page.reconciled()
    except typer.Exit:
        raise
    except Exception:
        _fail("Brief unavailable. Check month, policy and encrypted sync coverage.")
    typer.echo("\n".join(lines))
    if not reconciled:
        raise typer.Exit(code=3)


if __name__ == "__main__":
    app()
