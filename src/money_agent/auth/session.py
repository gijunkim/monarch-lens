"""Versioned, secret-safe Monarch session representation."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Final

from money_agent.auth.errors import InvalidCookieHeaderError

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
    if any(ord(character) < 0x20 or ord(character) == 0x7F for character in cookie_header):
        raise InvalidCookieHeaderError("The browser Cookie header is invalid.")

    header_value = cookie_header.strip()
    prefix, separator, remainder = header_value.partition(":")
    if separator and prefix.strip().casefold() == "cookie":
        header_value = remainder.strip()

    cookies: dict[str, str] = {}
    for raw_pair in header_value.split(";"):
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
