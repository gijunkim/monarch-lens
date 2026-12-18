"""Version-one policy contracts. No identifiers or executable expressions."""

from datetime import date
from decimal import Decimal
from typing import Annotated, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

Label = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True, min_length=1, max_length=200, pattern=r"^[^\x00-\x1f\x7f]+$"
    ),
]
Labels = Annotated[list[Label], Field(max_length=100)]
Amount = Annotated[Decimal, Field(ge=0, max_digits=16, decimal_places=2, allow_inf_nan=False)]
Day = Annotated[int, Field(ge=1, le=31)]


class Rule(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class Policy(Rule):
    version: Annotated[int, Field(ge=1, le=1)]


class Bucket(Rule):
    key: Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,47}$")]
    label: Label
    cap: Amount = Decimal(0)
    monarch: Labels


class EmergencyFund(Rule):
    account: Label
    floor: Amount
    target: Amount

    @model_validator(mode="after")
    def ordered(self) -> Self:
        if self.target < self.floor:
            raise ValueError("Target below floor.")
        return self


class Window(Rule):
    start_day: Day = 1
    end_day: Day = 31

    @model_validator(mode="after")
    def ordered(self) -> Self:
        if self.end_day < self.start_day:
            raise ValueError("Invalid window.")
        return self


class Reimbursement(Window):
    amount: Amount = Field(gt=0)
    keywords: Labels = Field(default_factory=lambda: ["Zelle", "Venmo"], min_length=1)


class Rent(Window):
    amount: Amount = Field(gt=0)
    merchant: Label
    category: Label
    reimbursement: Reimbursement | None = None


class Renewal(Rule):
    label: Label
    renewal_date: date
    decision_date: date | None = None
    amount: Amount | None = None


class BriefPolicy(Policy):
    policy_id: Label = "brief"
    plan: Amount
    categories: list[Bucket] = Field(min_length=1, max_length=50)
    one_offs: Bucket
    excluded: Labels = []
    excluded_accounts: Labels = []
    emergency_fund: EmergencyFund | None = None
    rent: Rent | None = None
    renewals: list[Renewal] = Field(default_factory=list, max_length=100)
    lookahead_days: int = Field(default=45, ge=1, le=366)

    @model_validator(mode="after")
    def unique_buckets(self) -> Self:
        buckets = [*self.categories, self.one_offs]
        names = [name.casefold() for b in buckets for name in b.monarch] + [
            name.casefold() for name in self.excluded
        ]
        if len({b.key for b in buckets}) != len(buckets) or len(set(names)) != len(names):
            raise ValueError("Ambiguous budget mapping.")
        return self

    def bucket(self, category: str | None, account: str) -> Bucket | None:
        name = (category or "Uncategorized").strip().casefold()
        if name in map(str.casefold, self.excluded) or account.casefold() in map(
            str.casefold, self.excluded_accounts
        ):
            return None
        return next(
            (b for b in self.categories if name in map(str.casefold, b.monarch)), self.one_offs
        )


class GoalItem(Rule):
    label: Label
    currency: Annotated[str, Field(pattern=r"^[A-Z]{3}$")]
    quote: Amount | None = None
    estimated: bool = False
    paid_usd: Amount = Decimal(0)
    due_date: date | None = None


class Goal(Rule):
    label: Label
    target_usd: Amount | None = None
    due_date: date | None = None
    start_date: date | None = None
    account: Label | None = None
    tags: Labels = []
    merchants: Labels = []
    items: list[GoalItem] = Field(default_factory=list, max_length=50)

    @model_validator(mode="after")
    def valid(self) -> Self:
        if self.start_date and self.due_date and self.start_date > self.due_date:
            raise ValueError("Invalid goal dates.")
        if (self.tags or self.merchants) and any(i.paid_usd for i in self.items):
            raise ValueError("Choose one payment source to avoid double counting.")
        return self


class GoalsPolicy(Policy):
    goals: list[Goal] = Field(min_length=1, max_length=50)


class Benefit(Rule):
    label: Label
    account: Label
    start_date: date
    end_date: date
    credit_keywords: Labels = []
    charge_keywords: Labels = []
    manual_attestation: Label | None = None

    @model_validator(mode="after")
    def valid(self) -> Self:
        if self.start_date > self.end_date or not (
            self.credit_keywords or self.charge_keywords or self.manual_attestation
        ):
            raise ValueError("Invalid benefit.")
        return self


class CardBenefitsPolicy(Policy):
    benefits: list[Benefit] = Field(min_length=1, max_length=50)
