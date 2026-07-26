"""Secret-safe errors raised by the bounded Monarch adapter."""

from __future__ import annotations


class MonarchAdapterError(RuntimeError):
    """Base error for the hardened adapter."""


class AdapterValidationError(MonarchAdapterError, ValueError):
    """A caller supplied an invalid bounded-read parameter."""


class AdapterTimeoutError(MonarchAdapterError, TimeoutError):
    """A bounded Monarch request exceeded its timeout."""


class AdapterUpstreamError(MonarchAdapterError):
    """Monarch or the community client failed without exposing raw details."""


class UpstreamSchemaError(MonarchAdapterError):
    """The upstream response no longer matches the vetted read contract."""


class PaginationInstabilityError(UpstreamSchemaError):
    """A retryable offset-page inconsistency was observed."""
