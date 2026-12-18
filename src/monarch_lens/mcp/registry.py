"""Canonical Monarch Lens surface for STDIO and generated client configurations."""

from dataclasses import dataclass
from enum import StrEnum
from typing import Literal

from mcp.types import ToolAnnotations

from monarch_lens.monarch.adapter import MAX_ACCOUNTS, MAX_TRANSACTIONS


class Effect(StrEnum):
    LOCAL_READ = "local_read"
    MONARCH_READ = "monarch_read"
    LOCAL_WRITE = "local_write"


@dataclass(frozen=True, slots=True)
class ToolSpec:
    name: str
    description: str
    effect: Effect
    approval_mode: Literal["approve", "prompt"] = "approve"
    reads_monarch: bool = False

    @property
    def annotations(self) -> ToolAnnotations:
        return ToolAnnotations(
            readOnlyHint=self.effect != Effect.LOCAL_WRITE,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=self.effect == Effect.MONARCH_READ or self.reads_monarch,
        )


TOOLS = (
    ToolSpec(
        "monarch_check_auth",
        (
            "Check whether a well-formed Monarch session exists in macOS Keychain. "
            "This metadata-only check does not contact Monarch. A read verifies live validity. "
            "Never accepts or returns credentials."
        ),
        Effect.LOCAL_READ,
    ),
    ToolSpec(
        "monarch_get_status",
        "Return compact server mode, authentication state, and hard output limits.",
        Effect.LOCAL_READ,
    ),
    ToolSpec(
        "monarch_sync",
        (
            "Read bounded Monarch history and atomically publish it only to the local encrypted "
            "SQLCipher store. Monarch remains read-only. The operation is idempotent and may "
            "change local encrypted state."
        ),
        Effect.LOCAL_WRITE,
        approval_mode="prompt",
        reads_monarch=True,
    ),
    ToolSpec(
        "monarch_get_sync_status",
        (
            "Read payload-free sync freshness and reconciliation counts from encrypted "
            "SQLCipher store. Does not contact or modify Monarch."
        ),
        Effect.LOCAL_READ,
    ),
    ToolSpec(
        "monarch_get_baseline",
        (
            "Build a deterministic, local-only financial baseline from the latest successful "
            "encrypted sync. Returns a proposed account scope, cash-flow and net-worth metrics, "
            "monthly cash-flow inputs, and bounded diagnostic counts. Does not contact or change "
            "Monarch. Review the proposed account scope before relying on provisional metrics."
        ),
        Effect.LOCAL_READ,
    ),
    ToolSpec(
        "monarch_get_metric_details",
        (
            "Return one deterministic metric with its formula version, time period, proposed "
            "account-scope status, and data-quality warnings. Does not contact or modify Monarch."
        ),
        Effect.LOCAL_READ,
    ),
    ToolSpec(
        "monarch_get_investment_snapshot",
        (
            "Return a deterministic read-only snapshot of included investment-account balances, "
            "bounded normalized holdings, allocation and source-backed one-day performance when "
            "values are complete, and potential contribution candidates. It reads only the "
            "latest encrypted sync. Source identifiers are withheld and tax-lot analysis remains "
            "unavailable."
        ),
        Effect.LOCAL_READ,
    ),
    ToolSpec(
        "monarch_get_weekly_review",
        (
            "Build a bounded deterministic weekly review from the latest successful local sync. "
            "It summarizes recent cash flow, the current savings target, data-quality warnings, "
            "and at most three suggested review actions. It does not contact or modify Monarch."
        ),
        Effect.LOCAL_READ,
    ),
    ToolSpec(
        "monarch_get_monthly_close",
        (
            "Build a bounded deterministic prior-month close from the latest successful local "
            "sync. It summarizes recognized income and consumption, the savings rate, the current "
            "draft target, and at most three suggested review actions. It does not contact or "
            "modify Monarch."
        ),
        Effect.LOCAL_READ,
    ),
    ToolSpec(
        "monarch_prepare_budget_proposal",
        (
            "Build and persist a deterministic adaptive-budget and 90-day savings draft in the "
            "encrypted local proposal ledger. This changes only local SQLCipher state. It never "
            "writes to Monarch and never applies a budget."
        ),
        Effect.LOCAL_WRITE,
        approval_mode="prompt",
    ),
    ToolSpec(
        "monarch_list_proposals",
        (
            "List bounded local proposal records from the encrypted proposal ledger. It does "
            "not contact Monarch and does not apply any proposal."
        ),
        Effect.LOCAL_READ,
    ),
    ToolSpec(
        "monarch_get_proposal",
        (
            "Read one immutable local proposal by its opaque proposal ID. It does not contact "
            "Monarch and does not apply or change the proposal."
        ),
        Effect.LOCAL_READ,
    ),
    ToolSpec(
        "monarch_get_spending_details",
        (
            "Group net spending by category, merchant or configured brief bucket from encrypted "
            "source data. Results remain provisional until the proposed account scope is reviewed. "
            "Does not contact or modify Monarch."
        ),
        Effect.LOCAL_READ,
    ),
    ToolSpec(
        "monarch_get_subscription_review",
        (
            "Return bounded possible recurring charges derived from posted, native-recurring, "
            "local encrypted transactions. Review candidates before cancellation. "
            "Does not contact or modify Monarch."
        ),
        Effect.LOCAL_READ,
    ),
    ToolSpec(
        "monarch_get_accounts",
        (
            f"List sanitized Monarch accounts. Returns at most {MAX_ACCOUNTS} records and never "
            "returns credentials."
        ),
        Effect.MONARCH_READ,
    ),
    ToolSpec(
        "monarch_get_transactions",
        (
            "List sanitized Monarch transactions with optional search, offset and date range. "
            "Supply start_date and end_date together or omit both. "
            f"Returns up to {MAX_TRANSACTIONS} records."
        ),
        Effect.MONARCH_READ,
    ),
    ToolSpec(
        "monarch_search_transactions",
        "Search by labels, text, dates or flags. Local by default, live on request.",
        Effect.LOCAL_READ,
        reads_monarch=True,
    ),
    ToolSpec(
        "monarch_get_budgets",
        "Read bounded monthly Monarch budgets, actuals, remaining amounts and rollovers.",
        Effect.MONARCH_READ,
    ),
    ToolSpec(
        "monarch_get_cashflow",
        "Read net local cash flow by exact inclusive dates or months, or request the live summary.",
        Effect.LOCAL_READ,
        reads_monarch=True,
    ),
    ToolSpec(
        "monarch_get_net_worth_history",
        "Read the latest 366 daily Monarch aggregate balances and summarize the returned period.",
        Effect.MONARCH_READ,
    ),
    ToolSpec(
        "monarch_get_account_history",
        "Read up to 366 balances by exact unique account label or account ID.",
        Effect.MONARCH_READ,
    ),
    ToolSpec(
        "monarch_get_recurring",
        "Review local recurring charges and price changes or read live streams and occurrences.",
        Effect.LOCAL_READ,
        reads_monarch=True,
    ),
    ToolSpec(
        "monarch_get_tags",
        "List tag names and counts from the local snapshot or live Monarch.",
        Effect.LOCAL_READ,
        reads_monarch=True,
    ),
    ToolSpec(
        "monarch_get_diagnostics",
        "Inspect local evidence for duplicates, anomalies, expense offsets and unknown groups.",
        Effect.LOCAL_READ,
    ),
    ToolSpec(
        "monarch_get_brief",
        "Score local month-to-date spending, rent, reserves and renewals using the Brief policy.",
        Effect.LOCAL_READ,
    ),
    ToolSpec(
        "monarch_get_goals",
        "Review local goal funding, quotes and milestones without currency conversion.",
        Effect.LOCAL_READ,
    ),
    ToolSpec(
        "monarch_get_card_benefits",
        "Review posted local card activity separately from manual benefit attestations.",
        Effect.LOCAL_READ,
    ),
)
TOOL_REGISTRY = {spec.name: spec for spec in TOOLS}
