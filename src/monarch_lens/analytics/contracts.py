"""Versioned definitions and limits for deterministic diagnostics."""

from __future__ import annotations

from decimal import Decimal

BASELINE_FORMULA_VERSION = "2026-12-18.1"
ACCOUNT_SCOPE_POLICY_VERSION = "2026-07-26.3"
MAX_BASELINE_MONTHS = 24
MAX_SPENDING_CATEGORIES = 25
MAX_SUBSCRIPTION_CANDIDATES = 50


# The values are deliberately narrow. A group type outside this mapping stays
# unclassified rather than becoming a guessed income, expense, or transfer.
INCOME_GROUP_TYPES = frozenset({"income"})
EXPENSE_GROUP_TYPES = frozenset({"expense", "expenses"})
TRANSFER_GROUP_TYPES = frozenset({"transfer", "transfers"})

# A metric is withheld when unresolved flows exceed five percent of recognized
# income plus nonnegative net consumption. Below that threshold the report remains provisional
# and exposes the excluded amount and count for user review.
MAX_UNRESOLVED_FLOW_SHARE = Decimal("0.05")


def normalize_group_type(value: str | None) -> str | None:
    """Return a strict normalized category-group type or ``None``."""

    if not isinstance(value, str):
        return None
    normalized = value.strip().casefold().replace("_", "-").replace(" ", "-")
    return normalized or None


def classify_group_type(value: str | None) -> str | None:
    """Map only known Monarch category group types to deterministic flows."""

    normalized = normalize_group_type(value)
    if normalized in INCOME_GROUP_TYPES:
        return "income"
    if normalized in EXPENSE_GROUP_TYPES:
        return "expense"
    if normalized in TRANSFER_GROUP_TYPES:
        return "transfer"
    return None
