"""Compact, bounded review-report contracts."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Literal

from monarch_lens.analytics.models import DataQualityWarning, ScopeAccount


@dataclass(frozen=True, slots=True)
class ReviewObservation:
    code: str
    label: str
    value: str | None
    status: Literal["available", "provisional", "unknown"]
    detail: str

    def to_payload(self) -> dict[str, object]:
        return {
            "code": self.code,
            "label": self.label,
            "value": self.value,
            "status": self.status,
            "detail": self.detail,
        }


@dataclass(frozen=True, slots=True)
class ReviewAction:
    code: str
    title: str
    rationale: str
    expected_effect: str

    def to_payload(self) -> dict[str, object]:
        return {
            "code": self.code,
            "title": self.title,
            "rationale": self.rationale,
            "expected_effect": self.expected_effect,
        }


@dataclass(frozen=True, slots=True)
class ReviewReport:
    review_type: Literal["weekly", "monthly_close"]
    as_of: datetime
    range_start: date
    range_end: date
    formula_version: str
    account_scope_policy_version: str
    scope_review_required: bool
    scope_overrides_active: bool
    account_scope: tuple[ScopeAccount, ...]
    status: Literal["provisional", "unknown"]
    reason_code: str
    observations: tuple[ReviewObservation, ...]
    actions: tuple[ReviewAction, ...]
    data_quality: tuple[DataQualityWarning, ...]

    def to_payload(self) -> dict[str, object]:
        return {
            "review_type": self.review_type,
            "as_of": self.as_of.isoformat(),
            "period": {
                "start_date": self.range_start.isoformat(),
                "end_date": self.range_end.isoformat(),
            },
            "formula_version": self.formula_version,
            "account_scope_policy_version": self.account_scope_policy_version,
            "scope_review_required": self.scope_review_required,
            "scope_overrides_active": self.scope_overrides_active,
            "account_scope": [item.to_payload() for item in self.account_scope],
            "status": self.status,
            "reason_code": self.reason_code,
            "observations": [item.to_payload() for item in self.observations],
            "actions": [item.to_payload() for item in self.actions],
            "data_quality": [item.to_payload() for item in self.data_quality],
        }
