"""Read-only, normalized inputs for deterministic financial diagnostics."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from typing import Literal, cast

from sqlcipher3 import dbapi2 as sqlcipher  # type: ignore[import-untyped]

from monarch_lens.monarch.normalize import is_investment_account
from monarch_lens.storage import EncryptedDatabase, StorageRepository, SyncRunStatus
from monarch_lens.storage.errors import StorageError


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
    statement_name: str | None = None
    tags: tuple[str, ...] = ()
    needs_review: bool = False


@dataclass(frozen=True, slots=True)
class HoldingInput:
    """One normalized holding; source identifiers remain inside the local engine."""

    holding_id: str = field(repr=False)
    account_id: str = field(repr=False)
    account_label: str
    name: str | None
    ticker: str | None
    security_type: str | None
    security_type_display: str | None
    quantity: Decimal | None
    basis: Decimal | None
    total_value: Decimal | None
    current_price: Decimal | None
    price_updated_at: str | None
    one_day_change_dollars: Decimal | None
    one_day_change_percent: Decimal | None
    is_manual: bool
    last_synced_at: str | None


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
    holdings: tuple[HoldingInput, ...] = ()
    holdings_available: bool = False
    latest_failed: bool = False

    def window(self, start: date, end: date) -> AnalyticsSnapshot:
        if not self.range_start <= start <= end <= self.range_end:
            raise ValueError("Period outside verified history.")
        return replace(
            self,
            range_start=start,
            range_end=end,
            transactions=tuple(
                tx for tx in self.transactions if start <= tx.transaction_date <= end
            ),
        )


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
        try:
            with self._database.read_transaction() as connection:
                return self._snapshot(connection, months)
        except StorageError:
            raise
        except Exception:
            raise AnalyticsDataError("Encrypted inputs could not be read safely.") from None

    @staticmethod
    def _coverage_start(connection: sqlcipher.Connection, latest: SyncRunStatus) -> date:
        """Extend through adjacent successful ranges only. Empty months count too."""
        start = latest.range_start
        rows = connection.execute(
            """SELECT range_start, range_end FROM sync_runs
               WHERE status = 'succeeded' AND range_start < ?
               ORDER BY range_end DESC""",
            (start.isoformat(),),
        )
        for row in rows:
            if _date(row["range_end"], label="coverage end") < start - timedelta(days=1):
                break
            start = min(start, _date(row["range_start"], label="coverage start"))
        return start

    def _snapshot(self, connection: sqlcipher.Connection, months: int) -> AnalyticsSnapshot:
        sync_status = self._sync_repository.read_status(connection, status="succeeded")
        if sync_status is None:
            raise AnalyticsDataError("A successful encrypted sync is required before analysis.")
        range_start = max(
            self._coverage_start(connection, sync_status),
            _month_start(sync_status.range_end, months=months),
        )
        latest = self._sync_repository.read_status(connection)
        accounts = self._load_accounts(connection, sync_status)
        transactions = self._load_transactions(
            connection, range_start=range_start, range_end=sync_status.range_end
        )
        issues = self._load_open_issues(connection)
        holding_count = next(
            (count for count in sync_status.counts if count.entity_kind == "holding"),
            None,
        )
        holdings_available = holding_count is not None and holding_count.reconciled
        holdings = self._load_holdings(connection, sync_status) if holdings_available else ()
        return AnalyticsSnapshot(
            sync_status=sync_status,
            latest_failed=latest is not None and latest.status in {"failed", "abandoned"},
            range_start=range_start,
            range_end=sync_status.range_end,
            accounts=accounts,
            transactions=transactions,
            issues=issues,
            holdings=holdings,
            holdings_available=holdings_available,
        )

    @staticmethod
    def _load_accounts(
        connection: sqlcipher.Connection, sync_status: SyncRunStatus
    ) -> tuple[AccountInput, ...]:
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

        result: list[AccountInput] = []
        for row in rows:
            current_balance = _decimal(row["current_balance"], label="account balance")
            display_balance = _decimal(row["display_balance"], label="account balance")
            balance = current_balance if current_balance is not None else display_balance
            account_type = _text(row["type_display"], label="account type")
            type_name = _text(row["type_name"], label="account type")
            if not account_type or (
                is_investment_account(type_name) and not is_investment_account(account_type)
            ):
                account_type = type_name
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

    @staticmethod
    def _load_transactions(
        connection: sqlcipher.Connection,
        *,
        range_start: date,
        range_end: date,
    ) -> tuple[TransactionInput, ...]:
        rows = connection.execute(
            """
            SELECT t.transaction_id, t.source_account_id, t.transaction_date, t.amount,
                   t.merchant_name, t.statement_name, t.category_name,t.needs_review,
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

        tags: dict[str, list[str]] = {}
        for tag in connection.execute(
            """
            SELECT link.transaction_id, tag.name
            FROM transaction_tags link JOIN tags tag ON tag.tag_id=link.tag_id
            JOIN transactions t ON t.transaction_id=link.transaction_id
            WHERE t.missing_since_run_id IS NULL AND t.transaction_date BETWEEN ? AND ?
            AND tag.name IS NOT NULL
            ORDER BY link.transaction_id,tag.name
        """,
            (range_start.isoformat(), range_end.isoformat()),
        ):
            tags.setdefault(tag["transaction_id"], []).append(tag["name"])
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
                    statement_name=_text(row["statement_name"], label="statement name"),
                    tags=tuple(tags.get(row["transaction_id"], ())),
                    needs_review=_bool(row["needs_review"], label="review flag"),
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

    @staticmethod
    def _load_holdings(
        connection: sqlcipher.Connection,
        sync_status: SyncRunStatus,
    ) -> tuple[HoldingInput, ...]:
        rows = connection.execute(
            """
            SELECT h.holding_id, h.account_id, a.display_name,
                   h.security_name, h.ticker, h.security_type,
                   h.security_type_display, h.quantity, h.basis,
                   h.total_value, h.current_price, h.price_updated_at,
                   h.one_day_change_dollars, h.one_day_change_percent,
                   h.is_manual, h.last_synced_at
            FROM holdings AS h
            JOIN accounts AS a ON a.account_id = h.account_id
            WHERE h.missing_since_run_id IS NULL
              AND h.last_seen_run_id = ?
            ORDER BY
                a.display_name COLLATE BINARY,
                h.security_name COLLATE BINARY,
                h.ticker COLLATE BINARY,
                h.holding_id COLLATE BINARY
            """,
            (sync_status.run_id,),
        ).fetchall()

        result: list[HoldingInput] = []
        for row in rows:
            result.append(
                HoldingInput(
                    holding_id=_text(
                        row["holding_id"],
                        label="holding identifier",
                        required=True,
                    )
                    or "",
                    account_id=_text(
                        row["account_id"],
                        label="holding account identifier",
                        required=True,
                    )
                    or "",
                    account_label=(
                        _text(row["display_name"], label="holding account label")
                        or "Unnamed account"
                    ),
                    name=_text(row["security_name"], label="holding name"),
                    ticker=_text(row["ticker"], label="holding ticker"),
                    security_type=_text(row["security_type"], label="holding type"),
                    security_type_display=_text(
                        row["security_type_display"],
                        label="holding type display",
                    ),
                    quantity=_decimal(row["quantity"], label="holding quantity"),
                    basis=_decimal(row["basis"], label="holding basis"),
                    total_value=_decimal(row["total_value"], label="holding value"),
                    current_price=_decimal(row["current_price"], label="holding price"),
                    price_updated_at=_text(
                        row["price_updated_at"],
                        label="holding price timestamp",
                    ),
                    one_day_change_dollars=_decimal(
                        row["one_day_change_dollars"],
                        label="holding one-day change",
                    ),
                    one_day_change_percent=_decimal(
                        row["one_day_change_percent"],
                        label="holding one-day percentage change",
                    ),
                    is_manual=_bool(row["is_manual"], label="holding manual flag"),
                    last_synced_at=_text(
                        row["last_synced_at"],
                        label="holding sync timestamp",
                    ),
                )
            )
        return tuple(result)

    @staticmethod
    def _load_open_issues(
        connection: sqlcipher.Connection,
    ) -> tuple[StoredIssue, ...]:
        rows = connection.execute(
            """
            SELECT issue_code, severity, count(*) AS issue_count
            FROM data_quality_issues
            WHERE status = 'open'
            GROUP BY issue_code, severity
            ORDER BY severity DESC, issue_code COLLATE BINARY
            """
        ).fetchall()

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
