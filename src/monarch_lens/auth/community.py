"""A community Monarch client with unsafe persistence disabled."""

from __future__ import annotations

import logging
import math
from collections.abc import Awaitable, Mapping
from typing import Any, NoReturn

from gql.transport.exceptions import TransportQueryError, TransportServerError
from monarchmoney import MonarchMoney  # type: ignore[import-untyped]
from monarchmoney.monarchmoney import RequireMFAException  # type: ignore[import-untyped]

from monarch_lens.auth.errors import AuthenticationError, AuthenticationRequiredError
from monarch_lens.auth.session import TokenSession

MAX_UPSTREAM_TIMEOUT_SECONDS = 60.0
_AUTHENTICATION_ERROR_CODES = frozenset(
    {
        "authentication_required",
        "invalid_session",
        "invalid_token",
        "not_authenticated",
        "unauthenticated",
    }
)


class UnsafeSessionPersistenceError(AuthenticationError):
    """File-backed community-client persistence is prohibited."""


def _harden_financial_logging() -> None:
    """Permanently discard gql logs that can contain raw financial responses."""

    parent = logging.getLogger("gql")
    parent.handlers.clear()
    parent.addHandler(logging.NullHandler())
    parent.propagate = False
    parent.setLevel(logging.CRITICAL + 1)

    # Existing child loggers may have their own level or handler. Normalize all
    # currently created gql loggers; children imported later inherit the parent.
    for name, candidate in logging.Logger.manager.loggerDict.items():
        if name.startswith("gql.") and isinstance(candidate, logging.Logger):
            candidate.handlers.clear()
            candidate.propagate = True
            candidate.setLevel(logging.CRITICAL + 1)


def _structured_authentication_code(value: object) -> bool:
    if not isinstance(value, Mapping):
        return False
    raw_code = value.get("code", value.get("error_code"))
    if isinstance(raw_code, str) and raw_code.casefold() in _AUTHENTICATION_ERROR_CODES:
        return True
    return _structured_authentication_code(value.get("extensions"))


def _is_authentication_failure(exc: Exception) -> bool:
    """Classify known transport auth failures without inspecting message text."""

    if isinstance(exc, TransportServerError):
        return exc.code in {401, 403}
    if isinstance(exc, TransportQueryError):
        if _structured_authentication_code(exc.extensions):
            return True
        return bool(
            isinstance(exc.errors, list)
            and any(_structured_authentication_code(error) for error in exc.errors)
        )
    return False


_harden_financial_logging()


class HardenedMonarchClient:
    """Narrow community-client wrapper with pickle persistence unavailable."""

    def __init__(self, *, timeout: int) -> None:
        _harden_financial_logging()
        self._client = MonarchMoney(timeout=timeout)

    def set_cookies(self, cookies: dict[str, str]) -> None:
        self._client.set_cookies(cookies)

    def set_token(self, token: str, device_uuid: str | None = None) -> None:
        # In 1.7.1 set_token alone does not authenticate GraphQL requests.
        self._client.set_token(token)
        self._client._headers["Authorization"] = f"Token {token}"
        if device_uuid:
            self._client._headers["Device-UUID"] = device_uuid

    async def login(self, email: str, password: str, code: str | None) -> TokenSession:
        try:
            await self._client.login(
                email=email, password=password, use_saved_session=False, save_session=False
            )
        except RequireMFAException:
            if not code:
                raise AuthenticationError("An MFA code is required.") from None
            await self._client.multi_factor_authenticate(email, password, code, trusted_device=True)
        return TokenSession(self._client.token, getattr(self._client, "device_uuid", None))

    async def _read[T](self, awaitable: Awaitable[T]) -> T:
        _harden_financial_logging()
        try:
            return await awaitable
        except Exception as exc:
            if _is_authentication_failure(exc):
                raise AuthenticationRequiredError(
                    "The stored Monarch session is no longer accepted."
                ) from None
            raise

    async def get_accounts(self) -> dict[str, Any]:
        return await self._read(self._client.get_accounts())

    async def get_transaction_categories(self) -> dict[str, Any]:
        return await self._read(self._client.get_transaction_categories())

    async def get_account_holdings(self, account_id: str) -> dict[str, Any]:
        return await self._read(self._client.get_account_holdings(account_id))

    async def get_transactions(
        self,
        limit: int = 100,
        offset: int | None = 0,
        start_date: str | None = None,
        end_date: str | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        return await self._read(
            self._client.get_transactions(
                limit=limit,
                offset=offset,
                start_date=start_date,
                end_date=end_date,
                **kwargs,
            )
        )

    async def get_recurring_transactions(
        self, *, start_date: str | None, end_date: str | None
    ) -> dict[str, Any]:
        return await self._read(
            self._client.get_recurring_transactions(start_date=start_date, end_date=end_date)
        )

    async def get_aggregate_snapshots(
        self, *, start_date: str | None, end_date: str | None
    ) -> dict[str, Any]:
        return await self._read(
            self._client.get_aggregate_snapshots(start_date=start_date, end_date=end_date)
        )

    async def get_cashflow_summary(
        self, *, start_date: str | None, end_date: str | None
    ) -> dict[str, Any]:
        return await self._read(
            self._client.get_cashflow_summary(start_date=start_date, end_date=end_date)
        )

    async def get_budgets(self, *, start_date: str | None, end_date: str | None) -> dict[str, Any]:
        return await self._read(self._client.get_budgets(start_date=start_date, end_date=end_date))

    async def get_recurring_transaction_streams(
        self,
    ) -> dict[str, Any]:
        return await self._read(self._client.get_recurring_transaction_streams())

    async def get_transaction_tags(
        self,
    ) -> dict[str, Any]:
        return await self._read(self._client.get_transaction_tags())

    async def get_account_history(self, account_id: str) -> dict[str, Any]:
        # The pinned implementation unwraps snapshots despite its dict annotation.
        raw: object = await self._read(self._client.get_account_history(account_id=account_id))
        if isinstance(raw, dict):
            return raw
        return {"snapshots": raw}

    def save_session(self, filename: str | None = None) -> NoReturn:
        del filename
        raise UnsafeSessionPersistenceError(
            "Community-client file session persistence is disabled."
        )

    def load_session(self, filename: str | None = None) -> NoReturn:
        del filename
        raise UnsafeSessionPersistenceError(
            "Community-client file session persistence is disabled."
        )


def validate_timeout(timeout_seconds: float) -> float:
    """Validate a finite, deliberately bounded upstream timeout."""

    if (
        isinstance(timeout_seconds, bool)
        or not isinstance(timeout_seconds, (int, float))
        or not math.isfinite(timeout_seconds)
        or timeout_seconds <= 0
        or timeout_seconds > MAX_UPSTREAM_TIMEOUT_SECONDS
    ):
        raise ValueError(
            f"timeout_seconds must be greater than zero and at most "
            f"{MAX_UPSTREAM_TIMEOUT_SECONDS:g}."
        )
    return float(timeout_seconds)


def create_hardened_community_client(*, timeout_seconds: float) -> HardenedMonarchClient:
    """Construct the pinned community client without loading any session file."""

    validated = validate_timeout(timeout_seconds)
    return HardenedMonarchClient(timeout=max(1, math.ceil(validated)))
