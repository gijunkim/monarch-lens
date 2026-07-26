"""Read-only, normalized inputs for deterministic financial diagnostics."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Literal, cast

from money_agent.storage import EncryptedDatabase, StorageRepository, SyncRunStatus
from money_agent.storage.errors import StorageError


class AnalyticsDataError(StorageError):
    """The encrypted source data cannot safely support a diagnostic report."""


IssueSeverity = Literal["info", "warning", "error"]


@dataclass(frozen=True, slots=True)
class AccountInput:
    """Current account metadata retained inside the local analytical boundary."""

    account_id: str = field(repr=False)
    label: str
    account_type: str | None
    is_asset: bool
    is_active: bool
    is_hidden: bool
    hide_transactions_from_reports: bool
    include_in_net_worth: bool
    include_balance_in_net_worth: bool
    balance: Decimal | None


@dataclass(frozen=True, slots=True)
class TransactionInput:
    """One normalized transaction; identifiers stay local to the analytics engine."""

    transaction_id: str = field(repr=False)
    account_id: str = field(repr=False)
    transaction_date: date
    amount: Decimal
    merchant: str | None
    category: str | None
    category_group: str | None
    category_group_type: str | None
    is_pending: bool
    is_recurring: bool
    is_split: bool
    hide_from_reports: bool


@dataclass(frozen=True, slots=True)
class StoredIssue:
    code: str
    severity: IssueSeverity
    count: int


@dataclass(frozen=True, slots=True)
class AnalyticsSnapshot:
    sync_status: SyncRunStatus
    range_start: date
    range_end: date
    accounts: tuple[AccountInput, ...]
    transactions: tuple[TransactionInput, ...]
    issues: tuple[StoredIssue, ...]


def _decimal(value: object, *, label: str) -> Decimal | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise AnalyticsDataError(f"Stored {label} is invalid.")
    try:
        parsed = Decimal(value)
    except InvalidOperation:
        raise AnalyticsDataError(f"Stored {label} is invalid.") from None
    if not parsed.is_finite():
        raise AnalyticsDataError(f"Stored {label} is invalid.")
    return parsed


def _date(value: object, *, label: str) -> date:
    if not isinstance(value, str):
        raise AnalyticsDataError(f"Stored {label} is invalid.")
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise AnalyticsDataError(f"Stored {label} is invalid.") from None


def _text(value: object, *, label: str, required: bool = False) -> str | None:
    if value is None and not required:
        return None
    if not isinstance(value, str) or (required and not value):
        raise AnalyticsDataError(f"Stored {label} is invalid.")
    return value


def _bool(value: object, *, label: str) -> bool:
    if type(value) is not int or value not in {0, 1}:
        raise AnalyticsDataError(f"Stored {label} is invalid.")
    return bool(value)


def _month_start(value: date, *, months: int) -> date:
    if not 1 <= months <= 24:
        raise ValueError("months must be an integer from 1 through 24.")
    month_index = value.year * 12 + value.month - months
    year, zero_month = divmod(month_index, 12)
    return date(year, zero_month + 1, 1)


class AnalyticsRepository:
    """Read only fully reconciled source rows from the encrypted store."""

    def __init__(self, database: EncryptedDatabase) -> None:
        self._database = database
        self._sync_repository = StorageRepository(database)

    def load_snapshot(self, *, months: int) -> AnalyticsSnapshot:
        """Load an inclusive bounded period from the most recent successful sync."""

        if isinstance(months, bool) or not isinstance(months, int) or not 1 <= months <= 24:
            raise ValueError("months must be an integer from 1 through 24.")
        sync_status = self._sync_repository.latest_successful_status()
        if sync_status is None:
            raise AnalyticsDataError("A successful encrypted sync is required before analysis.")
        range_start = max(
            sync_status.range_start,
            _month_start(sync_status.range_end, months=months),
        )
        accounts = self._load_accounts(sync_status)
        transactions = self._load_transactions(
            range_start=range_start, range_end=sync_status.range_end
        )
        issues = self._load_open_issues()
        return AnalyticsSnapshot(
            sync_status=sync_status,
            range_start=range_start,
            range_end=sync_status.range_end,
            accounts=accounts,
            transactions=transactions,
            issues=issues,
        )

    def _load_accounts(self, sync_status: SyncRunStatus) -> tuple[AccountInput, ...]:
        try:
            with self._database.connection() as connection:
                rows = connection.execute(
                    """
                    SELECT a.account_id, a.display_name, a.type_display, a.type_name,
                           a.is_asset, a.is_active, a.is_hidden,
                           a.hide_transactions_from_reports,
                           a.include_in_net_worth, a.include_balance_in_net_worth,
                           s.current_balance, s.display_balance
                    FROM accounts AS a
                    LEFT JOIN account_balance_snapshots AS s
                      ON s.account_id = a.account_id
                     AND s.sync_run_id = ?
                    WHERE a.missing_since_run_id IS NULL
                    ORDER BY a.display_name COLLATE BINARY, a.account_id COLLATE BINARY
                    """,
                    (sync_status.run_id,),
                ).fetchall()
        except AnalyticsDataError:
            raise
        except Exception:
            raise AnalyticsDataError("Encrypted account inputs could not be read safely.") from None

        result: list[AccountInput] = []
        for row in rows:
            current_balance = _decimal(row["current_balance"], label="account balance")
            display_balance = _decimal(row["display_balance"], label="account balance")
            balance = current_balance if current_balance is not None else display_balance
            account_type = _text(row["type_display"], label="account type")
            if account_type is None:
                account_type = _text(row["type_name"], label="account type")
            result.append(
                AccountInput(
                    account_id=_text(row["account_id"], label="account identifier", required=True)
                    or "",
                    label=_text(row["display_name"], label="account label") or "Unnamed account",
                    account_type=account_type,
                    is_asset=_bool(row["is_asset"], label="account asset flag"),
                    is_active=_bool(row["is_active"], label="account active flag"),
                    is_hidden=_bool(row["is_hidden"], label="account hidden flag"),
                    hide_transactions_from_reports=_bool(
                        row["hide_transactions_from_reports"],
                        label="account report visibility",
                    ),
                    include_in_net_worth=_bool(
                        row["include_in_net_worth"],
                        label="account net-worth flag",
                    ),
                    include_balance_in_net_worth=_bool(
                        row["include_balance_in_net_worth"],
                        label="account balance net-worth flag",
                    ),
                    balance=balance,
                )
            )
        return tuple(result)

    def _load_transactions(
        self,
        *,
        range_start: date,
        range_end: date,
    ) -> tuple[TransactionInput, ...]:
        try:
            with self._database.connection() as connection:
                rows = connection.execute(
                    """
                    SELECT t.transaction_id, t.source_account_id, t.transaction_date, t.amount,
                           t.merchant_name, t.statement_name, t.category_name,
                           t.is_pending, t.is_recurring, t.is_split, t.hide_from_reports,
                           c.name AS category_current_name,
                           g.name AS category_group_name,
                           g.group_type AS category_group_type
                    FROM transactions AS t
                    LEFT JOIN categories AS c ON c.category_id = t.category_id
                    LEFT JOIN category_groups AS g ON g.category_group_id = c.category_group_id
                    WHERE t.missing_since_run_id IS NULL
                      AND t.transaction_date >= ?
                      AND t.transaction_date <= ?
                    ORDER BY t.transaction_date, t.transaction_id
                    """,
                    (range_start.isoformat(), range_end.isoformat()),
                ).fetchall()
        except AnalyticsDataError:
            raise
        except Exception:
            raise AnalyticsDataError(
                "Encrypted transaction inputs could not be read safely."
            ) from None

        result: list[TransactionInput] = []
        for row in rows:
            merchant = _text(row["merchant_name"], label="merchant")
            if merchant is None:
                merchant = _text(row["statement_name"], label="statement name")
            category = _text(row["category_current_name"], label="category")
            if category is None:
                category = _text(row["category_name"], label="category")
            result.append(
                TransactionInput(
                    transaction_id=_text(
                        row["transaction_id"],
                        label="transaction identifier",
                        required=True,
                    )
                    or "",
                    account_id=_text(
                        row["source_account_id"],
                        label="transaction account identifier",
                        required=True,
                    )
                    or "",
                    transaction_date=_date(row["transaction_date"], label="transaction date"),
                    amount=_decimal(row["amount"], label="transaction amount") or Decimal("0"),
                    merchant=merchant,
                    category=category,
                    category_group=_text(row["category_group_name"], label="category group"),
                    category_group_type=_text(
                        row["category_group_type"],
                        label="category group type",
                    ),
                    is_pending=_bool(row["is_pending"], label="pending flag"),
                    is_recurring=_bool(row["is_recurring"], label="recurring flag"),
                    is_split=_bool(row["is_split"], label="split flag"),
                    hide_from_reports=_bool(row["hide_from_reports"], label="report visibility"),
                )
            )
        return tuple(result)

    def _load_open_issues(self) -> tuple[StoredIssue, ...]:
        try:
            with self._database.connection() as connection:
                rows = connection.execute(
                    """
                    SELECT issue_code, severity, count(*) AS issue_count
                    FROM data_quality_issues
                    WHERE status = 'open'
                    GROUP BY issue_code, severity
                    ORDER BY severity DESC, issue_code COLLATE BINARY
                    """
                ).fetchall()
        except Exception:
            raise AnalyticsDataError(
                "Encrypted data-quality inputs could not be read safely."
            ) from None

        issues: list[StoredIssue] = []
        for row in rows:
            severity = _text(row["severity"], label="issue severity", required=True)
            if severity not in {"info", "warning", "error"}:
                raise AnalyticsDataError("Stored issue severity is invalid.")
            count = row["issue_count"]
            if isinstance(count, bool) or not isinstance(count, int) or count < 1:
                raise AnalyticsDataError("Stored issue count is invalid.")
            issues.append(
                StoredIssue(
                    code=_text(row["issue_code"], label="issue code", required=True) or "",
                    severity=cast(IssueSeverity, severity),
                    count=count,
                )
            )
        return tuple(issues)
