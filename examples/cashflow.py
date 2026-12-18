"""Run the local cash-flow calculation using only fictional, in-memory data."""

import json
from datetime import UTC, date, datetime
from decimal import Decimal

from monarch_lens.analytics.context import AnalysisContext
from monarch_lens.analytics.evidence import cashflow
from monarch_lens.analytics.policy import ScopePolicy
from monarch_lens.analytics.repository import AccountInput, AnalyticsSnapshot, TransactionInput
from monarch_lens.storage import SyncRunStatus


def demo_snapshot() -> AnalyticsSnapshot:
    start = date(2030, 4, 1)
    end = date(2030, 4, 30)
    timestamp = datetime(2030, 4, 30, 23, tzinfo=UTC)
    sync = SyncRunStatus(
        run_id="demo",
        kind="full",
        status="succeeded",
        range_start=start,
        range_end=end,
        snapshot_at=timestamp,
        started_at=timestamp,
        heartbeat_at=timestamp,
        finished_at=timestamp,
        failure_code=None,
        retry_of_run_id=None,
    )
    account = AccountInput(
        account_id="demo",
        label="Demo Checking",
        account_type="checking",
        is_asset=True,
        is_active=True,
        is_hidden=False,
        hide_transactions_from_reports=False,
        include_in_net_worth=True,
        include_balance_in_net_worth=True,
        balance=None,
    )
    rows = [
        (1, "Paycheck", "income", "4000"),
        (2, "Housing", "expense", "-1800"),
        (8, "Food", "expense", "-650"),
        (16, "Travel", "expense", "-600"),
        (20, "Travel", "expense", "50"),  # Refund, not income.
        (28, "Savings transfer", "transfer", "-500"),
    ]
    transactions = tuple(
        TransactionInput(
            transaction_id=f"demo-{day}",
            account_id=account.account_id,
            transaction_date=start.replace(day=day),
            amount=Decimal(amount),
            merchant=None,
            category=label,
            category_group=group,
            category_group_type=group,
            is_pending=False,
            is_recurring=False,
            is_split=False,
            hide_from_reports=False,
        )
        for day, label, group, amount in rows
    )
    return AnalyticsSnapshot(sync, start, end, (account,), transactions, ())


if __name__ == "__main__":
    context = AnalysisContext.build(demo_snapshot(), ScopePolicy())
    print(json.dumps(cashflow(context, None, None), indent=2, default=str))
