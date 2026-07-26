"""Hardened, bounded Monarch Money read adapter."""

from money_agent.auth.errors import (
    AuthenticationRequiredError,
    KeychainUnavailableError,
)
from money_agent.auth.status import AuthStatus, authentication_status
from money_agent.monarch.adapter import (
    AccountRecord,
    AccountResult,
    MonarchReadAdapter,
    TransactionRecord,
    TransactionResult,
)
from money_agent.monarch.client import (
    build_authenticated_client,
    create_authenticated_adapter,
)
from money_agent.monarch.errors import (
    AdapterTimeoutError,
    AdapterUpstreamError,
    AdapterValidationError,
    MonarchAdapterError,
    PaginationInstabilityError,
    UpstreamSchemaError,
)

__all__ = [
    "AccountRecord",
    "AccountResult",
    "AdapterTimeoutError",
    "AdapterUpstreamError",
    "AdapterValidationError",
    "AuthStatus",
    "AuthenticationRequiredError",
    "KeychainUnavailableError",
    "MonarchAdapterError",
    "MonarchReadAdapter",
    "PaginationInstabilityError",
    "TransactionRecord",
    "TransactionResult",
    "UpstreamSchemaError",
    "authentication_status",
    "build_authenticated_client",
    "create_authenticated_adapter",
]
