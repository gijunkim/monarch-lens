"""Versioned, secret-safe Monarch session representation."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Final

from monarch_lens.auth.errors import InvalidCookieHeaderError

SESSION_VERSION: Final = 1
AUTH_MODE_COOKIE: Final = "cookie"
REQUIRED_COOKIES: Final = frozenset({"session_id", "csrftoken"})
MAX_COOKIE_COUNT: Final = 100
MAX_COOKIE_NAME_LENGTH: Final = 256
MAX_COOKIE_VALUE_LENGTH: Final = 16_384
MAX_SESSION_JSON_LENGTH: Final = 128 * 1024

_COOKIE_NAME_RE = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+\Z")


def _validated_cookies(cookies: Mapping[str, str]) -> dict[str, str]:
    if not isinstance(cookies, Mapping) or not cookies or len(cookies) > MAX_COOKIE_COUNT:
        raise ValueError("Invalid cookie session.")

    validated: dict[str, str] = {}
    for name, value in cookies.items():
        if (
            not isinstance(name, str)
            or not name
            or len(name) > MAX_COOKIE_NAME_LENGTH
            or _COOKIE_NAME_RE.fullmatch(name) is None
            or not isinstance(value, str)
            or len(value) > MAX_COOKIE_VALUE_LENGTH
            or any(ord(character) < 0x20 or ord(character) == 0x7F for character in value)
        ):
            raise ValueError("Invalid cookie session.")
        validated[name] = value

    if any(not validated.get(required) for required in REQUIRED_COOKIES):
        raise ValueError("Invalid cookie session.")
    return validated


@dataclass(frozen=True, slots=True, repr=False)
class CookieSession:
    """Cookie-auth session serialized only into macOS Keychain.

    The custom representation never includes cookie names or values. The mapping
    is copied and made read-only so callers cannot mutate a validated session.
    """

    cookies: Mapping[str, str] = field(repr=False)
    version: int = SESSION_VERSION
    auth_mode: str = AUTH_MODE_COOKIE

    def __post_init__(self) -> None:
        if self.version != SESSION_VERSION or self.auth_mode != AUTH_MODE_COOKIE:
            raise ValueError("Unsupported Monarch session format.")
        object.__setattr__(
            self,
            "cookies",
            MappingProxyType(_validated_cookies(self.cookies)),
        )

    def __repr__(self) -> str:
        return (
            f"CookieSession(version={self.version}, auth_mode={self.auth_mode!r}, "
            "cookies=<redacted>)"
        )

    def to_storage_json(self) -> str:
        """Encode the session for the Keychain value.

        This is intentionally not named ``model_dump`` or exposed through a
        generic serializer: credential material should cross only this narrow
        storage boundary.
        """

        return json.dumps(
            {
                "version": self.version,
                "auth_mode": self.auth_mode,
                "cookies": dict(self.cookies),
            },
            sort_keys=True,
            separators=(",", ":"),
        )

    @classmethod
    def from_storage_json(cls, raw: str) -> CookieSession:
        """Decode and validate a current-version Keychain entry."""

        if not isinstance(raw, str) or not raw or len(raw) > MAX_SESSION_JSON_LENGTH:
            raise ValueError("Invalid stored Monarch session.")
        try:
            parsed = json.loads(raw)
        except (json.JSONDecodeError, RecursionError):
            raise ValueError("Invalid stored Monarch session.") from None

        if not isinstance(parsed, dict) or set(parsed) != {
            "version",
            "auth_mode",
            "cookies",
        }:
            raise ValueError("Invalid stored Monarch session.")
        if parsed["version"] != SESSION_VERSION or parsed["auth_mode"] != AUTH_MODE_COOKIE:
            raise ValueError("Unsupported stored Monarch session version.")
        cookies = parsed["cookies"]
        if not isinstance(cookies, dict):
            raise ValueError("Invalid stored Monarch session.")
        if not all(
            isinstance(key, str) and isinstance(value, str) for key, value in cookies.items()
        ):
            raise ValueError("Invalid stored Monarch session.")
        return cls(cookies=cookies)


def parse_cookie_header(cookie_header: str) -> dict[str, str]:
    """Parse a browser request ``Cookie`` header without decoding or logging it.

    Values are split only on the first equals sign, so base64-style values are
    preserved. Ambiguous duplicates and control characters fail closed.
    """

    if not isinstance(cookie_header, str):
        raise InvalidCookieHeaderError("The browser Cookie header is invalid.")
    if not cookie_header or len(cookie_header) > MAX_SESSION_JSON_LENGTH:
        raise InvalidCookieHeaderError("The browser Cookie header is invalid.")
    header_value = cookie_header.strip()
    if any(ord(character) < 0x20 or ord(character) == 0x7F for character in header_value):
        raise InvalidCookieHeaderError("The browser Cookie header is invalid.")

    prefix, separator, remainder = header_value.partition(":")
    if separator and prefix.strip().casefold() == "cookie":
        header_value = remainder.strip()

    cookies: dict[str, str] = {}
    for raw_pair in header_value.removesuffix(";").split(";"):
        pair = raw_pair.strip()
        if not pair or "=" not in pair:
            raise InvalidCookieHeaderError("The browser Cookie header is invalid.")
        name, value = pair.split("=", 1)
        name = name.strip()
        value = value.strip()
        if (
            not name
            or len(name) > MAX_COOKIE_NAME_LENGTH
            or _COOKIE_NAME_RE.fullmatch(name) is None
            or len(value) > MAX_COOKIE_VALUE_LENGTH
            or name in cookies
        ):
            raise InvalidCookieHeaderError("The browser Cookie header is invalid.")
        cookies[name] = value

    try:
        return _validated_cookies(cookies)
    except ValueError:
        raise InvalidCookieHeaderError(
            "The browser Cookie header is missing required authentication cookies."
        ) from None


@dataclass(frozen=True, slots=True)
class TokenSession:
    token: str = field(repr=False)
    device_uuid: str | None = field(default=None, repr=False)
    version: int = field(default=SESSION_VERSION, init=False)
    auth_mode: str = field(default="token", init=False)

    def __post_init__(self) -> None:
        for value in (self.token,) if self.device_uuid is None else (self.token, self.device_uuid):
            if not isinstance(value, str) or not re.fullmatch(r"[!-~]{1,16384}", value):
                raise ValueError("Invalid token session.")

    def to_storage_json(self) -> str:
        record = {"version": self.version, "auth_mode": self.auth_mode, "token": self.token}
        if self.device_uuid is not None:
            record["device_uuid"] = self.device_uuid
        return json.dumps(record, sort_keys=True, separators=(",", ":"))

    @classmethod
    def from_storage_json(cls, raw: str) -> TokenSession:
        session = decode_session(raw)
        if not isinstance(session, cls):
            raise ValueError("Expected a token session.")
        return session


type Session = CookieSession | TokenSession


def decode_session(raw: str) -> Session:
    if not isinstance(raw, str) or len(raw) > MAX_SESSION_JSON_LENGTH:
        raise ValueError("Invalid stored session.")
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        raise ValueError("Invalid stored session.") from None
    if (
        not isinstance(data, dict)
        or type(data.get("version")) is not int
        or data["version"] != SESSION_VERSION
    ):
        raise ValueError("Invalid stored session.")
    if data.get("auth_mode") == "cookie":
        return CookieSession.from_storage_json(raw)
    if (
        data.get("auth_mode") != "token"
        or "token" not in data
        or data.keys() - {"version", "auth_mode", "token", "device_uuid"}
    ):
        raise ValueError("Invalid stored session.")
    return TokenSession(data["token"], data.get("device_uuid"))
