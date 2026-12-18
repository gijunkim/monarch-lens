"""Common normalization and bounded request handling for both Monarch readers."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Mapping
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any, TypedDict

from monarch_lens.auth.community import validate_timeout
from monarch_lens.auth.errors import AuthenticationRequiredError
from monarch_lens.monarch.errors import (
    AdapterTimeoutError,
    AdapterUpstreamError,
    AdapterValidationError,
    UpstreamSchemaError,
)

INVESTMENT_ACCOUNT_TYPES = frozenset({"investment", "investments", "brokerage", "retirement"})


def is_investment_account(*names: str | None) -> bool:
    return any(
        name is not None and name.strip().casefold() in INVESTMENT_ACCOUNT_TYPES for name in names
    )


MAX_TEXT_LENGTH = 512
_ISO_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}\Z")
_LONG_NUMBER_RE = re.compile(r"(?<!\d)(?:\d[ -]?){7,}\d(?!\d)")


def _redact_long_number(match: re.Match[str]) -> str:
    digits = "".join(character for character in match.group(0) if character.isdigit())
    return f"••••{digits[-4:]}"


def safe_text(value: object, *, required: bool = False) -> str | None:
    if value is None and not required:
        return None
    if not isinstance(value, str):
        raise UpstreamSchemaError("Monarch returned an invalid text field.")
    text = "".join(
        character
        for character in value.strip()
        if ord(character) >= 0x20 and ord(character) != 0x7F
    )
    text = _LONG_NUMBER_RE.sub(_redact_long_number, text)
    if not text and required:
        raise UpstreamSchemaError("Monarch returned an empty required text field.")
    if len(text) > MAX_TEXT_LENGTH:
        return f"{text[:MAX_TEXT_LENGTH]}…"
    return text or None


def required_id(value: object) -> str:
    if not isinstance(value, str) or not value or len(value) > MAX_TEXT_LENGTH:
        raise UpstreamSchemaError("Monarch returned an invalid required identifier.")
    if any(ord(character) < 0x20 or ord(character) == 0x7F for character in value):
        raise UpstreamSchemaError("Monarch returned an invalid required identifier.")
    return value


def optional_id(value: object) -> str | None:
    if value is None:
        return None
    return required_id(value)


def nested_value(value: object, *keys: str) -> object:
    if not isinstance(value, Mapping):
        return None
    for key in keys:
        candidate = value.get(key)
        if candidate is not None:
            return candidate
    return None


def money(value: object, *, required: bool) -> str | None:
    if value is None and not required:
        return None
    if value is None or isinstance(value, bool):
        raise UpstreamSchemaError("Monarch returned an invalid monetary amount.")
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise UpstreamSchemaError("Monarch returned an invalid monetary amount.") from None
    if not amount.is_finite():
        raise UpstreamSchemaError("Monarch returned an invalid monetary amount.")
    return format(amount, "f")


def calendar_date(value: str | None, *, field_name: str) -> date | None:
    if value is None:
        return None
    if not isinstance(value, str) or _ISO_DATE_RE.fullmatch(value) is None:
        raise AdapterValidationError(f"{field_name} must be a valid YYYY-MM-DD date.")
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        raise AdapterValidationError(f"{field_name} must be a valid YYYY-MM-DD date.") from None
    if parsed.isoformat() != value:
        raise AdapterValidationError(f"{field_name} must be a valid YYYY-MM-DD date.")
    return parsed


def response_mapping(response: object, *, operation: str) -> Mapping[str, object]:
    if not isinstance(response, Mapping):
        raise UpstreamSchemaError(f"Monarch {operation} response is not an object.")
    return response


def response_list(value: object, *, operation: str) -> list[object]:
    if not isinstance(value, list):
        raise UpstreamSchemaError(f"Monarch {operation} response has no record list.")
    return value


def transaction_date(value: object) -> str:
    if isinstance(value, str):
        try:
            calendar_date(value, field_name="date")
            return value
        except AdapterValidationError:
            pass
    raise UpstreamSchemaError("Monarch returned an invalid transaction date.")


type Payload = dict[str, object]


class TransactionQuery(TypedDict):
    start_date: str | None
    end_date: str | None
    account: str | None
    category: str | None
    search: str | None
    tag: str | None
    is_pending: bool | None
    is_recurring: bool | None
    needs_review: bool | None
    limit: int
    offset: int


def date_range(start: str | None, end: str | None) -> tuple[date, date] | None:
    first = calendar_date(start, field_name="start_date")
    last = calendar_date(end, field_name="end_date")
    if first is None and last is None:
        return None
    if first is None or last is None:
        raise AdapterValidationError("start_date and end_date must be provided together.")
    if first > last:
        raise AdapterValidationError("Expected an ordered pair of dates.")
    return first, last


def page(items: list[Payload], limit: int = 100) -> Payload:
    return {
        "items": items[:limit],
        "count": min(limit, len(items)),
        "total_count": len(items),
        "truncated": len(items) > limit,
    }


def search_page(items: list[Payload], total: int | None, offset: int, limit: int) -> Payload:
    following = offset + len(items)
    truncated = following < total if total is not None else len(items) == limit
    return {
        "items": items,
        "count": len(items),
        "total_count": total,
        "next_offset": following if truncated and items else None,
        "truncated": truncated,
    }


class BoundedReader[Client]:
    def __init__(self, client: Client, *, timeout_seconds: float = 20.0) -> None:
        self._client = client
        self._timeout_seconds = validate_timeout(timeout_seconds)

    async def _request(self, awaitable: Awaitable[dict[str, Any]]) -> dict[str, Any]:
        try:
            return await asyncio.wait_for(awaitable, timeout=self._timeout_seconds)
        except AuthenticationRequiredError:
            raise
        except TimeoutError:
            raise AdapterTimeoutError(
                "Monarch did not respond within the configured timeout."
            ) from None
        except Exception:
            raise AdapterUpstreamError("The Monarch read request failed.") from None
