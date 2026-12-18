"""Local, user-owned account-scope overrides for deterministic reports."""

from __future__ import annotations

import json
import os
import stat
from dataclasses import dataclass
from pathlib import Path

from monarch_lens.analytics.repository import AnalyticsDataError

SCOPE_POLICY_VERSION = 1
MAX_SCOPE_POLICY_BYTES = 16_384
MAX_EXCLUDED_LABELS = 100
MAX_LABEL_LENGTH = 200


@dataclass(frozen=True, slots=True)
class ScopePolicy:
    """Private account-label exclusions chosen by the user."""

    excluded_account_labels: frozenset[str] = frozenset()
    investment_merchant_hints: frozenset[str] = frozenset()

    @property
    def has_overrides(self) -> bool:
        return bool(self.excluded_account_labels)

    def excludes(self, label: str) -> bool:
        return label.strip().casefold() in self.excluded_account_labels


def _normalized_labels(value: object) -> frozenset[str]:
    if not isinstance(value, list) or len(value) > MAX_EXCLUDED_LABELS:
        raise AnalyticsDataError("The local account-scope policy is invalid.")
    labels: set[str] = set()
    for item in value:
        if not isinstance(item, str):
            raise AnalyticsDataError("The local account-scope policy is invalid.")
        normalized = item.strip().casefold()
        if not normalized or len(normalized) > MAX_LABEL_LENGTH:
            raise AnalyticsDataError("The local account-scope policy is invalid.")
        labels.add(normalized)
    return frozenset(labels)


def load_scope_policy(path: Path) -> ScopePolicy:
    """Load a strict private policy; absent policy means no local overrides."""

    try:
        metadata = os.lstat(path)
    except FileNotFoundError:
        return ScopePolicy()
    except OSError:
        raise AnalyticsDataError("The local account-scope policy is unavailable.") from None
    if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
        raise AnalyticsDataError("The local account-scope policy is unsafe.")
    if metadata.st_size > MAX_SCOPE_POLICY_BYTES:
        raise AnalyticsDataError("The local account-scope policy is too large.")
    try:
        raw = path.read_text(encoding="utf-8")
        parsed: object = json.loads(raw)
    except (OSError, UnicodeError, json.JSONDecodeError, RecursionError):
        raise AnalyticsDataError("The local account-scope policy is invalid.") from None
    allowed_keys = {
        frozenset({"version", "exclude_account_labels"}),
        frozenset({"version", "exclude_account_labels", "investment_merchant_hints"}),
    }
    if not isinstance(parsed, dict) or frozenset(parsed) not in allowed_keys:
        raise AnalyticsDataError("The local account-scope policy is invalid.")
    if parsed["version"] != SCOPE_POLICY_VERSION:
        raise AnalyticsDataError("The local account-scope policy version is unsupported.")
    return ScopePolicy(
        excluded_account_labels=_normalized_labels(parsed["exclude_account_labels"]),
        investment_merchant_hints=_normalized_labels(parsed.get("investment_merchant_hints", [])),
    )
