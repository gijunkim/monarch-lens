"""Safe authentication status types."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass

from monarch_lens.auth.keychain import KeychainSessionStore


@dataclass(frozen=True, slots=True)
class AuthStatus(Mapping[str, object]):
    """Credential-free status usable as attributes or a read-only mapping."""

    authenticated: bool
    auth_mode: str | None
    session_version: int | None

    def __getitem__(self, key: str) -> object:
        if key == "authenticated":
            return self.authenticated
        if key == "auth_mode":
            return self.auth_mode
        if key == "session_version":
            return self.session_version
        raise KeyError(key)

    def __iter__(self) -> Iterator[str]:
        return iter(("authenticated", "auth_mode", "session_version"))

    def __len__(self) -> int:
        return 3


def authentication_status(*, store: KeychainSessionStore | None = None) -> AuthStatus:
    """Read non-secret session metadata without contacting Monarch."""

    session_store = store or KeychainSessionStore()
    session = session_store.load_session()
    if session is None:
        return AuthStatus(
            authenticated=False,
            auth_mode=None,
            session_version=None,
        )
    return AuthStatus(
        authenticated=True,
        auth_mode=session.auth_mode,
        session_version=session.version,
    )
