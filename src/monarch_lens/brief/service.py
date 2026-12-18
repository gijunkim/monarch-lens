"""Single-source scoring and page evidence, with spending positive and offsets negative."""

from calendar import monthrange
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from hashlib import sha256
from typing import Any

from monarch_lens.analytics.context import AnalysisContext
from monarch_lens.analytics.models import _money
from monarch_lens.analytics.policy import ScopePolicy
from monarch_lens.analytics.repository import AnalyticsSnapshot, TransactionInput
from monarch_lens.brief.personal import matches, resolve_account
from monarch_lens.policies.models import BriefPolicy, Window

type Data = dict[str, Any]


@dataclass(frozen=True)
class BriefPage:
    cfo: Data
    renewals: Data
    txns: Data
    brief: Data

    def report(self) -> Data:
        # The two page identifiers are local metadata. Keep MCP identifier-free.
        return {
            **{k: v for k, v in self.cfo.items() if k not in {"policy_id", "report_id"}},
            "spent": self.brief["total"],
            "plan": self.brief["plan"],
            "remaining": _money(Decimal(self.brief["plan"]) - Decimal(self.brief["total"])),
            "renewals": self.renewals,
        }

    def reconciled(self) -> bool:
        def totals(data: Data, key: str, count: str) -> dict[str, Decimal]:
            result = {}
            for row in data["categories"]:
                amount = Decimal(row[key])
                if row["key"] in result:
                    raise ValueError("Duplicate bucket.")
                if "items" in row:
                    if row[count] != len(row["items"]) or amount != sum(
                        (Decimal(i["a"]) for i in row["items"]), Decimal(0)
                    ):
                        raise ValueError("Inconsistent evidence.")
                result[row["key"]] = amount
            return result

        try:
            cfo = totals(self.cfo, "spent", "transaction_count")
            return (
                cfo == totals(self.txns, "total", "count") == totals(self.brief, "spent", "count")
                and sum(cfo.values()) == Decimal(self.brief["total"])
                and all(r["reconciled"] for r in self.txns["categories"])
            )
        except (ValueError, KeyError, ArithmeticError, TypeError):
            return False


def _rent(
    policy: BriefPolicy, posted: list[TransactionInput], end: date, alerts: list[str]
) -> tuple[Data | None, Data | None]:
    rent = policy.rent
    if not rent:
        return None, None

    def in_window(tx: TransactionInput, window: Window) -> bool:
        return window.start_day <= tx.transaction_date.day <= window.end_day

    def assess(expected: Decimal, observed: Decimal, window: Window, kind: str) -> Data:
        status = (
            "seen" if observed >= expected else "partial" if observed else "not_seen_in_monarch"
        )
        closed = end.day >= min(window.end_day, monthrange(end.year, end.month)[1])
        if closed and observed < expected:
            alerts.append(
                kind + ("_partial" if observed and kind == "rent_reimbursement" else "_missing")
            )
        return {
            "status": status,
            "expected": _money(expected),
            "observed": _money(observed),
            "gap": _money(max(Decimal(0), expected - observed)),
            "gap_status": "not_seen_in_monarch" if observed < expected else None,
            "window_closed": closed,
        }

    paid = sum(
        (
            -tx.amount
            for tx in posted
            if tx.amount < 0
            and in_window(tx, rent)
            and matches(tx, [rent.merchant])
            and (tx.category or "").casefold() == rent.category.casefold()
        ),
        Decimal(0),
    )
    payment = assess(rent.amount, paid, rent, "rent_payment")
    rule = rent.reimbursement
    if not rule:
        return payment, None
    received = sum(
        (
            tx.amount
            for tx in posted
            if tx.amount > 0 and in_window(tx, rule) and matches(tx, rule.keywords)
        ),
        Decimal(0),
    )
    return payment, assess(rule.amount, received, rule, "rent_reimbursement")


def _renewals(policy: BriefPolicy, end: date) -> Data:
    through = end + timedelta(days=policy.lookahead_days)
    upcoming = []
    for renewal in policy.renewals:
        events = [
            day
            for day in (renewal.decision_date, renewal.renewal_date)
            if day and end <= day <= through
        ]
        if events:
            upcoming.append(
                {**renewal.model_dump(mode="json"), "next_date": min(events).isoformat()}
            )
    return {
        "as_of": end.isoformat(),
        "through": through.isoformat(),
        "upcoming": sorted(upcoming, key=lambda r: r["next_date"]),
    }


def build_page(
    snapshot: AnalyticsSnapshot, policy: BriefPolicy, month: str | None = None
) -> BriefPage:
    start = (
        snapshot.range_end.replace(day=1) if month is None else date.fromisoformat(month + "-01")
    )
    if month is not None and month != start.isoformat()[:7]:
        raise ValueError("Invalid month.")
    days = monthrange(start.year, start.month)[1]
    end = min(snapshot.range_end, start.replace(day=days))
    context = AnalysisContext.build(
        snapshot.window(start, end),
        ScopePolicy(
            excluded_account_labels=frozenset(a.casefold() for a in policy.excluded_accounts)
        ),
    )
    labels = {a.account_id: a.label for a in snapshot.accounts}
    items: dict[str, list[Data]] = defaultdict(list)
    sums: dict[str, Decimal] = defaultdict(Decimal)
    posted = []
    for entry in reversed(context.classified):
        tx = entry.source
        if entry.flow in {
            "scope_excluded",
            "pending",
            "hidden",
        }:
            continue
        posted.append(tx)
        if entry.expense_key is None:
            continue
        account = labels[tx.account_id]
        bucket = policy.bucket(tx.category, account)
        if bucket:
            sums[bucket.key] += entry.consumption
            items[bucket.key].append(
                {
                    "d": tx.transaction_date.isoformat(),
                    "m": tx.merchant or "Unknown",
                    "a": _money(entry.consumption),
                    "acct": account,
                    "c": tx.category or "Uncategorized",
                }
            )

    alerts = []
    categories = []
    details = []
    evidence = []
    spent = sum(sums.values(), Decimal(0))
    projected = spent * days / end.day
    if projected > policy.plan:
        alerts.append("total_projected_overage")
    for b in [*policy.categories, policy.one_offs]:
        rows = items[b.key]
        amount = sums[b.key]
        pace = amount * days / end.day
        if pace > b.cap and b != policy.one_offs:
            alerts.append("category_pace_" + b.key)
        base = {"key": b.key, "label": b.label, "cap": _money(b.cap), "spent": _money(amount)}
        categories.append(
            {
                **base,
                "projected": _money(pace),
                "remaining": _money(b.cap - amount),
                "status": "over_cap"
                if amount > b.cap
                else "over_pace"
                if pace > b.cap
                else "on_track",
                "transaction_count": len(rows),
            }
        )
        details.append({**base, "count": len(rows), "items": rows})
        total = sum((Decimal(i["a"]) for i in rows), Decimal(0))
        evidence.append(
            {
                "key": b.key,
                "total": _money(total),
                "count": len(rows),
                "reconciled": total == Decimal(str(base["spent"])),
                "items": rows,
            }
        )

    fund = None
    if rule := policy.emergency_fund:
        reserve = resolve_account(snapshot, rule.account)
        balance = reserve.balance if reserve and reserve.is_asset and reserve.is_active else None
        below = balance is not None and balance < rule.floor
        if below:
            alerts.append("emergency_fund_below_floor")
        fund = {
            "account": rule.account,
            "balance": _money(balance),
            "floor": _money(rule.floor),
            "target": _money(rule.target),
            "status": "unknown"
            if balance is None
            else "below_floor"
            if below
            else "at_target"
            if balance >= rule.target
            else "building",
            "remaining_to_target": _money(max(Decimal(0), rule.target - balance))
            if balance is not None
            else None,
            "as_of": snapshot.range_end.isoformat(),
        }
    payment, reimbursement = _rent(policy, posted, end, alerts)
    sync = snapshot.sync_status
    as_of = (sync.finished_at or sync.snapshot_at).isoformat()
    dates = {"as_of": as_of, "range_start": start.isoformat(), "range_end": end.isoformat()}
    digest = sha256(policy.model_dump_json().encode()).hexdigest()
    report_date = end.isoformat()
    cfo = {
        "alerts": alerts,
        "budget_mapping": [
            {"key": b.key, "monarch": b.monarch} for b in [*policy.categories, policy.one_offs]
        ],
        "categories": categories,
        "core_spend": _money(spent - sums[policy.one_offs.key]),
        "created_at": as_of,
        "data_quality": [w.to_payload() for w in context.warnings],
        "emergency_fund": fund,
        "investment": None,
        "mode": "scored",
        "monthly_close": None,
        "policy_hash": digest,
        "policy_id": policy.policy_id,
        "policy_version": policy.version,
        "projected_total": _money(projected),
        "rent_payment": payment,
        "rent_reimbursement": reimbursement,
        "report_date": report_date,
        "report_id": sha256(f"{as_of}/{report_date}/{digest}".encode()).hexdigest()[:24],
        "safe_to_spend": _money(max(Decimal(0), policy.plan - spent)),
        "source_as_of": as_of,
        "spending_status": "over_budget"
        if spent > policy.plan
        else "over_pace"
        if projected > policy.plan
        else "on_track",
        "stale": snapshot.latest_failed or snapshot.range_end < date.today(),
        "status": "review" if alerts else "ok",
        "sync_status": "failed" if snapshot.latest_failed else sync.status,
        "unallocated_spend": _money(sums[policy.one_offs.key]),
    }
    return BriefPage(
        cfo,
        _renewals(policy, end),
        {"report_date": report_date, **dates, "categories": evidence},
        {
            "config": policy.version,
            "source": "local",
            **dates,
            "plan": _money(policy.plan),
            "total": _money(spent),
            "categories": details,
        },
    )
