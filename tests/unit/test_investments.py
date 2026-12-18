from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path

from monarch_lens.analytics import AnalyticsRepository
from monarch_lens.investments import InvestmentService
from monarch_lens.monarch.sync_adapter import SyncAccountRecord, SyncHoldingRecord
from monarch_lens.storage import EncryptedDatabase, StorageRepository, SyncEntityCounts


class _SyntheticKeyStore:
    @staticmethod
    def load_existing_key() -> bytes:
        return b"\x7c" * 32

    @staticmethod
    def get_or_create_key() -> bytes:
        return b"\x7c" * 32


def _account() -> SyncAccountRecord:
    return SyncAccountRecord(
        id="investment-account-1",
        name="Synthetic Individual",
        type_name="brokerage",
        type_display="Investments",
        subtype_name="brokerage",
        subtype_display="Brokerage",
        institution_name="Synthetic Brokerage",
        current_balance="1250.00",
        display_balance="1250.00",
        is_asset=True,
        is_hidden=False,
        hide_from_list=False,
        hide_transactions_from_reports=False,
        include_in_net_worth=True,
        include_balance_in_net_worth=True,
        is_manual=False,
        is_active=True,
        deactivated_at=None,
        created_at="2025-01-01T00:00:00Z",
        updated_at="2026-07-26T12:00:00Z",
        display_last_updated_at="2026-07-26T12:00:00Z",
    )


def _holding(
    *,
    identifier: str,
    name: str,
    ticker: str,
    quantity: str,
    basis: str,
    value: str,
    price: str,
) -> SyncHoldingRecord:
    return SyncHoldingRecord(
        id=identifier,
        account_id="investment-account-1",
        security_id=f"security-{identifier}",
        name=name,
        ticker=ticker,
        security_type="fund",
        security_type_display="Index Fund",
        quantity=quantity,
        basis=basis,
        total_value=value,
        current_price=price,
        price_updated_at="2026-07-26T12:00:00Z",
        one_day_change_dollars="5.00",
        one_day_change_percent="0.50",
        is_manual=False,
        last_synced_at="2026-07-26T12:30:00Z",
    )


def _counts() -> tuple[SyncEntityCounts, ...]:
    return tuple(
        SyncEntityCounts(
            entity_kind=kind,  # type: ignore[arg-type]
            reported_count=count,
            fetched_count=count,
            unique_count=count,
            page_count=1 if count else 0,
            reconciled=True,
        )
        for kind, count in (
            ("account", 1),
            ("category", 0),
            ("holding", 2),
            ("transaction", 0),
        )
    )


def test_investment_snapshot_exposes_bounded_holdings_without_source_identifiers(
    tmp_path: Path,
) -> None:
    database = EncryptedDatabase(
        tmp_path / "private" / "money.db",
        key_store=_SyntheticKeyStore(),
    )
    database.initialize()
    store = StorageRepository(database)
    run = store.begin_run(
        kind="full",
        range_start=date(2026, 7, 1),
        range_end=date(2026, 7, 26),
        snapshot_at=datetime(2026, 7, 26, 12, tzinfo=UTC),
    )
    store.publish(
        run.run_id,
        accounts=(_account(),),
        categories=(),
        holdings=(
            _holding(
                identifier="holding-1",
                name="Synthetic Total Market",
                ticker="STM",
                quantity="5.00",
                basis="800.00",
                value="1000.00",
                price="200.00",
            ),
            _holding(
                identifier="holding-2",
                name="Synthetic International",
                ticker="SIX",
                quantity="2.00",
                basis="180.00",
                value="200.00",
                price="100.00",
            ),
        ),
        transactions=(),
        reconciliation=_counts(),
    )

    report = InvestmentService(AnalyticsRepository(database)).snapshot(months=1)
    payload = report.to_payload()

    assert report.holdings_available is True
    assert report.allocation_analysis == "available"
    assert report.tax_lot_analysis == "unknown"
    assert report.holding_count == 2
    assert report.holdings_truncated is False
    assert report.total_holdings_value is not None
    assert payload["total_holdings_value"] == "1200.00"
    account = payload["accounts"][0]  # type: ignore[index]
    assert account["holding_count"] == 2  # type: ignore[index]
    assert account["holdings_value"] == "1200.00"  # type: ignore[index]
    assert account["balance_not_in_holdings"] == "50.00"  # type: ignore[index]
    assert account["one_day_value_change"] == "5.97"  # type: ignore[index]
    assert account["one_day_change_percent"] == "0.50"  # type: ignore[index]
    holdings = payload["holdings"]
    assert [item["ticker"] for item in holdings] == ["STM", "SIX"]  # type: ignore[index]
    assert [item["allocation_percent"] for item in holdings] == [  # type: ignore[index]
        "83.33",
        "16.67",
    ]
    assert holdings[0]["unrealized_gain"] == "200.00"  # type: ignore[index]
    assert holdings[0]["one_day_price_change_dollars"] == "5.00"  # type: ignore[index]
    assert holdings[0]["one_day_value_change"] == "4.98"  # type: ignore[index]
    assert payload["one_day_performance_available"] is True
    assert payload["total_one_day_value_change"] == "5.97"
    assert payload["total_one_day_change_percent"] == "0.50"
    assert "investment-account-1" not in repr(payload)
    assert "holding-1" not in repr(payload)
    assert "security-holding-1" not in repr(payload)
