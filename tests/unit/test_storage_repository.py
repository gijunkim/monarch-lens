from __future__ import annotations

import multiprocessing
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from stat import S_IMODE

import pytest
from sqlcipher3 import dbapi2 as sqlcipher  # type: ignore[import-untyped]

from monarch_lens.monarch.sync_adapter import (
    SyncAccountRecord,
    SyncCategoryRecord,
    SyncHoldingRecord,
    SyncTransactionRecord,
    SyncTransactionTag,
)
from monarch_lens.storage import EncryptedDatabase
from monarch_lens.storage.errors import DatabaseKeyError, DatabaseUnavailableError, MigrationError
from monarch_lens.storage.repository import (
    DataQualityIssue,
    ReconciliationError,
    RepositoryError,
    StorageRepository,
    SyncAlreadyRunningError,
    SyncEntityCounts,
)

START = date(2026, 1, 1)
END = date(2026, 1, 31)
SNAPSHOT = datetime(2026, 2, 1, 12, tzinfo=UTC)


class _SyntheticKeyStore:
    def __init__(
        self,
        key: bytes = b"\x8a" * 32,
        *,
        existing_key_available: bool = True,
    ) -> None:
        self.key = key
        self.existing_key = key if existing_key_available else None
        self.create_calls = 0
        self.load_calls = 0

    def load_existing_key(self) -> bytes | None:
        self.load_calls += 1
        existing = self.existing_key
        assert existing is None or isinstance(existing, bytes)
        return existing

    def get_or_create_key(self) -> bytes:
        self.create_calls += 1
        return self.key


def _initialize_synthetic_database(path: str, key: bytes) -> bool:
    EncryptedDatabase(
        Path(path),
        key_store=_SyntheticKeyStore(key),
    ).initialize()
    return True


def _account(
    *,
    current_balance: str | None = "1200.00",
    display_balance: str | None = "1200.00",
) -> SyncAccountRecord:
    return SyncAccountRecord(
        id="account-1",
        name="Synthetic Checking",
        type_name="depository",
        type_display="Depository",
        subtype_name="checking",
        subtype_display="Checking",
        institution_name="Synthetic Bank",
        current_balance=current_balance,
        display_balance=display_balance,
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
        updated_at="2026-01-31T00:00:00Z",
        display_last_updated_at="2026-02-01T11:00:00Z",
    )


def _category() -> SyncCategoryRecord:
    return SyncCategoryRecord(
        id="category-1",
        name="Synthetic Groceries",
        order=10,
        system_category=None,
        is_system_category=False,
        is_disabled=False,
        group_id="group-1",
        group_name="Synthetic Essentials",
        group_type="expense",
        created_at="2025-01-01T00:00:00Z",
        updated_at="2026-01-01T00:00:00Z",
    )


def _transaction(
    *,
    amount: str = "-42.50",
    category_id: str | None = "category-1",
) -> SyncTransactionRecord:
    return SyncTransactionRecord(
        id="transaction-1",
        date="2026-01-15",
        amount=amount,
        account_id="account-1",
        account_name="Synthetic Checking",
        merchant_id="merchant-1",
        merchant_name="Synthetic Market",
        statement_name="SYNTHETIC MARKET",
        category_id=category_id,
        category_name="Synthetic Groceries",
        is_pending=False,
        is_recurring=False,
        is_split_transaction=False,
        hide_from_reports=False,
        needs_review=False,
        review_status=None,
        created_at="2026-01-15T12:00:00Z",
        updated_at="2026-01-15T12:00:00Z",
        tags=(SyncTransactionTag(id="tag-1", name="Synthetic Shared"),),
    )


def _holding(
    *,
    total_value: str = "1000.00",
) -> SyncHoldingRecord:
    return SyncHoldingRecord(
        id="holding-1",
        account_id="account-1",
        security_id="security-1",
        name="Synthetic Index Fund",
        ticker="SIF",
        security_type="mutual_fund",
        security_type_display="Mutual Fund",
        quantity="10.00",
        basis="900.00",
        total_value=total_value,
        current_price="100.00",
        price_updated_at="2026-02-01T11:00:00Z",
        one_day_change_dollars="5.00",
        one_day_change_percent="0.50",
        is_manual=False,
        last_synced_at="2026-02-01T11:00:00Z",
    )


def _reconciliation(
    *,
    account_count: int = 1,
    category_count: int = 1,
    holding_count: int = 0,
    transaction_count: int = 1,
) -> tuple[SyncEntityCounts, ...]:
    return (
        SyncEntityCounts(
            entity_kind="account",
            reported_count=account_count,
            fetched_count=account_count,
            unique_count=account_count,
            page_count=1,
            reconciled=True,
        ),
        SyncEntityCounts(
            entity_kind="category",
            reported_count=category_count,
            fetched_count=category_count,
            unique_count=category_count,
            page_count=1,
            reconciled=True,
        ),
        SyncEntityCounts(
            entity_kind="holding",
            reported_count=holding_count,
            fetched_count=holding_count,
            unique_count=holding_count,
            page_count=1 if holding_count else 0,
            reconciled=True,
        ),
        SyncEntityCounts(
            entity_kind="transaction",
            reported_count=transaction_count,
            fetched_count=transaction_count,
            unique_count=transaction_count,
            page_count=1,
            reconciled=True,
        ),
    )


@pytest.fixture
def repository(
    tmp_path: Path,
) -> tuple[StorageRepository, EncryptedDatabase, _SyntheticKeyStore]:
    key_store = _SyntheticKeyStore()
    database = EncryptedDatabase(tmp_path / "private" / "money.db", key_store=key_store)
    database.initialize()
    return StorageRepository(database), database, key_store


def _begin(repository: StorageRepository, *, snapshot: datetime = SNAPSHOT) -> str:
    return repository.begin_run(
        kind="full",
        range_start=START,
        range_end=END,
        snapshot_at=snapshot,
    ).run_id


def test_two_publications_are_idempotent_and_keep_one_balance_per_run(
    repository: tuple[StorageRepository, EncryptedDatabase, _SyntheticKeyStore],
) -> None:
    store, database, key_store = repository
    account = _account()
    category = _category()
    transaction = _transaction()

    first_run = _begin(store)
    first = store.publish(
        first_run,
        accounts=(account,),
        categories=(category,),
        transactions=(transaction,),
        reconciliation=_reconciliation(),
    )
    second_run = _begin(store, snapshot=SNAPSHOT + timedelta(hours=1))
    second = store.publish(
        second_run,
        accounts=(account,),
        categories=(category,),
        transactions=(transaction,),
        reconciliation=_reconciliation(),
    )

    assert first.status == "succeeded"
    assert second.status == "succeeded"
    assert {count.entity_kind: count.unchanged_count for count in second.counts} == {
        "account": 1,
        "balance_snapshot": 0,
        "category": 1,
        "category_group": 1,
        "holding": 0,
        "tag": 1,
        "transaction": 1,
    }
    assert {count.entity_kind: count.inserted_count for count in second.counts}[
        "balance_snapshot"
    ] == 1

    with database.connection() as connection:
        assert connection.execute("SELECT count(*) FROM accounts").fetchone()[0] == 1
        assert connection.execute("SELECT count(*) FROM categories").fetchone()[0] == 1
        assert connection.execute("SELECT count(*) FROM category_groups").fetchone()[0] == 1
        assert connection.execute("SELECT count(*) FROM tags").fetchone()[0] == 1
        assert connection.execute("SELECT count(*) FROM transactions").fetchone()[0] == 1
        assert (
            connection.execute("SELECT count(*) FROM account_balance_snapshots").fetchone()[0] == 2
        )
        assert connection.execute("SELECT count(*) FROM source_records").fetchone()[0] == 6
    assert key_store.create_calls == 1
    assert key_store.load_calls >= 1


def test_changed_transaction_adds_only_one_source_version(
    repository: tuple[StorageRepository, EncryptedDatabase, _SyntheticKeyStore],
) -> None:
    store, database, _ = repository
    first_run = _begin(store)
    store.publish(
        first_run,
        accounts=(_account(),),
        categories=(_category(),),
        transactions=(_transaction(),),
        reconciliation=_reconciliation(),
    )

    second_run = _begin(store, snapshot=SNAPSHOT + timedelta(hours=1))
    status = store.publish(
        second_run,
        accounts=(_account(),),
        categories=(_category(),),
        transactions=(_transaction(amount="-45.00"),),
        reconciliation=_reconciliation(),
    )
    transaction_count = next(count for count in status.counts if count.entity_kind == "transaction")

    assert transaction_count.updated_count == 1
    with database.connection() as connection:
        assert (
            connection.execute(
                """
            SELECT count(*)
            FROM source_records
            WHERE entity_kind = 'transaction'
            """
            ).fetchone()[0]
            == 2
        )
        assert (
            connection.execute(
                "SELECT amount FROM transactions WHERE transaction_id = 'transaction-1'"
            ).fetchone()[0]
            == "-45.00"
        )


def test_holdings_are_versioned_idempotently_and_missing_is_reversible(
    repository: tuple[StorageRepository, EncryptedDatabase, _SyntheticKeyStore],
) -> None:
    store, database, _ = repository
    first_run = _begin(store)
    first = store.publish(
        first_run,
        accounts=(_account(),),
        categories=(_category(),),
        holdings=(_holding(),),
        transactions=(_transaction(),),
        reconciliation=_reconciliation(holding_count=1),
    )
    second_run = _begin(store, snapshot=SNAPSHOT + timedelta(hours=1))
    second = store.publish(
        second_run,
        accounts=(_account(),),
        categories=(_category(),),
        holdings=(_holding(),),
        transactions=(_transaction(),),
        reconciliation=_reconciliation(holding_count=1),
    )
    third_run = _begin(store, snapshot=SNAPSHOT + timedelta(hours=2))
    third = store.publish(
        third_run,
        accounts=(_account(),),
        categories=(_category(),),
        holdings=(_holding(total_value="1100.00"),),
        transactions=(_transaction(),),
        reconciliation=_reconciliation(holding_count=1),
    )
    fourth_run = _begin(store, snapshot=SNAPSHOT + timedelta(hours=3))
    fourth = store.publish(
        fourth_run,
        accounts=(_account(),),
        categories=(_category(),),
        holdings=(),
        transactions=(_transaction(),),
        reconciliation=_reconciliation(holding_count=0),
    )

    first_holding = next(count for count in first.counts if count.entity_kind == "holding")
    second_holding = next(count for count in second.counts if count.entity_kind == "holding")
    third_holding = next(count for count in third.counts if count.entity_kind == "holding")
    fourth_holding = next(count for count in fourth.counts if count.entity_kind == "holding")
    assert first_holding.inserted_count == 1
    assert second_holding.unchanged_count == 1
    assert third_holding.updated_count == 1
    assert fourth_holding.missing_count == 1

    with database.connection() as connection:
        row = connection.execute(
            """
            SELECT total_value, last_seen_run_id, missing_since_run_id
            FROM holdings
            WHERE holding_id = 'holding-1'
            """
        ).fetchone()
        assert row is not None
        assert tuple(row) == ("1100.00", third_run, fourth_run)
        assert connection.execute("SELECT count(*) FROM holding_source_records").fetchone()[0] == 2


def test_reverting_a_record_creates_a_new_audit_version(
    repository: tuple[StorageRepository, EncryptedDatabase, _SyntheticKeyStore],
) -> None:
    store, database, _ = repository
    for offset, amount in enumerate(("-42.50", "-45.00", "-42.50")):
        run_id = _begin(store, snapshot=SNAPSHOT + timedelta(hours=offset))
        store.publish(
            run_id,
            accounts=(_account(),),
            categories=(_category(),),
            transactions=(_transaction(amount=amount),),
            reconciliation=_reconciliation(),
        )

    with database.connection() as connection:
        assert (
            connection.execute(
                """
                SELECT count(*)
                FROM source_records
                WHERE entity_kind = 'transaction'
                """
            ).fetchone()[0]
            == 3
        )


def test_missing_balance_and_unknown_category_become_quality_issues(
    repository: tuple[StorageRepository, EncryptedDatabase, _SyntheticKeyStore],
) -> None:
    store, database, _ = repository
    run_id = _begin(store)
    status = store.publish(
        run_id,
        accounts=(_account(current_balance=None, display_balance=None),),
        categories=(_category(),),
        transactions=(_transaction(category_id="category-not-in-catalog"),),
        reconciliation=_reconciliation(),
    )

    assert status.status == "succeeded"
    snapshots = next(count for count in status.counts if count.entity_kind == "balance_snapshot")
    assert snapshots.unique_count == 0
    with database.connection() as connection:
        assert (
            connection.execute("SELECT count(*) FROM account_balance_snapshots").fetchone()[0] == 0
        )
        issue_codes = {
            row[0]
            for row in connection.execute(
                "SELECT issue_code FROM data_quality_issues WHERE status = 'open'"
            ).fetchall()
        }
    assert {"account_balance_missing", "transaction_category_missing"} <= issue_codes


def test_absent_managed_quality_issue_is_resolved_by_next_full_run(
    repository: tuple[StorageRepository, EncryptedDatabase, _SyntheticKeyStore],
) -> None:
    store, database, _ = repository
    first_run = _begin(store)
    store.publish(
        first_run,
        accounts=(_account(),),
        categories=(_category(),),
        transactions=(_transaction(category_id=None),),
        reconciliation=_reconciliation(),
        issues=(
            DataQualityIssue(
                issue_code="transaction_missing_category",
                entity_kind="transaction",
                source_id="transaction-1",
                scope_start=date(2026, 1, 15),
                scope_end=date(2026, 1, 15),
            ),
        ),
    )

    second_run = _begin(store, snapshot=SNAPSHOT + timedelta(hours=1))
    store.publish(
        second_run,
        accounts=(_account(),),
        categories=(_category(),),
        transactions=(_transaction(),),
        reconciliation=_reconciliation(),
    )

    with database.connection() as connection:
        row = connection.execute(
            """
            SELECT status, resolved_run_id
            FROM data_quality_issues
            WHERE issue_code = 'transaction_missing_category'
            """
        ).fetchone()
    assert row is not None
    assert tuple(row) == ("resolved", second_run)


def test_bad_reconciliation_cannot_partially_publish(
    repository: tuple[StorageRepository, EncryptedDatabase, _SyntheticKeyStore],
) -> None:
    store, database, _ = repository
    run_id = _begin(store)

    with pytest.raises(ReconciliationError):
        store.publish(
            run_id,
            accounts=(_account(),),
            categories=(_category(),),
            transactions=(_transaction(),),
            reconciliation=_reconciliation(transaction_count=2),
        )

    assert store.latest_status() is not None
    assert store.latest_status().status == "fetching"  # type: ignore[union-attr]
    store.mark_failed(run_id, failure_code="reconciliation_failed")
    with database.connection() as connection:
        assert connection.execute("SELECT count(*) FROM transactions").fetchone()[0] == 0
        assert connection.execute("SELECT count(*) FROM source_records").fetchone()[0] == 0


def test_reconciled_flag_cannot_override_mismatched_source_counts(
    repository: tuple[StorageRepository, EncryptedDatabase, _SyntheticKeyStore],
) -> None:
    store, _, _ = repository
    run_id = _begin(store)
    counts = list(_reconciliation())
    counts[-1] = replace(
        counts[-1],
        reported_count=2,
        fetched_count=1,
        unique_count=1,
        reconciled=True,
    )

    with pytest.raises(ReconciliationError):
        store.publish(
            run_id,
            accounts=(_account(),),
            categories=(_category(),),
            transactions=(_transaction(),),
            reconciliation=counts,
        )


def test_latest_successful_status_survives_a_newer_failed_run(
    repository: tuple[StorageRepository, EncryptedDatabase, _SyntheticKeyStore],
) -> None:
    store, _, _ = repository
    successful_run = _begin(store)
    store.publish(
        successful_run,
        accounts=(_account(),),
        categories=(_category(),),
        transactions=(_transaction(),),
        reconciliation=_reconciliation(),
    )
    failed_run = _begin(store, snapshot=SNAPSHOT + timedelta(hours=1))
    store.mark_failed(failed_run, failure_code="upstream_timeout")

    assert store.latest_status() is not None
    assert store.latest_status().run_id == failed_run  # type: ignore[union-attr]
    assert store.latest_successful_status() is not None
    assert store.latest_successful_status().run_id == successful_run  # type: ignore[union-attr]


def test_interrupted_run_is_abandoned_and_must_restart(
    repository: tuple[StorageRepository, EncryptedDatabase, _SyntheticKeyStore],
) -> None:
    store, _, _ = repository
    run_id = _begin(store)

    assert store.recover_interrupted_runs(stale_before=datetime.now(UTC) + timedelta(days=1)) == 1
    status = store.latest_status()
    assert status is not None
    assert status.run_id == run_id
    assert status.status == "abandoned"
    assert status.failure_code == "interrupted"


def test_second_active_run_is_refused_with_a_distinct_error(
    repository: tuple[StorageRepository, EncryptedDatabase, _SyntheticKeyStore],
) -> None:
    store, _, _ = repository
    _begin(store)

    with pytest.raises(SyncAlreadyRunningError):
        _begin(store, snapshot=SNAPSHOT + timedelta(hours=1))


def test_applied_migration_hash_is_verified(
    repository: tuple[StorageRepository, EncryptedDatabase, _SyntheticKeyStore],
) -> None:
    _, database, _ = repository
    with database.connection() as connection:
        connection.execute(
            "UPDATE schema_migrations SET migration_sha256 = ? WHERE version = 1",
            (b"\x00" * 32,),
        )

    with pytest.raises(MigrationError):
        database.initialize()


def test_missing_required_table_is_detected_at_schema_head(
    repository: tuple[StorageRepository, EncryptedDatabase, _SyntheticKeyStore],
) -> None:
    _, database, _ = repository
    with database.connection() as connection:
        connection.execute("DROP TABLE transaction_tags")

    with pytest.raises(MigrationError):
        database.initialize()


def test_repository_connection_rejects_a_missing_required_index(
    repository: tuple[StorageRepository, EncryptedDatabase, _SyntheticKeyStore],
) -> None:
    _, database, _ = repository
    with database.connection() as connection:
        connection.execute("DROP INDEX sync_runs_one_active")

    with pytest.raises(MigrationError):
        StorageRepository(database).latest_status()


def test_integrity_runs_before_migration_for_every_connection_and_after_initialize(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observations: list[bool] = []
    original_verify = EncryptedDatabase._verify_integrity

    def tracking_verify(connection: sqlcipher.Connection) -> None:
        schema_exists = (
            connection.execute(
                """
                SELECT 1
                FROM sqlite_schema
                WHERE type = 'table' AND name = 'schema_migrations'
                """
            ).fetchone()
            is not None
        )
        observations.append(schema_exists)
        original_verify(connection)

    monkeypatch.setattr(
        EncryptedDatabase,
        "_verify_integrity",
        staticmethod(tracking_verify),
    )
    database = EncryptedDatabase(
        tmp_path / "private" / "money.db",
        key_store=_SyntheticKeyStore(),
    )
    database.initialize()
    assert observations == [False, True]

    with database.connection():
        pass
    assert observations == [False, True, True]


def test_foreign_key_corruption_is_detected_before_migration(
    repository: tuple[StorageRepository, EncryptedDatabase, _SyntheticKeyStore],
) -> None:
    _, database, _ = repository
    with database.connection() as connection:
        connection.execute("PRAGMA foreign_keys = OFF")
        # If migrations ran before integrity, this mismatch would raise
        # MigrationError first. The corrupted FK must remain the first failure.
        connection.execute("PRAGMA user_version = 0")
        connection.execute(
            """
            INSERT INTO sync_runs (
                run_id, kind, status, range_start, range_end, snapshot_at,
                started_at, heartbeat_at, finished_at, retry_of_run_id,
                schema_version, failure_code
            ) VALUES (
                'synthetic-corrupt-run', 'full', 'failed',
                '2026-01-01', '2026-01-31', '2026-02-01T00:00:00Z',
                '2026-02-01T00:00:00Z', '2026-02-01T00:00:00Z',
                '2026-02-01T00:00:00Z', 'missing-parent-run', 1,
                'synthetic_failure'
            )
            """
        )

    with pytest.raises(DatabaseUnavailableError):
        StorageRepository(database).latest_status()
    with pytest.raises(DatabaseUnavailableError):
        database.initialize()


def test_data_quality_issue_repr_and_contract_do_not_expose_details() -> None:
    issue = DataQualityIssue(
        issue_code="transaction_missing_category",
        entity_kind="transaction",
        source_id="sensitive-source-id",
        safe_details={"fetched_count": 1},
    )

    rendered = repr(issue)
    assert "sensitive-source-id" not in rendered
    assert "fetched_count" not in rendered
    assert "transaction_missing_category" in rendered

    with pytest.raises(RepositoryError):
        StorageRepository._validate_issues(
            (
                DataQualityIssue(
                    issue_code="unmanaged_issue",
                ),
            )
        )
    with pytest.raises(RepositoryError):
        StorageRepository._validate_issues(
            (
                DataQualityIssue(
                    issue_code="transaction_missing_category",
                    safe_details={"unsafe_text": "not-allowed"},  # type: ignore[dict-item]
                ),
            )
        )


def test_encrypted_database_rejects_a_wrong_key_and_has_private_permissions(
    tmp_path: Path,
) -> None:
    database_path = tmp_path / "private" / "money.db"
    database = EncryptedDatabase(
        database_path,
        key_store=_SyntheticKeyStore(b"\x21" * 32),
    )
    database.initialize()

    ciphertext = database_path.read_bytes()
    assert not ciphertext.startswith(b"SQLite format 3\x00")
    assert b"sync_runs" not in ciphertext
    assert S_IMODE(database_path.stat().st_mode) == 0o600
    assert S_IMODE(database_path.parent.stat().st_mode) == 0o700
    lock_path = database_path.with_suffix(f"{database_path.suffix}.init.lock")
    assert S_IMODE(lock_path.stat().st_mode) == 0o600
    assert not Path(f"{database_path}-wal").exists()
    assert not Path(f"{database_path}-shm").exists()

    wrong_key_database = EncryptedDatabase(
        database_path,
        key_store=_SyntheticKeyStore(b"\x22" * 32),
    )
    with pytest.raises(DatabaseUnavailableError):
        wrong_key_database.initialize()


def test_existing_database_never_creates_a_replacement_key(
    tmp_path: Path,
) -> None:
    database_path = tmp_path / "private" / "money.db"
    original_store = _SyntheticKeyStore(b"\x31" * 32)
    EncryptedDatabase(database_path, key_store=original_store).initialize()

    missing_store = _SyntheticKeyStore(
        b"\x32" * 32,
        existing_key_available=False,
    )
    with pytest.raises(DatabaseKeyError):
        EncryptedDatabase(database_path, key_store=missing_store).initialize()

    assert missing_store.load_calls == 1
    assert missing_store.create_calls == 0


def test_default_key_store_is_bound_to_the_exact_database_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from monarch_lens.storage import keychain

    database_path = tmp_path / "private" / "money.db"
    observed_paths: list[Path] = []

    class PathBoundKeyStore:
        def __init__(self, path: Path) -> None:
            observed_paths.append(path)

        @staticmethod
        def load_existing_key() -> bytes:
            return b"\x39" * 32

        @staticmethod
        def get_or_create_key() -> bytes:
            return b"\x39" * 32

    monkeypatch.setattr(keychain, "DatabaseKeyStore", PathBoundKeyStore)
    database = EncryptedDatabase(database_path)
    database.initialize()
    with database.connection():
        pass

    assert observed_paths == [database_path.absolute()]


def test_concurrent_first_open_uses_one_encrypted_database(
    tmp_path: Path,
) -> None:
    database_path = tmp_path / "private" / "money.db"
    key = b"\x41" * 32
    context = multiprocessing.get_context("spawn")
    with ProcessPoolExecutor(max_workers=2, mp_context=context) as executor:
        futures = [
            executor.submit(_initialize_synthetic_database, str(database_path), key)
            for _ in range(2)
        ]
        assert [future.result(timeout=20) for future in futures] == [True, True]

    database = EncryptedDatabase(
        database_path,
        key_store=_SyntheticKeyStore(key),
    )
    database.initialize()
    with database.connection() as connection:
        assert connection.execute("SELECT count(*) FROM schema_migrations").fetchone()[0] == 4


@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
def test_database_rejects_unsafe_sidecar_symlinks(
    tmp_path: Path,
    suffix: str,
) -> None:
    database_path = tmp_path / "private" / "money.db"
    database = EncryptedDatabase(
        database_path,
        key_store=_SyntheticKeyStore(),
    )
    database.initialize()
    sidecar_path = Path(f"{database_path}{suffix}")
    target = tmp_path / "synthetic-target"
    target.write_text("synthetic", encoding="utf-8")
    sidecar_path.symlink_to(target)

    with pytest.raises(DatabaseUnavailableError):
        database.initialize()


@pytest.mark.parametrize("suffix", ["-wal", "-shm"])
def test_database_rejects_unexpected_wal_sidecars(
    tmp_path: Path,
    suffix: str,
) -> None:
    database_path = tmp_path / "private" / "money.db"
    database = EncryptedDatabase(
        database_path,
        key_store=_SyntheticKeyStore(),
    )
    database.initialize()
    Path(f"{database_path}{suffix}").write_bytes(b"synthetic-sidecar")

    with pytest.raises(DatabaseUnavailableError):
        database.initialize()


def test_database_initialization_lock_does_not_follow_symlinks(
    tmp_path: Path,
) -> None:
    database_path = tmp_path / "private" / "money.db"
    database_path.parent.mkdir()
    lock_path = database_path.with_suffix(f"{database_path.suffix}.init.lock")
    target = tmp_path / "synthetic-lock-target"
    target.write_text("synthetic", encoding="utf-8")
    lock_path.symlink_to(target)

    with pytest.raises(DatabaseUnavailableError):
        EncryptedDatabase(
            database_path,
            key_store=_SyntheticKeyStore(),
        ).initialize()


def test_encrypted_database_rejects_invalid_keys_and_symlinked_paths(
    tmp_path: Path,
) -> None:
    invalid_key_database = EncryptedDatabase(
        tmp_path / "private" / "invalid.db",
        key_store=_SyntheticKeyStore(b"too-short"),
    )
    with pytest.raises(DatabaseKeyError):
        invalid_key_database.initialize()

    actual_directory = tmp_path / "actual"
    actual_directory.mkdir()
    linked_directory = tmp_path / "linked"
    linked_directory.symlink_to(actual_directory, target_is_directory=True)
    symlink_database = EncryptedDatabase(
        linked_directory / "money.db",
        key_store=_SyntheticKeyStore(),
    )
    with pytest.raises(DatabaseUnavailableError):
        symlink_database.initialize()


def test_schema_cache_reuses_only_attested_ddl(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from monarch_lens.storage import database as module

    calls = []
    attest = module.attest_schema

    def counted(connection: sqlcipher.Connection) -> None:
        calls.append(True)
        attest(connection)

    monkeypatch.setattr(module, "attest_schema", counted)
    db = EncryptedDatabase(tmp_path / "ledger" / "temp.db", key_store=_SyntheticKeyStore())
    for _ in range(3):
        with db.connection():
            pass
    assert len(calls) == 1
    db.initialize()
    assert len(calls) == 2
    with db.connection() as conn:
        schema_version = conn.execute("PRAGMA schema_version").fetchone()[0]
        conn.execute("CREATE TABLE unauthorized (value INTEGER)")
        conn.execute(f"PRAGMA schema_version = {schema_version}")
    with pytest.raises(MigrationError), db.connection():
        pytest.fail("Changed DDL must invalidate the cache even with a reused schema version")


@pytest.mark.parametrize("gap", [False, True])
def test_snapshot_one_connection_preserves_only_contiguous_successes(
    repository: tuple[StorageRepository, EncryptedDatabase, _SyntheticKeyStore],
    monkeypatch: pytest.MonkeyPatch,
    gap: bool,
) -> None:
    from monarch_lens.analytics import AnalyticsRepository

    store, db, keys = repository
    start = date(2024, 2, 1)
    first = store.begin_run(
        kind="full",
        range_start=start,
        range_end=date(2025, 11, 30) if gap else END,
        snapshot_at=SNAPSHOT,
    )
    store.publish(
        first.run_id,
        accounts=(_account(),),
        categories=(_category(),),
        transactions=(replace(_transaction(), date="2024-02-10"),),
        reconciliation=_reconciliation(),
    )
    failed = store.begin_run(kind="full", range_start=start, range_end=END, snapshot_at=SNAPSHOT)
    store.mark_failed(failed.run_id, failure_code="upstream_timeout")
    last = _begin(store, snapshot=SNAPSHOT + timedelta(hours=2))
    store.publish(
        last,
        accounts=(_account(),),
        categories=(_category(),),
        transactions=(),
        reconciliation=_reconciliation(transaction_count=0),
    )
    repository_view = AnalyticsRepository(db)
    original = repository_view._sync_repository.read_status

    def status(connection: sqlcipher.Connection, **kwargs: object):
        assert connection.in_transaction
        return original(connection, **kwargs)

    monkeypatch.setattr(repository_view._sync_repository, "read_status", status)
    opens = keys.load_calls
    snapshot = repository_view.load_snapshot(months=24)
    assert keys.load_calls == opens + 1
    assert snapshot.sync_status.run_id == last
    assert snapshot.range_start == (START if gap else start)
    assert len(snapshot.transactions) == (0 if gap else 1)
    assert repository_view.load_snapshot(months=1).range_start == START


def test_legacy_proposal_rows_are_filtered_before_deserialization(
    repository: tuple[StorageRepository, EncryptedDatabase, _SyntheticKeyStore],
) -> None:
    from monarch_lens.proposals import ProposalRepository

    _, db, _ = repository
    with db.connection() as conn:
        conn.execute("""INSERT INTO proposals VALUES(
          'legacy','category','draft','2026-01-01','2026-01-02','2026-01-01',
          '2026-01-01','legacy',zeroblob(32),'{}')""")
    proposals = ProposalRepository(db)
    assert proposals.get("legacy") is None
    assert proposals.list() == ()
