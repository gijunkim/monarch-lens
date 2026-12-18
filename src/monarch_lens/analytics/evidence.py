"""Shared evidence for local drill-downs and baseline counts."""

from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal
from hashlib import sha256
from statistics import median

from monarch_lens.analytics.context import AnalysisContext, ClassifiedTransaction
from monarch_lens.analytics.models import _money
from monarch_lens.analytics.repository import AnalyticsSnapshot, TransactionInput
from monarch_lens.monarch.adapter import TransactionResult
from monarch_lens.monarch.normalize import Payload, date_range, page, search_page


def reference(identifier: str) -> str:
    return sha256(b"monarch-lens/transaction/v1\0" + identifier.encode()).hexdigest()[:32]


def contains(value: str | None, query: str | None) -> bool:
    return query is None or query.casefold() in (value or "").casefold()


def header(snapshot: AnalyticsSnapshot) -> Payload:
    sync = snapshot.sync_status
    return {
        "as_of": (sync.finished_at or sync.snapshot_at).isoformat(),
        "range_start": snapshot.range_start,
        "range_end": snapshot.range_end,
        "latest_failed": snapshot.latest_failed,
    }


def evidence(tx: TransactionInput, labels: dict[str, str]) -> Payload:
    return {
        "reference": reference(tx.transaction_id),
        "date": tx.transaction_date,
        "amount": tx.amount,
        "merchant": tx.merchant,
        "category": tx.category,
        "account": labels.get(tx.account_id),
    }


def search_transactions(
    snapshot: AnalyticsSnapshot,
    *,
    limit: int,
    offset: int,
    start_date: str | None,
    end_date: str | None,
    search: str | None,
    account: str | None,
    category: str | None,
    tag: str | None,
    is_pending: bool | None,
    is_recurring: bool | None,
    needs_review: bool | None,
) -> Payload:
    bounds = date_range(start_date, end_date)
    labels = {a.account_id: a.label for a in snapshot.accounts}
    items: list[Payload] = []
    total = 0
    for tx in reversed(snapshot.transactions):
        if bounds and not bounds[0] <= tx.transaction_date <= bounds[1]:
            continue
        if not (contains(tx.merchant, search) or contains(tx.statement_name, search)):
            continue
        if not contains(labels.get(tx.account_id), account) or not contains(tx.category, category):
            continue
        if tag and not any(contains(name, tag) for name in tx.tags):
            continue
        if any(
            want is not None and want != value
            for want, value in (
                (is_pending, tx.is_pending),
                (is_recurring, tx.is_recurring),
                (needs_review, tx.needs_review),
            )
        ):
            continue
        if offset <= total < offset + limit:
            items.append(
                {
                    **evidence(tx, labels),
                    "is_pending": tx.is_pending,
                    "is_recurring": tx.is_recurring,
                    "is_split": tx.is_split,
                    "hide_from_reports": tx.hide_from_reports,
                    "needs_review": tx.needs_review,
                    "tags": tx.tags,
                }
            )
        total += 1
    return {**header(snapshot), **search_page(items, total, offset, limit)}


def live_search(raw: TransactionResult, limit: int, offset: int) -> Payload:
    """Project the inventory onto the same identifier-free contract as local search."""
    items: list[Payload] = [
        {
            "reference": reference(item["id"]),
            "date": item["date"],
            "amount": item["amount"],
            "merchant": item["merchant"],
            "category": item["category"],
            "account": item["account"],
            "is_pending": item["is_pending"],
            "is_recurring": item["is_recurring"],
            "is_split": item["is_split_transaction"],
            "hide_from_reports": item["hide_from_reports"],
            "needs_review": item["needs_review"],
            "tags": [t["name"] for t in item["tags"] if t["name"]],
        }
        for item in raw["items"][:limit]
    ]
    return search_page(items, raw["total_count"], offset, limit)


def tags(snapshot: AnalyticsSnapshot) -> Payload:
    counts = Counter(name for tx in snapshot.transactions for name in set(tx.tags))
    return {
        **header(snapshot),
        **page(
            [{"name": name, "transaction_count": count} for name, count in sorted(counts.items())]
        ),
    }


def cashflow(context: AnalysisContext, start_date: str | None, end_date: str | None) -> Payload:
    snap = context.snapshot
    start, end = date_range(start_date, end_date) or (snap.range_start, snap.range_end)
    if start_date:
        snap = snap.window(start, end)
        context = AnalysisContext.build(snap, context.policy)
    flow = context.totals
    rate = flow.savings_rate().to_payload()
    return {
        **header(snap),
        "start_date": start,
        "end_date": end,
        "income": _money(flow.income),
        "gross_expenses": _money(flow.gross_expenses),
        "expense_offsets": _money(flow.expense_offsets),
        "expenses": _money(flow.consumption),
        "savings": _money(flow.income - flow.consumption),
        "savings_rate": rate["value"],
        "status": rate["status"],
        "reason_code": rate["reason_code"],
        "data_quality": [w.to_payload() for w in context.warnings],
    }


def duplicate_groups(classified: tuple[ClassifiedTransaction, ...]) -> list[list[TransactionInput]]:
    groups: dict[tuple[str, date, Decimal, str], list[TransactionInput]] = defaultdict(list)
    for item in classified:
        tx = item.source
        if (
            item.flow not in {"pending", "hidden", "scope_excluded"}
            and not tx.is_split
            and tx.merchant
            and tx.amount
        ):
            groups[tx.account_id, tx.transaction_date, tx.amount, tx.merchant.casefold()].append(tx)
    return [group for group in groups.values() if len(group) > 1]


def anomalies(
    classified: tuple[ClassifiedTransaction, ...],
) -> list[tuple[TransactionInput, Decimal]]:
    groups: dict[str, list[TransactionInput]] = defaultdict(list)
    for item in classified:
        if item.flow == "expense" and item.source.merchant:
            groups[item.source.merchant.casefold()].append(item.source)
    result: list[tuple[TransactionInput, Decimal]] = []
    for group in groups.values():
        if len(group) >= 5:
            midpoint = median([-tx.amount for tx in group])
            result.extend((tx, midpoint) for tx in group if -tx.amount > 3 * midpoint)
    return result


def diagnostics(context: AnalysisContext, limit: int) -> Payload:
    labels = {a.account_id: a.label for a in context.snapshot.accounts}
    groups = duplicate_groups(context.classified)
    findings: dict[str, list[tuple[TransactionInput, str]]] = {
        "possible_duplicates": [
            (tx, f"{len(group)} matching signed entries in group {index}")
            for index, group in enumerate(groups, 1)
            for tx in group
        ],
        "spending_anomalies": [
            (tx, f"Over three times merchant median {_money(midpoint)}")
            for tx, midpoint in anomalies(context.classified)
        ],
        "expense_offsets": [
            (i.source, "Expense credit netted against consumption")
            for i in context.classified
            if i.flow == "expense_offset"
        ],
        "unclassified": [
            (i.source, "Missing or unknown category group")
            for i in context.classified
            if i.flow == "unclassified"
        ],
    }
    result = header(context.snapshot)
    for key, entries in findings.items():
        entries.sort(key=lambda pair: pair[0].transaction_date, reverse=True)
        result[key] = [{**evidence(tx, labels), "detail": detail} for tx, detail in entries[:limit]]
    result["counts"] = {key: len(entries) for key, entries in findings.items()}
    result["duplicate_group_count"] = len(groups)
    return result
