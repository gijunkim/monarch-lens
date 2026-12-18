import json
import warnings
from unittest.mock import AsyncMock, Mock

import pytest
from monarchmoney import MonarchMoney
from monarchmoney.monarchmoney import RequireMFAException
from typer.testing import CliRunner

from monarch_lens import cli
from monarch_lens.auth import KeychainSessionStore, TokenSession, authentication_status
from monarch_lens.auth.keychain import KEYCHAIN_SERVICE, KEYCHAIN_USERNAME
from monarch_lens.auth.session import decode_session
from monarch_lens.monarch.client import build_authenticated_client
from tests.unit.test_keychain import fake_keyring as fake_keyring


@pytest.mark.parametrize("challenge", [True, False])
def test_terminal_login_probe_restore_and_no_pickle(monkeypatch, fake_keyring, challenge, caplog):
    events = []
    email = "demo@example.invalid"
    password = "synthetic-password"
    code = "synthetic-code"
    token = "demo-session-material"
    device = "demo-device"
    prompts = iter([email, password, code if challenge else ""])
    monkeypatch.setattr(cli.getpass, "getpass", lambda _: next(prompts))

    async def login(self, **options):
        assert options == dict(
            email=email, password=password, use_saved_session=False, save_session=False
        )
        events.append("login")
        if challenge:
            raise RequireMFAException()
        self.set_token(token)

    async def mfa(self, user, passwd, otp, *, trusted_device):
        assert (user, passwd, otp, trusted_device) == (email, password, code, True)
        events.append("mfa")
        self.set_token(token)
        self.device_uuid = device

    async def probe(self):
        assert self.token == token
        assert (KEYCHAIN_SERVICE, KEYCHAIN_USERNAME) not in fake_keyring.values
        events.append("probe")
        return {"accounts": [{}]}

    for name, fn in [("login", login), ("multi_factor_authenticate", mfa), ("get_accounts", probe)]:
        monkeypatch.setattr(MonarchMoney, name, fn)
    for name in ("load_session", "save_session"):
        monkeypatch.setattr(MonarchMoney, name, lambda *a, **kw: pytest.fail("pickle"))
    result = CliRunner().invoke(cli.app, ["auth", "--login"])
    assert result.exit_code == 0
    assert events == (["login", "mfa", "probe"] if challenge else ["login", "probe"])
    store = KeychainSessionStore()
    session = store.load_session()
    assert session == TokenSession(token, device if challenge else None)
    stored = json.loads(fake_keyring.values[KEYCHAIN_SERVICE, KEYCHAIN_USERNAME])
    assert set(stored) == (
        {"version", "auth_mode", "token", "device_uuid"}
        if challenge
        else {"version", "auth_mode", "token"}
    )
    assert authentication_status(store=store).auth_mode == "token"
    client = build_authenticated_client(store=store)
    assert client._client.token == token
    assert client._client._headers["Authorization"] == "Token " + token
    for value in (email, password, code, token, device):
        assert value not in result.output + repr(session) + caplog.text


@pytest.mark.parametrize("step", ["login", "probe", "mfa"])
def test_login_errors_never_reveal_or_store(monkeypatch, fake_keyring, step, caplog):
    secret = "reflected-login-value"
    monkeypatch.setattr(cli.getpass, "getpass", lambda _: secret)

    async def login(self, **kwargs):
        if step == "login":
            raise RuntimeError(secret)
        if step == "mfa":
            raise RequireMFAException(secret)
        self.set_token(secret)

    monkeypatch.setattr(MonarchMoney, "login", login)
    for name in ("multi_factor_authenticate", "get_accounts"):
        monkeypatch.setattr(MonarchMoney, name, AsyncMock(side_effect=RuntimeError(secret)))
    result = CliRunner().invoke(cli.app, ["auth", "--login"])
    assert result.exit_code == 1
    assert not fake_keyring.values
    assert secret not in result.output + caplog.text


@pytest.mark.parametrize("position", [1, 2, 3])
def test_login_refuses_echo(monkeypatch, position):
    prompts = []

    def hidden(message):
        prompts.append(message)
        if len(prompts) == position:
            warnings.warn("unsafe", cli.getpass.GetPassWarning, stacklevel=2)
        return "demo"

    monkeypatch.setattr(cli.getpass, "getpass", hidden)
    login = Mock()
    monkeypatch.setattr(cli, "authenticate_login", login)
    result = CliRunner().invoke(cli.app, ["auth", "--login"])
    assert result.exit_code == 1 and "disable input echo" in result.output
    login.assert_not_called()


@pytest.mark.parametrize(
    "fields",
    [
        {"version": True},
        {"version": 2},
        {"token": ""},
        {"token": "line\nbreak"},
        {"auth_mode": "x"},
        {"device_uuid": False},
        {"extra": 1},
    ],
)
def test_malformed_token_storage_fails_closed(fields):
    raw = json.dumps({"version": 1, "auth_mode": "token", "token": "synthetic", **fields})
    with pytest.raises(ValueError):
        decode_session(raw)


def test_token_storage_does_not_open_files_or_pickle(fake_keyring, monkeypatch):
    import builtins
    import pickle

    def forbidden(*args, **kwargs):
        pytest.fail("unexpected filesystem persistence")

    store = KeychainSessionStore()
    monkeypatch.setattr(builtins, "open", forbidden)
    monkeypatch.setattr(pickle, "load", forbidden)
    monkeypatch.setattr(pickle, "dump", forbidden)
    session = TokenSession("demo-placeholder")
    store.save_session(session)
    assert store.load_session() == session
