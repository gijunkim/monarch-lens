"""Named upstream queries and allowlisted projections. Never forward arbitrary fields."""

from collections.abc import Mapping
from datetime import date
from decimal import Decimal

from monarch_lens.auth.community import HardenedMonarchClient
from monarch_lens.monarch.errors import AdapterValidationError, UpstreamSchemaError
from monarch_lens.monarch.normalize import (
    BoundedReader,
    Payload,
    date_range,
    money,
    nested_value,
    page,
    required_id,
    response_list,
    response_mapping,
    safe_text,
    transaction_date,
)

type Row = Mapping[str, object]
MAX_POINTS = 366


def rows(data: Row, key: str) -> list[Row]:
    return [
        response_mapping(row, operation=key) for row in response_list(data.get(key), operation=key)
    ]


def _label(row: Row) -> str | None:
    return safe_text(row.get("displayName") or row.get("name"))


def _amounts(row: Row, fields: dict[str, str]) -> Payload:
    return {key: money(row.get(field), required=False) for key, field in fields.items()}


def _budgets(data: Row) -> Payload:
    budget = response_mapping(data.get("budgetData"), operation="budgets")
    names: dict[str, str | None] = {}
    for group in rows(data, "categoryGroups") if "categoryGroups" in data else []:
        names[required_id(group.get("id"))] = _label(group)
        for category in rows(group, "categories") if "categories" in group else []:
            names[required_id(category.get("id"))] = _label(category)
    fields = {
        "planned": "plannedCashFlowAmount",
        "actual": "actualAmount",
        "remaining": "remainingAmount",
        "rollover": "previousMonthRolloverAmount",
        "set_aside": "plannedSetAsideAmount",
    }
    items: list[Payload] = []
    for key, kind in (
        ("monthlyAmountsByCategory", "category"),
        ("monthlyAmountsByCategoryGroup", "categoryGroup"),
        ("monthlyAmountsForFlexExpense", "flex"),
    ):
        if key not in budget:
            continue
        for group in rows(budget, key):
            label = safe_text(group.get("budgetVariability"))
            if kind != "flex":
                ref = response_mapping(group.get(kind), operation="budget group")
                label = _label(ref) or names.get(required_id(ref.get("id")))
            for month in rows(group, "monthlyAmounts"):
                items.append(
                    {
                        "kind": kind,
                        "label": label,
                        "month": safe_text(month.get("month"), required=True),
                        "rollover_type": safe_text(month.get("rolloverType")),
                        **_amounts(month, fields),
                    }
                )
    totals: list[Payload] = []
    for entry in rows(budget, "totalsByMonth") if "totalsByMonth" in budget else []:
        total: Payload = {"month": safe_text(entry.get("month"), required=True)}
        for key in (
            "totalIncome",
            "totalExpenses",
            "totalFixedExpenses",
            "totalNonMonthlyExpenses",
            "totalFlexibleExpenses",
        ):
            if entry.get(key) is not None:
                total[key] = _amounts(
                    response_mapping(entry[key], operation="totals"),
                    {**fields, "planned": "plannedAmount"},
                )
        totals.append(total)
    if not {
        "totalsByMonth",
        "monthlyAmountsByCategory",
        "monthlyAmountsByCategoryGroup",
        "monthlyAmountsForFlexExpense",
    }.intersection(budget):
        raise UpstreamSchemaError("Missing budget fields.")
    return {**page(items, 200), "totals": totals[:24], "totals_truncated": len(totals) > 24}


def _history(records: list[Row], bounds: tuple[date, date] | None) -> Payload:
    points: list[tuple[str, Decimal]] = []
    for record in records:
        day = transaction_date(record.get("date"))
        if bounds and not bounds[0] <= date.fromisoformat(day) <= bounds[1]:
            continue
        amount = money(record.get("signedBalance", record.get("balance")), required=True)
        assert amount is not None
        points.append((day, Decimal(amount)))
    selected = sorted(points)[-MAX_POINTS:]
    summary: Payload = {}
    if selected:
        balances = [balance for _, balance in selected]
        start, end = balances[0], balances[-1]
        change = end - start
        summary = {
            "start": start,
            "end": end,
            "change": change,
            "change_percent": (change * 100 / abs(start)).quantize(Decimal("0.01"))
            if start
            else None,
            "high": max(balances),
            "low": min(balances),
        }
    return {
        "points": [{"date": day, "balance": amount} for day, amount in selected],
        "count": len(selected),
        "truncated": len(points) > len(selected),
        "summary": summary,
    }


def _recurring(row: Row) -> Payload:
    stream = response_mapping(row.get("stream"), operation="recurring")
    forecast = row.get("nextForecastedTransaction")
    day = row.get("date", nested_value(forecast, "date"))
    return {
        "merchant": safe_text(nested_value(stream.get("merchant"), "name") or stream.get("name")),
        "category": safe_text(nested_value(row.get("category"), "name")),
        "account": safe_text(nested_value(row.get("account"), "displayName")),
        "frequency": safe_text(stream.get("frequency")),
        "is_active": stream.get("isActive") if isinstance(stream.get("isActive"), bool) else None,
        "amount": money(row.get("amount", stream.get("amount")), required=False),
        "date": transaction_date(day) if day else None,
        "forecast_amount": money(nested_value(forecast, "amount"), required=False),
    }


class LiveReads(BoundedReader[HardenedMonarchClient]):
    async def _matching_ids(self, kind: str, needle: str, *, exact: bool = False) -> list[str]:
        if not needle.strip() or len(needle) > 200:
            raise AdapterValidationError("Invalid filter.")
        if kind == "account":
            data = await self._request(self._client.get_accounts())
            records = rows(data, "accounts")
        elif kind == "category":
            data = await self._request(self._client.get_transaction_categories())
            records = rows(data, "categories")
        else:
            data = await self._request(self._client.get_transaction_tags())
            records = rows(data, "householdTransactionTags")
        query = needle.casefold()
        matches = []
        for record in records:
            value = (_label(record) or "").casefold()
            matched = query == value if exact else query in value
            if matched:
                matches.append(required_id(record.get("id")))
        if len(matches) > 100:
            raise AdapterValidationError("Narrow this filter.")
        return matches

    async def get_tags(self) -> Payload:
        result = await self._request(self._client.get_transaction_tags())
        items: list[Payload] = []
        for tag in rows(result, "householdTransactionTags"):
            count = tag.get("transactionCount")
            items.append(
                {
                    "name": _label(tag),
                    "transaction_count": count if type(count) is int and count >= 0 else None,
                }
            )
        return page(items)

    async def get_budgets(self, start_date: str | None, end_date: str | None) -> Payload:
        date_range(start_date, end_date)
        return _budgets(
            await self._request(self._client.get_budgets(start_date=start_date, end_date=end_date))
        )

    async def get_cashflow(self, start_date: str | None, end_date: str | None) -> Payload:
        date_range(start_date, end_date)
        result = await self._request(
            self._client.get_cashflow_summary(start_date=start_date, end_date=end_date)
        )
        summary = result.get("summary")
        if isinstance(summary, list) and len(summary) == 1:
            summary = summary[0]
        outer = response_mapping(summary, operation="cashflow")
        inner = response_mapping(outer.get("summary", outer), operation="cashflow")
        if not {"sumIncome", "sumExpense"} <= inner.keys():
            raise UpstreamSchemaError("Missing cashflow.")
        return {
            "start_date": start_date,
            "end_date": end_date,
            **_amounts(
                inner,
                {
                    "income": "sumIncome",
                    "expenses": "sumExpense",
                    "savings": "savings",
                    "savings_rate": "savingsRate",
                },
            ),
        }

    async def get_net_worth_history(self, start_date: str | None, end_date: str | None) -> Payload:
        bounds = date_range(start_date, end_date)
        result = await self._request(
            self._client.get_aggregate_snapshots(start_date=start_date, end_date=end_date)
        )
        return _history(rows(result, "aggregateSnapshots"), bounds)

    async def get_account_history(
        self,
        account_label: str | None,
        account_id: str | None,
        start_date: str | None,
        end_date: str | None,
    ) -> Payload:
        bounds = date_range(start_date, end_date)
        if (account_label is None) == (account_id is None):
            raise AdapterValidationError("Supply one account selector.")
        if account_label is not None:
            matches = await self._matching_ids("account", account_label, exact=True)
            if len(matches) != 1:
                raise AdapterValidationError("Expected one matching account.")
            account_id = matches[0]
        result = await self._request(self._client.get_account_history(required_id(account_id)))
        return _history(rows(result, "snapshots"), bounds)

    async def get_recurring(self, start_date: str | None, end_date: str | None) -> Payload:
        date_range(start_date, end_date)
        streams = await self._request(self._client.get_recurring_transaction_streams())
        occurrences = await self._request(
            self._client.get_recurring_transactions(start_date=start_date, end_date=end_date)
        )
        return {
            "streams": page(
                [_recurring(row) for row in rows(streams, "recurringTransactionStreams")]
            ),
            "transactions": page(
                [_recurring(row) for row in rows(occurrences, "recurringTransactionItems")]
            ),
        }
