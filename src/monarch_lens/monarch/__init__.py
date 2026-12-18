"""Hardened, bounded Monarch Money read adapter."""

from monarch_lens.auth.errors import (
    AuthenticationRequiredError,
    KeychainUnavailableError,
)
from monarch_lens.auth.status import AuthStatus, authentication_status
from monarch_lens.monarch.adapter import (
    AccountRecord,
    AccountResult,
    MonarchReadAdapter,
    TransactionRecord,
    TransactionResult,
)
from monarch_lens.monarch.client import (
    build_authenticated_client,
    create_authenticated_adapter,
)
from monarch_lens.monarch.errors import (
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
