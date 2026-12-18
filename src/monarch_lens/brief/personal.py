"""Evidence-based goals and benefit reviews over a single successful snapshot."""

from decimal import ROUND_CEILING, Decimal

from monarch_lens.analytics.context import AnalysisContext
from monarch_lens.analytics.evidence import header
from monarch_lens.analytics.models import _money
from monarch_lens.analytics.policy import ScopePolicy
from monarch_lens.analytics.repository import AccountInput, AnalyticsSnapshot, TransactionInput
from monarch_lens.monarch.normalize import Payload
from monarch_lens.policies.models import CardBenefitsPolicy, Goal, GoalsPolicy


def resolve_account(snapshot: AnalyticsSnapshot, label: str) -> AccountInput | None:
    matches = [a for a in snapshot.accounts if a.label.casefold() == label.casefold()]
    return matches[0] if len(matches) == 1 else None


def matches(tx: TransactionInput, keywords: list[str]) -> bool:
    return any(
        key.casefold() in (text or "").casefold()
        for key in keywords
        for text in (tx.merchant, tx.statement_name)
    )


def _goal(context: AnalysisContext, goal: Goal) -> Payload:
    snapshot = context.snapshot
    today = snapshot.range_end
    account = resolve_account(snapshot, goal.account) if goal.account else None
    balance = account.balance if account and account.is_asset and account.is_active else None
    target = goal.target_usd
    if (
        target is None
        and goal.items
        and all(i.currency == "USD" and i.quote is not None for i in goal.items)
    ):
        target = sum((i.quote or Decimal(0) for i in goal.items), Decimal(0))
    tags = {t.casefold() for t in goal.tags}
    charges = [
        tx
        for tx in (item.source for item in context.classified if item.expense_key is not None)
        if (not goal.start_date or tx.transaction_date >= goal.start_date)
        and (tags.intersection(map(str.casefold, tx.tags)) or matches(tx, goal.merchants))
    ]
    paid = sum((i.paid_usd for i in goal.items), Decimal(0)) - sum(
        (tx.amount for tx in charges), Decimal(0)
    )
    covered = not (
        goal.start_date and goal.start_date < snapshot.range_start and (tags or goal.merchants)
    )
    known = target is not None and (not goal.account or balance is not None) and covered
    remaining = (
        max(Decimal(0), target - (balance or Decimal(0)) - paid)
        if known and target is not None
        else None
    )
    monthly = None
    if remaining is not None and goal.due_date and goal.due_date >= today:
        months = max(1, (goal.due_date.year - today.year) * 12 + goal.due_date.month - today.month)
        monthly = (remaining / months).quantize(Decimal("0.01"), rounding=ROUND_CEILING)
    status = (
        "known"
        if known
        else "partial"
        if target is not None
        or paid
        or balance is not None
        or any(i.quote is not None for i in goal.items)
        else "unknown"
    )
    return {
        "label": goal.label,
        "status": status,
        "target_usd": _money(target),
        "due_date": goal.due_date,
        "account": goal.account,
        "balance_usd": _money(balance),
        "paid_usd": _money(paid),
        "matched_transactions": len(charges),
        "coverage_complete": covered,
        "remaining_usd": _money(remaining),
        "required_monthly_usd": _money(monthly),
        "items": [item.model_dump(mode="json") for item in goal.items],
    }


def goals(snapshot: AnalyticsSnapshot, policy: GoalsPolicy) -> Payload:
    context = AnalysisContext.build(snapshot, ScopePolicy())
    return {**header(snapshot), "goals": [_goal(context, g) for g in policy.goals]}


def benefits(snapshot: AnalyticsSnapshot, policy: CardBenefitsPolicy) -> Payload:
    results = []
    for benefit in policy.benefits:
        account = resolve_account(snapshot, benefit.account)
        items = []
        credit = charge = Decimal(0)
        for tx in snapshot.transactions:
            if (
                not account
                or tx.account_id != account.account_id
                or tx.is_pending
                or not benefit.start_date <= tx.transaction_date <= benefit.end_date
            ):
                continue
            if tx.amount > 0 and matches(tx, benefit.credit_keywords):
                kind = "credit"
                credit += tx.amount
            elif tx.amount < 0 and matches(tx, benefit.charge_keywords):
                kind = "charge"
                charge -= tx.amount
            else:
                continue
            items.append(
                {
                    "kind": kind,
                    "date": tx.transaction_date,
                    "merchant": tx.merchant,
                    "amount": _money(tx.amount),
                }
            )
        results.append(
            {
                "label": benefit.label,
                "account": benefit.account,
                "account_resolved": account is not None,
                "start_date": benefit.start_date,
                "end_date": benefit.end_date,
                "coverage_complete": snapshot.range_start <= benefit.start_date
                and benefit.end_date <= snapshot.range_end
                and account is not None,
                "verified_from_transactions": {
                    "credits": _money(credit),
                    "charges": _money(charge),
                    "count": len(items),
                    "items": items[-25:],
                    "truncated": len(items) > 25,
                },
                "manual_attestation": benefit.manual_attestation,
            }
        )
    return {**header(snapshot), "benefits": results}
