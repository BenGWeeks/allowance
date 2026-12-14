import asyncio
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from uuid import uuid4

from lnbits.db import POSTGRES, SQLITE
from lnbits.extensions.allowance import crud, migrations
from lnbits.extensions.allowance.models import CreateAllowanceData
from lnbits.settings import settings


class DatabaseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        if crud.db.type == POSTGRES:
            if (
                os.environ.get("ALLOWANCE_POSTGRES_TEST") != "1"
                or os.environ.get("LNBITS_DATABASE_URL")
                != "postgres://allowance_tests@allowance-postgres-test:5432/allowance_tests"
            ):
                raise RuntimeError(
                    "PostgreSQL tests require the disposable test container"
                )
            self.database = crud.AllowanceDatabase(
                "ext_allowance_regression_" + uuid4().hex
            )
        elif crud.db.type == SQLITE:
            folder = tempfile.TemporaryDirectory(prefix="allowance-regression-")
            self.addCleanup(folder.cleanup)
            with patch.object(settings, "lnbits_data_folder", folder.name):
                self.database = crud.AllowanceDatabase("ext_allowance_regression")
        else:
            raise RuntimeError("Unsupported regression database")
        patcher = patch.object(crud, "db", self.database)
        patcher.start()
        self.addCleanup(patcher.stop)
        if self.database.type == POSTGRES:
            zone = await self.database.fetchone(
                "SELECT current_setting('TimeZone') AS zone"
            )
            self.assertEqual(zone["zone"], "America/New_York")
        await migrations.m001_initial(self.database)
        await migrations.m002_namespace_postgres_table(self.database)
        await migrations.m002_namespace_postgres_table(self.database)
        await migrations.m003_namespace_cockroach_table(self.database)
        await migrations.m004_pending_payment(self.database)
        await migrations.m005_allowance_revision(self.database)
        await migrations.m006_operational_history(self.database)
        await migrations.m007_retry_and_local_schedule(self.database)
        await migrations.m008_payment_logs(self.database)
        await migrations.m009_occurrence_retries(self.database)
        await migrations.m010_sweep(self.database)

    async def asyncTearDown(self):
        if self.database.type == POSTGRES:
            await self.database.execute(f"DROP SCHEMA {self.database.schema} CASCADE")
        await self.database.engine.dispose()

    async def test_persisted_schedule_and_error_tracking(self):
        start = datetime(2026, 1, 31, 9, tzinfo=timezone.utc)
        data = CreateAllowanceData(
            name="Database regression",
            wallet="test-wallet",
            lightning_address="recipient@example.invalid",
            amount=1,
            start_datetime=start,
            next_payment_date=start,
            frequency_type="monthly",
            memo="Test",
        )
        created = await crud.create_allowance(data)
        loaded = await crud.get_allowance(created.id)
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded.start_datetime, start)
        data.id = created.id
        data.end_datetime = start + timedelta(days=365)
        await crud.update_allowance(data)
        loaded = await crud.get_allowance(created.id)
        self.assertEqual(loaded.end_datetime, data.end_datetime)
        self.assertEqual(loaded.start_datetime, start)
        next_date = start + timedelta(days=28)
        await crud.update_next_payment_date(created.id, next_date)
        loaded = await crud.get_allowance(created.id)
        self.assertEqual(loaded.next_payment_date, next_date)
        await crud.update_allowance_error(
            loaded, "Temporary failure", int(start.timestamp())
        )
        loaded = await crud.get_allowance(created.id)
        self.assertEqual(loaded.last_error, "Temporary failure")
        self.assertEqual(loaded.last_error_time, start)
        await crud.update_allowance_success(loaded, int(next_date.timestamp()))
        loaded = await crud.get_allowance(created.id)
        self.assertIsNone(loaded.last_error)
        self.assertEqual(loaded.last_success_time, next_date)
        self.assertEqual(len(await crud.get_allowances(["test-wallet"])), 1)
        self.assertEqual(await crud.get_allowances(["other-wallet"]), [])
        # Only one concurrent caller can own an occurrence. A persisted guard
        # survives reload and stale completion cannot release someone else's hash.
        self.assertTrue(await crud.claim_payment(loaded, "payment-one"))
        self.assertFalse(await crud.claim_payment(loaded, "payment-two"))
        pending = await crud.get_allowance(created.id)
        self.assertEqual(pending.pending_payment_hash, "payment-one")
        await crud.finish_payment_attempt(loaded, next_date + timedelta(days=1))
        self.assertEqual(
            (await crud.get_allowance(created.id)).pending_payment_hash, "payment-one"
        )
        await crud.finish_payment_attempt(pending, next_date + timedelta(days=1))
        finished = await crud.get_allowance(created.id)
        self.assertIsNone(finished.pending_payment_hash)
        self.assertEqual(finished.next_payment_date, next_date + timedelta(days=1))
        self.assertFalse(await crud.claim_payment(pending, "stale-occurrence"))
        await crud.deactivate_allowance(created.id)
        self.assertEqual(await crud.get_all_active_allowances(), [])
        await crud.delete_allowance(created.id)
        self.assertIsNone(await crud.get_allowance(created.id))

    async def test_edits_and_claims_cannot_use_stale_state(self):
        now = datetime.now(timezone.utc).replace(microsecond=0)
        created = await crud.create_allowance(
            CreateAllowanceData(
                name="Race",
                wallet="wallet",
                lightning_address="test@example.invalid",
                amount=1,
                start_datetime=now - timedelta(days=1),
                next_payment_date=now,
                frequency_type="weekly",
                memo="",
            )
        )
        stale = CreateAllowanceData(**created.model_dump())
        future = now + timedelta(days=7)
        await crud.finish_payment_attempt(created, future)
        stale.name = "Renamed"
        with self.assertRaises(crud.AllowanceConflictError):
            await crud.update_allowance(stale)
        current = await crud.get_allowance(created.id)
        self.assertEqual(current.next_payment_date, future)
        edited = CreateAllowanceData(**current.model_dump())
        edited.next_payment_date = now  # editable updates must ignore this field
        edited.name = "Renamed"
        updated = await crud.update_allowance(edited)
        self.assertEqual(updated.next_payment_date, future)
        self.assertFalse(await crud.claim_payment(current, "stale-edit"))
        await crud.deactivate_allowance(created.id)
        paused = await crud.get_allowance(created.id)
        self.assertFalse(await crud.claim_payment(paused, "paused"))
        self.assertFalse(await crud.claim_payment(updated, "stale-active"))

    async def test_stale_expiry_cannot_deactivate_an_edited_allowance(self):
        now = datetime.now(timezone.utc).replace(microsecond=0)
        allowance = await crud.create_allowance(
            CreateAllowanceData(
                name="Expiry race",
                wallet="wallet",
                lightning_address="test@example.invalid",
                amount=1,
                start_datetime=now,
                next_payment_date=now,
                frequency_type="weekly",
                memo="",
            )
        )
        edit = CreateAllowanceData(**allowance.model_dump())
        edit.end_datetime = now + timedelta(days=7)
        current = await crud.update_allowance(edit)
        await crud.deactivate_allowance(allowance.id, revision=allowance.revision)
        self.assertTrue((await crud.get_allowance(allowance.id)).active)
        await crud.deactivate_allowance(current.id, revision=current.revision)
        self.assertFalse((await crud.get_allowance(current.id)).active)

    async def test_stale_payment_metadata_cannot_overwrite_a_new_occurrence(self):
        start = datetime(2020, 1, 1, tzinfo=timezone.utc)
        original = await crud.create_allowance(
            CreateAllowanceData(
                name="Reconciliation race",
                wallet="wallet",
                amount=1,
                lightning_address="test@example.invalid",
                start_datetime=start,
                next_payment_date=start,
                frequency_type="weekly",
                memo="",
            )
        )
        self.assertTrue(await crud.claim_payment(original, "first-hash"))
        self.assertFalse(
            await crud.update_allowance_error(original, "Pre-claim error", 1)
        )
        old = await crud.get_allowance(original.id)
        await crud.finish_payment_attempt(old, start + timedelta(days=7))
        current = await crud.get_allowance(original.id)
        self.assertTrue(await crud.claim_payment(current, "second-hash"))
        current = await crud.get_allowance(original.id)
        self.assertTrue(await crud.update_allowance_success(current, 2000))
        self.assertTrue(
            await crud.update_allowance_error(current, "Current error", 2001)
        )
        self.assertFalse(await crud.update_allowance_success(old, 1000))
        self.assertFalse(await crud.update_allowance_error(old, "Stale error", 1001))
        old.pending_payment_hash = current.pending_payment_hash
        self.assertFalse(await crud.update_allowance_success(old, 1000))
        loaded = await crud.get_allowance(original.id)
        self.assertEqual(int(loaded.last_success_time.timestamp()), 2000)
        self.assertEqual(loaded.last_error, "Current error")
        self.assertEqual(int(loaded.last_error_time.timestamp()), 2001)

    async def test_history_commits_once_with_schedule_and_is_deleted_with_parent(self):
        start = datetime(2020, 1, 1, tzinfo=timezone.utc)
        allowance = await crud.create_allowance(
            CreateAllowanceData(
                name="History",
                wallet="wallet",
                lightning_address="test@example.invalid",
                amount=1,
                start_datetime=start,
                next_payment_date=start,
                frequency_type="weekly",
                memo="",
            )
        )
        self.assertTrue(await crud.claim_payment(allowance, "history-hash"))
        allowance.pending_payment_hash = "history-hash"
        next_date = datetime(2090, 1, 1, tzinfo=timezone.utc)
        await crud.finish_payment_attempt(allowance, next_date, True)
        await crud.finish_payment_attempt(allowance, next_date, True)
        history = await crud.get_payment_history(allowance.id)
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["outcome"], "succeeded")
        self.assertEqual(history[0]["payment_hash"], "history-hash")
        self.assertEqual(history[0]["scheduled_at"], int(start.timestamp()))
        await crud.delete_allowance(allowance.id)
        self.assertEqual(await crud.get_payment_history(allowance.id), [])

    async def test_heartbeat_persists(self):
        self.assertEqual((await crud.get_scheduler_health())["state"], "starting")
        await crud.record_scheduler_heartbeat("running")
        await crud.record_scheduler_heartbeat("healthy")
        health = await crud.get_scheduler_health()
        self.assertEqual(health["state"], "healthy")
        self.assertGreater(health["last_completed"], 0)

    async def history_fixture(self):
        start = datetime(2020, 1, 1, tzinfo=timezone.utc)
        allowance = await crud.create_allowance(
            CreateAllowanceData(
                name="Rollback",
                wallet="wallet",
                lightning_address="test@example.invalid",
                amount=1,
                start_datetime=start,
                next_payment_date=start,
                frequency_type="weekly",
                memo="",
            )
        )
        self.assertTrue(await crud.claim_payment(allowance, "rollback-hash"))
        return await crud.get_allowance(allowance.id)

    async def test_history_insert_failure_rolls_back_schedule_and_claim(self):
        allowance = await self.history_fixture()
        execute = crud.TransactionConnection.execute

        async def fail_history(connection, query, values=None):
            if "INSERT INTO" in query and "payment_history" in query:
                raise RuntimeError("Injected history failure")
            return await execute(connection, query, values)

        with patch.object(crud.TransactionConnection, "execute", fail_history):
            with self.assertRaisesRegex(RuntimeError, "Injected history"):
                await crud.finish_payment_attempt(
                    allowance, datetime(2090, 1, 1, tzinfo=timezone.utc), True
                )
        loaded = await crud.get_allowance(allowance.id)
        self.assertEqual(loaded.next_payment_date, allowance.next_payment_date)
        self.assertEqual(loaded.pending_payment_hash, allowance.pending_payment_hash)
        self.assertEqual(loaded.revision, allowance.revision)
        self.assertEqual(await crud.get_payment_history(allowance.id), [])

    async def test_delete_failure_preserves_allowance_and_history(self):
        allowance = await self.history_fixture()
        await crud.finish_payment_attempt(allowance, None, True)
        execute = crud.TransactionConnection.execute

        async def fail_parent(connection, query, values=None):
            if "DELETE FROM" in query and "maintable" in query:
                raise RuntimeError("Injected parent deletion failure")
            return await execute(connection, query, values)

        with patch.object(crud.TransactionConnection, "execute", fail_parent):
            with self.assertRaisesRegex(RuntimeError, "Injected parent"):
                await crud.delete_allowance(allowance.id)
        self.assertIsNotNone(await crud.get_allowance(allowance.id))
        self.assertEqual(len(await crud.get_payment_history(allowance.id)), 1)

    async def test_history_migration_failure_rolls_back_schema_and_can_retry(self):
        for table in ("payment_history", "scheduler_health"):
            await self.database.execute(
                f"DROP TABLE {self.database.references_schema}{table}"
            )
        execute = migrations._MigrationConnection.execute

        async def fail_seed(connection, query, values=None):
            if "INSERT INTO" in query and "scheduler_health" in query:
                raise RuntimeError("Injected migration seed failure")
            return await execute(connection, query, values)

        with patch.object(migrations._MigrationConnection, "execute", fail_seed):
            async with self.database.connect() as connection:
                with self.assertRaisesRegex(RuntimeError, "Injected migration"):
                    await migrations.m006_operational_history(connection)
        if self.database.type == POSTGRES:
            tables = await self.database.fetchall(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = :schema AND table_name IN "
                "('payment_history', 'scheduler_health')",
                {"schema": self.database.schema},
            )
        else:
            tables = await self.database.fetchall(
                "SELECT name FROM sqlite_master WHERE type = 'table' "
                "AND name IN ('payment_history', 'scheduler_health')"
            )
        self.assertEqual(tables, [])
        async with self.database.connect() as connection:
            await migrations.m006_operational_history(connection)
        self.assertEqual((await crud.get_scheduler_health())["state"], "starting")
        self.assertEqual(await crud.get_payment_history("missing"), [])

    async def test_schedule_migration_failure_rolls_back_columns_and_can_retry(self):
        columns = ("timezone_name", "retry_count", "retry_after", "retry_deadline")
        await self.database.execute(
            f"DROP TABLE {self.database.references_schema}wallet_limits"
        )
        for column in columns:
            await self.database.execute(
                f"ALTER TABLE {self.database.references_schema}maintable "
                f"DROP COLUMN {column}"
            )
        execute = migrations._MigrationConnection.execute

        async def fail_rewrite(connection, query, values=None):
            if query.startswith("UPDATE") and "start_datetime" in query:
                raise RuntimeError("Injected schedule migration failure")
            return await execute(connection, query, values)

        with patch.object(migrations._MigrationConnection, "execute", fail_rewrite):
            async with self.database.connect() as connection:
                with self.assertRaisesRegex(RuntimeError, "Injected schedule"):
                    await migrations.m007_retry_and_local_schedule(connection)
        if self.database.type == POSTGRES:
            rows = await self.database.fetchall(
                "SELECT column_name AS name FROM information_schema.columns "
                "WHERE table_schema = :schema AND table_name = 'maintable'",
                {"schema": self.database.schema},
            )
        else:
            rows = await self.database.fetchall("PRAGMA table_info(maintable)")
        self.assertFalse(set(columns) & {row["name"] for row in rows})
        async with self.database.connect() as connection:
            await migrations.m007_retry_and_local_schedule(connection)
        # Recreating wallet_limits also proves its failed CREATE was rolled back.
        await self.database.execute(
            f"SELECT timezone_name, retry_count, retry_after, retry_deadline "
            f"FROM {self.database.references_schema}maintable"
        )

    async def test_history_migration_retry_preserves_committed_data(self):
        allowance = await self.history_fixture()
        await crud.finish_payment_attempt(allowance, None, True)
        await crud.record_scheduler_heartbeat("healthy")
        before = await crud.get_scheduler_health()
        async with self.database.connect() as connection:
            await migrations.m006_operational_history(connection)
        self.assertEqual(await crud.get_scheduler_health(), before)
        self.assertEqual(len(await crud.get_payment_history(allowance.id)), 1)

    async def test_invalid_stored_amount_does_not_block_other_allowances(self):
        valid = await self.history_fixture()
        other = CreateAllowanceData(**valid.model_dump())
        other.id = None
        bad = await crud.create_allowance(other)
        await self.database.execute(
            f"UPDATE {self.database.references_schema}maintable "
            "SET amount = :amount WHERE id = :id",
            {"amount": 0.00001 if self.database.type == POSTGRES else 0, "id": bad.id},
        )
        self.assertEqual(
            [row.id for row in await crud.get_all_active_allowances()], [valid.id]
        )

    async def test_retry_keeps_due_date_and_fences_stale_attempts(self):
        allowance = await self.history_fixture()
        now = datetime.now(timezone.utc).replace(microsecond=0)
        self.assertTrue(
            await crud.defer_payment(
                allowance, now + timedelta(minutes=1), now + timedelta(hours=1)
            )
        )
        self.assertFalse(await crud.defer_payment(allowance, now, now))
        current = await crud.get_allowance(allowance.id)
        self.assertIsNone(current.pending_payment_hash)
        self.assertEqual(current.next_payment_date, allowance.next_payment_date)
        self.assertEqual(current.retry_count, 1)
        self.assertFalse(await crud.claim_payment(current, "early-retry"))
        self.assertFalse(await crud.claim_payment(allowance, "stale-retry"))
        await crud.finish_payment_attempt(current, None, False)
        stopped = await crud.get_allowance(allowance.id)
        self.assertIsNone(stopped.retry_after)
        self.assertEqual(stopped.retry_count, 0)

    async def test_future_occurrence_cannot_be_claimed(self):
        allowance = await self.history_fixture()
        await crud.finish_payment_attempt(
            allowance, datetime(2090, 1, 1, tzinfo=timezone.utc)
        )
        current = await crud.get_allowance(allowance.id)
        self.assertFalse(await crud.claim_payment(current, "too-early"))

    async def test_paused_claims_are_selected_for_reconciliation(self):
        allowance = await self.history_fixture()
        await crud.deactivate_allowance(allowance.id)
        records = await crud.get_all_active_allowances()
        self.assertEqual([r.id for r in records], [allowance.id])

    async def test_wallet_quota_and_timezone_persist(self):
        allowance = await self.history_fixture()
        data = CreateAllowanceData(**allowance.model_dump())
        data.timezone_name = "Europe/London"
        with patch.object(crud, "MAX_ALLOWANCES_PER_WALLET", 1):
            with self.assertRaises(crud.AllowanceLimitError):
                await crud.create_allowance(data)
            data.wallet = "other-wallet"
            created = await crud.create_allowance(data)
        self.assertEqual(
            (await crud.get_allowance(created.id)).timezone_name, "Europe/London"
        )

    async def test_concurrent_creates_cannot_exceed_wallet_quota(self):
        original = await self.history_fixture()
        values = {**original.model_dump(), "wallet": "quota-wallet"}
        with patch.object(crud, "MAX_ALLOWANCES_PER_WALLET", 1):
            results = await asyncio.gather(
                crud.create_allowance(CreateAllowanceData(**values)),
                crud.create_allowance(CreateAllowanceData(**values)),
                return_exceptions=True,
            )
        self.assertEqual(
            sum(isinstance(r, crud.AllowanceLimitError) for r in results), 1
        )
        self.assertEqual(len(await crud.get_allowances("quota-wallet")), 1)

    async def test_edit_resets_retry_state_without_releasing_a_pending_claim(self):
        allowance = await self.history_fixture()
        now = datetime.now(timezone.utc)
        await crud.defer_payment(allowance, now, now)
        current = await crud.get_allowance(allowance.id)
        data = CreateAllowanceData(**current.model_dump())
        data.active = False
        paused = await crud.update_allowance(data)
        self.assertIsNone(paused.retry_deadline)
        self.assertIsNone(paused.retry_after)
        self.assertEqual(paused.retry_count, 0)
        data = CreateAllowanceData(**paused.model_dump())
        data.active = True
        active = await crud.update_allowance(data)
        self.assertTrue(await crud.claim_payment(active, "pending"))
        active = await crud.get_allowance(active.id)
        data = CreateAllowanceData(**active.model_dump())
        data.name = "Edited while pending"
        edited = await crud.update_allowance(data)
        self.assertEqual(edited.pending_payment_hash, "pending")

    async def test_scheduler_uses_host_defaults_for_legacy_nulls(self):
        allowance = await self.history_fixture()
        await self.database.execute(
            f"UPDATE {self.database.references_schema}maintable "
            "SET currency = NULL, active = NULL WHERE id = :id",
            {"id": allowance.id},
        )
        rows = await crud.get_all_active_allowances()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].currency, "sats")
        self.assertTrue(rows[0].active)

    async def test_malformed_sqlite_timestamp_does_not_block_valid_rows(self):
        if self.database.type != SQLITE:
            self.skipTest("PostgreSQL enforces timestamp column types")
        first = await self.history_fixture()
        second = await self.history_fixture()
        await self.database.execute(
            "UPDATE maintable SET created_at = '2024-01-01 00:00:00' WHERE id = :id",
            {"id": first.id},
        )
        self.assertEqual(
            [row.id for row in await crud.get_all_active_allowances()], [second.id]
        )

    async def test_sqlite_timestamp_migration_normalizes_valid_dates(self):
        if self.database.type != SQLITE:
            self.skipTest("SQLite dynamic storage types only")
        with tempfile.TemporaryDirectory(prefix="allowance-legacy-") as folder:
            with patch.object(settings, "lnbits_data_folder", folder):
                legacy = crud.AllowanceDatabase("ext_legacy")
            try:
                await legacy.execute(
                    "CREATE TABLE maintable (id TEXT PRIMARY KEY, "
                    "start_datetime TIMESTAMP, next_payment_date TIMESTAMP)"
                )
                samples = {
                    "text": "2026-01-01 09:00:00",
                    "offset": "2026-01-01T10:00:00+01:00",
                    "invalid": "not-a-date",
                    "integer": 1767258000,
                    "fraction": 1767258000.75,
                }
                for key, value in samples.items():
                    await legacy.execute(
                        "INSERT INTO maintable VALUES (:id, :date, :date)",
                        {"id": key, "date": value},
                    )
                await migrations.m007_retry_and_local_schedule(legacy)
                rows = {
                    row["id"]: dict(row)
                    for row in await legacy.fetchall("SELECT * FROM maintable")
                }
                for field in ("start_datetime", "next_payment_date"):
                    self.assertEqual(rows["text"][field], samples["integer"])
                    self.assertEqual(rows["offset"][field], samples["integer"])
                    self.assertEqual(rows["invalid"][field], samples["invalid"])
                    self.assertEqual(rows["integer"][field], samples["integer"])
                    self.assertEqual(rows["fraction"][field], int(samples["fraction"]))
            finally:
                await legacy.engine.dispose()

    async def test_diagnostics_are_bounded_and_removed_with_allowance(self):
        allowance = await self.history_fixture()
        for index in range(205):
            self.assertTrue(
                await crud.update_allowance_error(
                    allowance,
                    "Safe diagnostic",
                    index,
                    stage="address_lookup",
                    code="private_address",
                )
            )
        logs = await crud.get_payment_logs(allowance.id, limit=250)
        self.assertEqual(len(logs), 200)
        self.assertEqual(logs[0]["code"], "private_address")
        self.assertEqual(await crud.get_payment_logs("other-allowance"), [])
        self.assertEqual(
            len(await crud.get_payment_logs(allowance.id, limit=5, offset=198)), 2
        )
        stale = allowance.model_copy(update={"pending_payment_hash": "stale-claim"})
        self.assertFalse(
            await crud.update_allowance_error(stale, "Stale diagnostic", 999)
        )
        self.assertEqual(len(await crud.get_payment_logs(allowance.id, limit=250)), 200)
        await crud.delete_allowance(allowance.id)
        self.assertEqual(await crud.get_payment_logs(allowance.id), [])

    async def test_retry_and_completion_logs_keep_the_original_occurrence(self):
        allowance = await self.history_fixture()
        due = int(allowance.next_payment_date.timestamp())
        retry = datetime.now(timezone.utc) + timedelta(minutes=1)
        self.assertTrue(
            await crud.defer_payment(allowance, retry, retry + timedelta(hours=1))
        )
        logs = await crud.get_payment_logs(allowance.id)
        self.assertEqual(logs[0]["code"], "retry_scheduled")
        self.assertEqual(logs[0]["retry_at"], int(retry.timestamp()))
        self.assertEqual(logs[0]["scheduled_at"], due)
        current = await crud.get_allowance(allowance.id)
        await crud.finish_payment_attempt(current, None, False)
        logs = await crud.get_payment_logs(allowance.id)
        self.assertEqual(logs[0]["code"], "failed")
        self.assertEqual(logs[0]["scheduled_at"], due)

    async def test_diagnostic_insert_failure_rolls_back_error_update(self):
        allowance = await self.history_fixture()
        original = crud.TransactionConnection.execute

        async def fail_log(connection, query, values=None):
            if "INSERT INTO" in query and "payment_logs" in query:
                raise RuntimeError("Injected diagnostic write failure")
            return await original(connection, query, values)

        with patch.object(crud.TransactionConnection, "execute", fail_log):
            with self.assertRaisesRegex(RuntimeError, "Injected diagnostic"):
                await crud.update_allowance_error(allowance, "Error", 1)
        self.assertIsNone((await crud.get_allowance(allowance.id)).last_error)

    async def retry_fixture(self):
        now = datetime.now(timezone.utc).replace(microsecond=0)
        row = await crud.create_allowance(
            CreateAllowanceData(
                name="Retry fixture",
                wallet="test-wallet",
                amount=25,
                lightning_address="recipient@example.invalid",
                memo="",
                start_datetime=now - timedelta(days=7),
                next_payment_date=now - timedelta(days=7),
                frequency_type="weekly",
            )
        )
        return row, now

    async def test_manual_current_retry_is_atomic_and_keeps_due_date(self):
        from lnbits.extensions.allowance.payment_retry import request_retry

        row, now = await self.retry_fixture()
        await crud.defer_payment(
            row, now + timedelta(minutes=20), now + timedelta(hours=1)
        )
        row = await crud.get_allowance(row.id)
        occurrence = {
            "scheduled_at": int(row.next_payment_date.timestamp()),
            "current": True,
        }
        results = await asyncio.gather(
            request_retry(row, occurrence, row.revision),
            request_retry(row, occurrence, row.revision),
            return_exceptions=True,
        )
        self.assertEqual(sum(value is None for value in results), 1)
        self.assertEqual(
            sum(isinstance(value, crud.AllowanceConflictError) for value in results), 1
        )
        updated = await crud.get_allowance(row.id)
        self.assertEqual(updated.next_payment_date, row.next_payment_date)
        self.assertIsNone(updated.pending_payment_hash)
        self.assertIsNone(updated.retry_resume_date)
        with self.assertRaises(crud.AllowanceConflictError):
            await request_retry(updated, occurrence, updated.revision)
        events = await crud.get_payment_logs(row.id)
        self.assertEqual(
            sum(event["code"] == "manual_retry_requested" for event in events), 1
        )

    async def test_historical_retry_restores_schedule_and_cannot_repeat_paid(self):
        from lnbits.extensions.allowance.payment_retry import request_retry

        row, now = await self.retry_fixture()
        following = now + timedelta(days=7)
        await crud.finish_payment_attempt(row, following, False)
        history = (await crud.get_payment_history(row.id))[0]
        current = await crud.get_allowance(row.id)
        await request_retry(current, history, current.revision)
        retry = await crud.get_allowance(row.id)
        self.assertEqual(retry.next_payment_date, row.next_payment_date)
        self.assertEqual(retry.retry_resume_date, following)
        with self.assertRaises(crud.AllowanceConflictError):
            await crud.update_allowance(
                CreateAllowanceData(**{**retry.model_dump(), "amount": 50})
            )
        await crud.finish_payment_attempt(retry, now + timedelta(days=1), True)
        restored = await crud.get_allowance(row.id)
        self.assertEqual(restored.next_payment_date, following)
        self.assertIsNone(restored.retry_resume_date)
        history = (await crud.get_payment_history(row.id))[0]
        self.assertEqual(history["outcome"], "succeeded")
        with self.assertRaises(crud.AllowanceConflictError):
            await request_retry(restored, history, restored.revision)

    async def test_manual_retry_rejects_unsafe_or_stale_requests(self):
        from lnbits.extensions.allowance.payment_retry import request_retry

        row, now = await self.retry_fixture()
        await crud.finish_payment_attempt(row, now + timedelta(days=7), False)
        current = await crud.get_allowance(row.id)
        history = (await crud.get_payment_history(row.id))[0]
        cases = [
            (current.model_copy(update={"active": False}), history),
            (current.model_copy(update={"pending_payment_hash": "uncertain"}), history),
            (current.model_copy(update={"amount": 50}), history),
            (current.model_copy(update={"end_datetime": now}), history),
            (current, {**history, "retry_snapshot": None}),
            (current, {**history, "payment_hash": "submitted"}),
            (current, {**history, "outcome": "succeeded"}),
            (current, {**history, "outcome": "skipped", "retry_snapshot": None}),
        ]
        for observed, event in cases:
            with self.assertRaises(crud.AllowanceConflictError):
                await request_retry(observed, event, current.revision)
        with self.assertRaises(crud.AllowanceConflictError):
            await request_retry(current, history, current.revision - 1)
        self.assertEqual((await crud.get_allowance(row.id)).revision, current.revision)

    async def edited_failed_payment_fixture(self):
        row, now = await self.retry_fixture()
        following = now + timedelta(days=7)
        await crud.finish_payment_attempt(row, following, False)
        failed = await crud.get_allowance(row.id)
        edited = await crud.update_allowance(
            CreateAllowanceData(
                **{**failed.model_dump(), "lightning_address": "new@example.invalid"}
            )
        )
        history = (await crud.get_payment_history(row.id))[0]
        return edited, history, following

    async def test_edited_payment_retries_only_with_acknowledged_current_details(self):
        import json

        from lnbits.extensions.allowance.payment_retry import (
            DETAILS_CHANGED,
            payment_snapshot,
            request_retry,
        )

        edited, history, following = await self.edited_failed_payment_fixture()
        recorded = json.loads(history["retry_snapshot"])
        self.assertEqual(recorded["lightning_address"], "recipient@example.invalid")
        with self.assertRaises(crud.AllowanceConflictError) as refused:
            await request_retry(edited, history, edited.revision)
        self.assertEqual(str(refused.exception), DETAILS_CHANGED)
        unchanged = await crud.get_allowance(edited.id)
        self.assertEqual(unchanged.revision, edited.revision)
        self.assertIsNone(unchanged.retry_resume_date)

        await request_retry(edited, history, edited.revision, use_current_details=True)
        retry = await crud.get_allowance(edited.id)
        self.assertEqual(retry.lightning_address, "new@example.invalid")
        self.assertEqual(
            int(retry.next_payment_date.timestamp()), history["scheduled_at"]
        )
        self.assertEqual(retry.retry_resume_date, following)
        requested = [
            event
            for event in await crud.get_payment_logs(edited.id)
            if event["code"] == "manual_retry_requested"
        ]
        self.assertEqual(len(requested), 1)
        self.assertIn("current payment details", requested[0]["message"])
        # Details stay locked while the acknowledged retry is in progress.
        with self.assertRaises(crud.AllowanceConflictError):
            await crud.update_allowance(
                CreateAllowanceData(**{**retry.model_dump(), "amount": 50})
            )

        await crud.finish_payment_attempt(retry, following, True)
        paid = (await crud.get_payment_history(edited.id))[0]
        self.assertEqual(paid["outcome"], "succeeded")
        self.assertEqual(paid["scheduled_at"], history["scheduled_at"])
        self.assertEqual(paid["retry_snapshot"], payment_snapshot(retry))
        restored = await crud.get_allowance(edited.id)
        self.assertEqual(restored.next_payment_date, following)
        with self.assertRaises(crud.AllowanceConflictError):
            await request_retry(restored, paid, restored.revision, True)

    async def test_acknowledged_retry_pays_current_details_and_failure_keeps_record(
        self,
    ):
        from unittest.mock import AsyncMock

        from lnbits.extensions.allowance import tasks
        from lnbits.extensions.allowance.payment_retry import (
            cancel_retry,
            details_changed,
            request_retry,
        )

        edited, history, following = await self.edited_failed_payment_fixture()
        await request_retry(edited, history, edited.revision, True)
        retry = await crud.get_allowance(edited.id)
        with patch.object(
            tasks, "execute_lightning_address_payment", AsyncMock(return_value=False)
        ) as send:
            await tasks.process_allowance(retry, datetime.now(timezone.utc))
            send.assert_awaited_once()
            sent = send.await_args.args[0]
        self.assertEqual(sent.lightning_address, "new@example.invalid")
        self.assertEqual(
            int(sent.next_payment_date.timestamp()), history["scheduled_at"]
        )
        failed = (await crud.get_payment_history(edited.id))[0]
        self.assertEqual(failed["outcome"], "failed")
        self.assertEqual(failed["retry_snapshot"], history["retry_snapshot"])
        restored = await crud.get_allowance(edited.id)
        self.assertEqual(restored.next_payment_date, following)
        self.assertTrue(details_changed(restored, failed))
        with self.assertRaises(crud.AllowanceConflictError):
            await request_retry(restored, failed, restored.revision)

        # Retry, cancel, edit the message only, retry: a fresh acknowledgement is
        # needed for the newly changed details too.
        await request_retry(restored, failed, restored.revision, True)
        retry = await crud.get_allowance(edited.id)
        await cancel_retry(
            retry, retry.revision, int(retry.next_payment_date.timestamp())
        )
        cancelled = await crud.get_allowance(edited.id)
        memo_only = await crud.update_allowance(
            CreateAllowanceData(**{**cancelled.model_dump(), "memo": "Pocket money"})
        )
        record = (await crud.get_payment_history(edited.id))[0]
        self.assertTrue(details_changed(memo_only, record))
        with self.assertRaises(crud.AllowanceConflictError):
            await request_retry(memo_only, record, memo_only.revision)
        await request_retry(memo_only, record, memo_only.revision, True)
        self.assertEqual(
            (await crud.get_allowance(edited.id)).retry_resume_date, following
        )

    async def test_acknowledging_current_details_bypasses_no_other_safeguard(self):
        from lnbits.extensions.allowance.payment_retry import request_retry

        edited, history, _ = await self.edited_failed_payment_fixture()
        now = datetime.now(timezone.utc)
        cases = [
            (edited.model_copy(update={"active": False}), history),
            (edited.model_copy(update={"pending_payment_hash": "uncertain"}), history),
            (edited.model_copy(update={"end_datetime": now}), history),
            (edited.model_copy(update={"retry_resume_date": now}), history),
            (edited.model_copy(update={"next_payment_date": now}), history),
            (edited, {**history, "retry_snapshot": None}),
            (edited, {**history, "payment_hash": "submitted"}),
            (edited, {**history, "outcome": "succeeded"}),
            (edited, {**history, "scheduled_at": int(now.timestamp()) + 3600}),
        ]
        for observed, event in cases:
            with self.assertRaises(crud.AllowanceConflictError):
                await request_retry(observed, event, edited.revision, True)
        with self.assertRaises(crud.AllowanceConflictError):
            await request_retry(edited, history, edited.revision - 1, True)
        self.assertEqual(
            (await crud.get_allowance(edited.id)).revision, edited.revision
        )

    async def test_retry_api_requires_acknowledgement_for_edited_details(self):
        from types import SimpleNamespace

        import httpx
        from fastapi import FastAPI
        from lnbits.extensions.allowance import views_api

        edited, history, _ = await self.edited_failed_payment_fixture()
        app = FastAPI()
        app.include_router(views_api.allowance_api_router)
        wallet = SimpleNamespace(id=edited.wallet)
        app.dependency_overrides[views_api.require_admin_key] = lambda: wallet
        app.dependency_overrides[views_api.require_invoice_key] = lambda: wallet
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            url = f"/api/v1/allowance/{edited.id}"
            rows = (await client.get(url + "/occurrences")).json()
            upcoming = next(row for row in rows if row.get("current"))
            self.assertFalse(upcoming["details_changed"])
            self.assertFalse(upcoming["can_retry"])
            self.assertEqual(
                upcoming["retry_block_reason"], "This payment is not due yet."
            )
            failed = next(row for row in rows if row["outcome"] == "failed")
            self.assertTrue(failed["details_changed"])
            self.assertTrue(failed["can_retry"])
            self.assertEqual(
                failed["details"]["lightning_address"], "recipient@example.invalid"
            )
            payload = {
                "scheduled_at": history["scheduled_at"],
                "revision": edited.revision,
                "confirmed": True,
            }
            response = await client.post(url + "/retry", json=payload)
            self.assertEqual(response.status_code, 409)
            self.assertIn("confirm the current details", response.json()["detail"])
            response = await client.post(
                url + "/retry", json={**payload, "use_current_details": "yes"}
            )
            self.assertEqual(response.status_code, 422)
            response = await client.post(
                url + "/retry", json={**payload, "use_current_details": True}
            )
            self.assertEqual(response.status_code, 202)
            rows = (await client.get(url + "/occurrences")).json()
            current = next(row for row in rows if row.get("current"))
            self.assertEqual(current["scheduled_at"], history["scheduled_at"])
            self.assertEqual(
                current["details"]["lightning_address"], "new@example.invalid"
            )

    async def test_manual_retry_log_failure_rolls_back_request(self):
        from lnbits.extensions.allowance.payment_retry import request_retry

        row, now = await self.retry_fixture()
        await crud.finish_payment_attempt(row, now + timedelta(days=7), False)
        current = await crud.get_allowance(row.id)
        event = (await crud.get_payment_history(row.id))[0]
        with patch.object(
            crud, "_append_payment_log", side_effect=RuntimeError("test")
        ):
            with self.assertRaises(RuntimeError):
                await request_retry(current, event, current.revision)
        saved = await crud.get_allowance(row.id)
        self.assertEqual(saved.next_payment_date, current.next_payment_date)
        self.assertIsNone(saved.retry_resume_date)

    async def test_historical_retry_can_pause_without_losing_schedule(self):
        from lnbits.extensions.allowance.payment_retry import request_retry

        row, now = await self.retry_fixture()
        following = now + timedelta(days=7)
        await crud.finish_payment_attempt(row, following, False)
        current = await crud.get_allowance(row.id)
        event = (await crud.get_payment_history(row.id))[0]
        await request_retry(current, event, current.revision)
        retry = await crud.get_allowance(row.id)
        paused = await crud.update_allowance(
            CreateAllowanceData(**{**retry.model_dump(), "active": False})
        )
        self.assertFalse(paused.active)
        self.assertEqual(paused.retry_resume_date, following)
        self.assertEqual(paused.retry_deadline, retry.retry_deadline)
        self.assertEqual(paused.next_payment_date, retry.next_payment_date)

    async def historical_retry_fixture(self):
        from lnbits.extensions.allowance.payment_retry import request_retry

        row, now = await self.retry_fixture()
        following = now + timedelta(days=7)
        await crud.finish_payment_attempt(row, following, False)
        current = await crud.get_allowance(row.id)
        event = (await crud.get_payment_history(row.id))[0]
        await request_retry(current, event, current.revision)
        return await crud.get_allowance(row.id), following

    async def test_cancelled_retry_restores_schedule_and_unlocks_editing(self):
        from lnbits.extensions.allowance.payment_retry import cancel_retry

        retry, following = await self.historical_retry_fixture()
        due = int(retry.next_payment_date.timestamp())
        results = await asyncio.gather(
            cancel_retry(retry, retry.revision, due),
            cancel_retry(retry, retry.revision, due),
            return_exceptions=True,
        )
        self.assertEqual(sum(value is None for value in results), 1)
        self.assertEqual(
            sum(isinstance(value, crud.AllowanceConflictError) for value in results), 1
        )
        saved = await crud.get_allowance(retry.id)
        self.assertTrue(saved.active)
        self.assertEqual(saved.next_payment_date, following)
        self.assertEqual(saved.retry_count, 0)
        for field in ("retry_after", "retry_deadline", "retry_resume_date"):
            self.assertIsNone(getattr(saved, field))
        # An attempt that started before the cancellation can no longer send.
        self.assertFalse(await crud.claim_payment(retry, "stale-attempt"))
        self.assertFalse(
            await crud.defer_payment(retry, following, following + timedelta(hours=1))
        )
        self.assertIsNone((await crud.get_allowance(retry.id)).pending_payment_hash)
        history = await crud.get_payment_history(retry.id)
        self.assertEqual([event["outcome"] for event in history], ["failed"])
        events = await crud.get_payment_logs(retry.id)
        cancelled = [e for e in events if e["code"] == "manual_retry_cancelled"]
        self.assertEqual(len(cancelled), 1)
        self.assertEqual(cancelled[0]["scheduled_at"], history[0]["scheduled_at"])
        edited = await crud.update_allowance(
            CreateAllowanceData(
                **{**saved.model_dump(), "lightning_address": "new@example.invalid"}
            )
        )
        self.assertEqual(edited.lightning_address, "new@example.invalid")
        self.assertEqual(edited.next_payment_date, following)

    async def test_retry_cancellation_rejects_unsafe_or_stale_requests(self):
        from lnbits.extensions.allowance.payment_retry import cancel_retry

        row, _ = await self.retry_fixture()
        with self.assertRaises(crud.AllowanceConflictError):
            await cancel_retry(
                row, row.revision, int(row.next_payment_date.timestamp())
            )
        retry, following = await self.historical_retry_fixture()
        due = int(retry.next_payment_date.timestamp())
        with self.assertRaises(crud.AllowanceConflictError):
            await cancel_retry(retry, retry.revision - 1, due)
        with self.assertRaises(crud.AllowanceConflictError):
            await cancel_retry(retry, retry.revision, int(following.timestamp()))
        self.assertTrue(await crud.claim_payment(retry, "submitted"))
        with self.assertRaises(crud.AllowanceConflictError):
            await cancel_retry(retry, retry.revision, due)
        claimed = await crud.get_allowance(retry.id)
        with self.assertRaises(crud.AllowanceConflictError):
            await cancel_retry(claimed, claimed.revision, due)
        saved = await crud.get_allowance(retry.id)
        self.assertEqual(saved.pending_payment_hash, "submitted")
        self.assertEqual(saved.retry_resume_date, following)
        self.assertEqual(saved.next_payment_date, retry.next_payment_date)

    async def set_retry_dates(self, allowance_id, **dates):
        assignments = ", ".join(
            f"{column} = {self.database.timestamp_placeholder(column)}"
            for column in dates
        )
        await self.database.execute(
            f"UPDATE {self.database.references_schema}maintable SET {assignments} "
            "WHERE id = :id",
            {"id": allowance_id, **{k: int(v.timestamp()) for k, v in dates.items()}},
        )
        return await crud.get_allowance(allowance_id)

    async def test_cancelled_retry_keeps_an_elapsed_regular_date(self):
        from lnbits.extensions.allowance.payment_retry import cancel_retry

        retry, _ = await self.historical_retry_fixture()
        elapsed = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=1)
        retry = await self.set_retry_dates(retry.id, retry_resume_date=elapsed)
        await cancel_retry(
            retry, retry.revision, int(retry.next_payment_date.timestamp())
        )
        saved = await crud.get_allowance(retry.id)
        self.assertEqual(saved.next_payment_date, elapsed)
        self.assertIsNone(saved.retry_resume_date)
        self.assertEqual(len(await crud.get_payment_history(retry.id)), 1)

    async def test_retry_cancel_api_says_when_the_regular_payment_is_due(self):
        from types import SimpleNamespace

        import httpx
        from fastapi import FastAPI
        from lnbits.extensions.allowance import views_api

        elapsed = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=1)
        app = FastAPI()
        app.include_router(views_api.allowance_api_router)
        app.dependency_overrides[views_api.require_admin_key] = lambda: SimpleNamespace(
            id="test-wallet"
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            for paused, expected in ((False, True), (True, False)):
                retry, _ = await self.historical_retry_fixture()
                if paused:
                    retry = await crud.update_allowance(
                        CreateAllowanceData(**{**retry.model_dump(), "active": False})
                    )
                retry = await self.set_retry_dates(retry.id, retry_resume_date=elapsed)
                response = await client.post(
                    f"/api/v1/allowance/{retry.id}/retry/cancel",
                    json={
                        "revision": retry.revision,
                        "scheduled_at": int(retry.next_payment_date.timestamp()),
                    },
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual("now due" in response.json()["message"], expected)
                saved = await crud.get_allowance(retry.id)
                self.assertEqual(saved.next_payment_date, elapsed)

    async def test_cancelled_retry_keeps_pause_and_closes_an_ended_allowance(self):
        from lnbits.extensions.allowance.payment_retry import cancel_retry

        retry, following = await self.historical_retry_fixture()
        paused = await crud.update_allowance(
            CreateAllowanceData(**{**retry.model_dump(), "active": False})
        )
        await cancel_retry(
            paused, paused.revision, int(paused.next_payment_date.timestamp())
        )
        saved = await crud.get_allowance(retry.id)
        self.assertFalse(saved.active)
        self.assertEqual(saved.next_payment_date, following)
        self.assertIsNone(saved.retry_resume_date)

        retry, following = await self.historical_retry_fixture()
        ended = datetime.now(timezone.utc) - timedelta(seconds=1)
        retry = await self.set_retry_dates(retry.id, end_datetime=ended)
        self.assertTrue(retry.active)
        await cancel_retry(
            retry, retry.revision, int(retry.next_payment_date.timestamp())
        )
        saved = await crud.get_allowance(retry.id)
        self.assertFalse(saved.active)
        self.assertEqual(saved.next_payment_date, following)
        self.assertIsNone(saved.retry_resume_date)

    async def test_edit_refusal_names_the_action_that_is_available(self):
        retry, _ = await self.historical_retry_fixture()
        edit = CreateAllowanceData(**{**retry.model_dump(), "amount": 50})
        with self.assertRaisesRegex(crud.AllowanceConflictError, "Cancel the retry"):
            await crud.update_allowance(edit)
        self.assertTrue(await crud.claim_payment(retry, "submitted"))
        with self.assertRaisesRegex(
            crud.AllowanceConflictError, "awaiting confirmation"
        ) as refused:
            await crud.update_allowance(edit)
        self.assertNotIn("Cancel the retry", str(refused.exception))

    async def test_retry_cancel_api_cancels_once_for_the_owning_wallet(self):
        from types import SimpleNamespace

        import httpx
        from fastapi import FastAPI
        from lnbits.extensions.allowance import views_api

        retry, following = await self.historical_retry_fixture()
        app = FastAPI()
        app.include_router(views_api.allowance_api_router)
        wallet = SimpleNamespace(id="another-wallet")
        app.dependency_overrides[views_api.require_admin_key] = lambda: wallet
        app.dependency_overrides[views_api.require_invoice_key] = lambda: wallet
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            url = f"/api/v1/allowance/{retry.id}"
            payload = {
                "revision": retry.revision,
                "scheduled_at": int(retry.next_payment_date.timestamp()),
            }
            response = await client.post(url + "/retry/cancel", json=payload)
            self.assertEqual(response.status_code, 403)
            wallet.id = retry.wallet
            response = await client.post(url + "/retry/cancel", json=payload)
            self.assertEqual(response.status_code, 200)
            self.assertNotIn("now due", response.json()["message"])
            wrong = {**payload, "scheduled_at": payload["scheduled_at"] + 1}
            response = await client.post(url + "/retry/cancel", json=wrong)
            self.assertEqual(response.status_code, 409)
            response = await client.post(url + "/retry/cancel", json=payload)
            self.assertEqual(response.status_code, 409)
            occurrences = (await client.get(url + "/occurrences")).json()
            failed = next(
                event for event in occurrences if event["outcome"] == "failed"
            )
            self.assertIn(
                "manual_retry_cancelled", [event["code"] for event in failed["events"]]
            )
        saved = await crud.get_allowance(retry.id)
        self.assertEqual(saved.next_payment_date, following)
        self.assertIsNone(saved.retry_resume_date)

    async def test_retry_api_queues_once_and_worker_restores_regular_schedule(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        import httpx
        from fastapi import FastAPI
        from lnbits.extensions.allowance import tasks, views_api

        row, now = await self.retry_fixture()
        following = now + timedelta(days=7)
        await crud.finish_payment_attempt(row, following, False)
        current = await crud.get_allowance(row.id)
        app = FastAPI()
        app.include_router(views_api.allowance_api_router)
        wallet = SimpleNamespace(id=row.wallet)
        app.dependency_overrides[views_api.require_admin_key] = lambda: wallet
        app.dependency_overrides[views_api.require_invoice_key] = lambda: wallet
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            url = f"/api/v1/allowance/{row.id}"
            occurrences = (await client.get(url + "/occurrences")).json()
            failed = next(
                event for event in occurrences if event["outcome"] == "failed"
            )
            self.assertTrue(failed["can_retry"])
            payload = {
                "scheduled_at": failed["scheduled_at"],
                "revision": current.revision,
                "confirmed": True,
            }
            self.assertEqual(
                (await client.post(url + "/retry", json=payload)).status_code, 202
            )
            self.assertEqual(
                (await client.post(url + "/retry", json=payload)).status_code, 409
            )
            retry = await crud.get_allowance(row.id)
            with patch.object(
                tasks, "execute_lightning_address_payment", AsyncMock(return_value=True)
            ) as execute:
                await tasks.process_allowance(retry, datetime.now(timezone.utc))
                execute.assert_awaited_once()
            saved = await crud.get_allowance(row.id)
            self.assertEqual(saved.next_payment_date, following)
            occurrences = (await client.get(url + "/occurrences")).json()
            paid = next(
                event for event in occurrences if event["outcome"] == "succeeded"
            )
            self.assertFalse(paid["can_retry"])
            self.assertIn(
                "manual_retry_requested", [event["code"] for event in paid["events"]]
            )

    async def test_historical_retry_completion_keeps_an_elapsed_regular_date(self):
        row, now = await self.retry_fixture()
        resume = now - timedelta(days=1)
        row = await self.set_retry_dates(row.id, retry_resume_date=resume)
        await crud.finish_payment_attempt(row, now + timedelta(days=30), True)
        saved = await crud.get_allowance(row.id)
        self.assertEqual(saved.next_payment_date, resume)
        self.assertIsNone(saved.retry_resume_date)

    async def test_retry_ending_at_the_regular_date_keeps_that_payment(self):
        from unittest.mock import AsyncMock

        from lnbits.extensions.allowance import tasks

        # A retry requested within a day of the next regular payment ends exactly
        # when that payment falls due; it must still get its own single attempt.
        retry, _ = await self.historical_retry_fixture()
        old_due = retry.next_payment_date
        resume = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(
            seconds=5
        )
        retry = await self.set_retry_dates(
            retry.id,
            retry_resume_date=resume,
            retry_deadline=resume,
            retry_after=resume - timedelta(minutes=1),
        )
        with patch.object(tasks, "resolve_lightning_address", AsyncMock()) as lookup:
            await tasks.process_allowance(retry, datetime.now(timezone.utc))
            lookup.assert_not_awaited()
        closed = await crud.get_allowance(retry.id)
        self.assertEqual(closed.next_payment_date, resume)
        self.assertIsNone(closed.retry_resume_date)
        self.assertIsNone(closed.retry_deadline)
        history = await crud.get_payment_history(retry.id)
        self.assertEqual(
            [(event["scheduled_at"], event["outcome"]) for event in history],
            [(int(old_due.timestamp()), "failed")],
        )
        with patch.object(
            tasks, "execute_lightning_address_payment", AsyncMock(return_value=True)
        ) as pay:
            for _ in range(5):
                current = await crud.get_allowance(retry.id)
                await tasks.process_allowance(current, datetime.now(timezone.utc))
            pay.assert_awaited_once()
        saved = await crud.get_allowance(retry.id)
        self.assertGreater(saved.next_payment_date, datetime.now(timezone.utc))
        outcomes = {
            event["scheduled_at"]: event["outcome"]
            for event in await crud.get_payment_history(retry.id)
        }
        self.assertEqual(
            outcomes,
            {
                int(old_due.timestamp()): "failed",
                int(resume.timestamp()): "succeeded",
            },
        )

    async def test_ended_historical_retry_is_closed_without_sending(self):
        from unittest.mock import AsyncMock

        from lnbits.extensions.allowance import tasks

        row, now = await self.retry_fixture()
        await self.database.execute(
            f"UPDATE {self.database.references_schema}maintable SET "
            f"retry_resume_date = {self.database.timestamp_placeholder('resume')}, "
            f"end_datetime = {self.database.timestamp_placeholder('end')} "
            "WHERE id = :id",
            {
                "resume": int((now + timedelta(days=7)).timestamp()),
                "end": int((now - timedelta(seconds=1)).timestamp()),
                "id": row.id,
            },
        )
        row = await crud.get_allowance(row.id)
        with patch.object(
            tasks, "execute_lightning_address_payment", AsyncMock()
        ) as send:
            await tasks.process_allowance(row, now)
            send.assert_not_awaited()
        saved = await crud.get_allowance(row.id)
        self.assertFalse(saved.active)
        self.assertIsNone(saved.retry_resume_date)
        self.assertEqual(
            (await crud.get_payment_history(row.id))[0]["outcome"], "failed"
        )

    async def test_skipped_payment_is_atomic_recorded_and_preserves_schedule(self):
        from lnbits.extensions.allowance.payment_retry import request_retry

        row, now = await self.retry_fixture()
        following = now + timedelta(days=7)
        await crud.finish_payment_attempt(row, following, False)
        await self.database.execute(
            f"UPDATE {self.database.references_schema}payment_history "
            "SET outcome = 'skipped' WHERE allowance_id = :id",
            {"id": row.id},
        )
        occurrence = (await crud.get_payment_history(row.id))[0]
        current = await crud.get_allowance(row.id)
        results = await asyncio.gather(
            request_retry(current, occurrence, current.revision),
            request_retry(current, occurrence, current.revision),
            return_exceptions=True,
        )
        self.assertEqual(sum(value is None for value in results), 1)
        self.assertEqual(
            sum(isinstance(value, crud.AllowanceConflictError) for value in results), 1
        )
        queued = await crud.get_allowance(row.id)
        self.assertEqual(queued.next_payment_date, row.next_payment_date)
        self.assertEqual(queued.retry_resume_date, following)
        logs = await crud.get_payment_logs(row.id)
        self.assertEqual(
            sum(event["code"] == "manual_skipped_payment_requested" for event in logs),
            1,
        )
        self.assertEqual(
            (await crud.get_payment_history(row.id))[0]["outcome"], "skipped"
        )
        await crud.finish_payment_attempt(queued, now + timedelta(days=1), True)
        saved = await crud.get_allowance(row.id)
        self.assertEqual(saved.next_payment_date, following)
        history = await crud.get_payment_history(row.id)
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["outcome"], "succeeded")
        with self.assertRaises(crud.AllowanceConflictError):
            await request_retry(saved, history[0], saved.revision)

    async def test_skipped_payment_rejects_unsafe_or_future_occurrences(self):
        from lnbits.extensions.allowance.payment_retry import request_retry

        row, now = await self.retry_fixture()
        await crud.finish_payment_attempt(row, now + timedelta(days=7), False)
        current = await crud.get_allowance(row.id)
        event = {**(await crud.get_payment_history(row.id))[0], "outcome": "skipped"}
        for allowance, occurrence in (
            (current, {**event, "retry_snapshot": None}),
            (current, {**event, "payment_hash": "submitted"}),
            (
                current,
                {**event, "scheduled_at": int((now + timedelta(days=1)).timestamp())},
            ),
            (current.model_copy(update={"amount": 50}), event),
            (current.model_copy(update={"pending_payment_hash": "unknown"}), event),
            (current.model_copy(update={"active": False}), event),
            (current.model_copy(update={"retry_resume_date": now}), event),
        ):
            with self.assertRaises(crud.AllowanceConflictError):
                await request_retry(allowance, occurrence, current.revision)
        self.assertEqual((await crud.get_allowance(row.id)).revision, current.revision)

    async def test_twelve_month_outage_never_replays_payment_backlog(self):
        from unittest.mock import AsyncMock

        from lnbits.extensions.allowance import tasks
        from lnbits.extensions.allowance.schedule import next_occurrence

        now = datetime.now(timezone.utc).replace(microsecond=0)
        start = now.replace(year=now.year - 1, day=1)
        row = await crud.create_allowance(
            CreateAllowanceData(
                name="Twelve month outage",
                wallet="test-wallet",
                amount=25,
                lightning_address="recipient@example.invalid",
                memo="",
                start_datetime=start,
                next_payment_date=start,
                frequency_type="monthly",
            )
        )
        with patch.object(
            tasks, "execute_lightning_address_payment", AsyncMock(return_value=True)
        ) as pay:
            for _ in range(14):
                current = await crud.get_allowance(row.id)
                await tasks.process_allowance(current, datetime.now(timezone.utc))
            pay.assert_awaited_once()
        saved = await crud.get_allowance(row.id)
        self.assertEqual(
            saved.next_payment_date, next_occurrence(start, "monthly", now)
        )
        self.assertEqual(len(await crud.get_payment_history(row.id)), 1)

    async def test_expired_old_retry_window_never_creates_payment_backlog(self):
        from unittest.mock import AsyncMock

        from lnbits.extensions.allowance import tasks

        now = datetime.now(timezone.utc).replace(microsecond=0)
        start = now.replace(year=now.year - 1, day=1)
        row = await crud.create_allowance(
            CreateAllowanceData(
                name="Expired outage",
                wallet="test-wallet",
                amount=25,
                lightning_address="recipient@example.invalid",
                memo="",
                start_datetime=start,
                next_payment_date=start,
                frequency_type="monthly",
            )
        )
        await crud.defer_payment(
            row, start + timedelta(minutes=1), start + timedelta(hours=24)
        )
        row = await crud.get_allowance(row.id)
        with patch.object(tasks, "resolve_lightning_address", AsyncMock()) as lookup:
            await tasks.process_allowance(row, now)
            lookup.assert_not_awaited()
        with patch.object(
            tasks, "execute_lightning_address_payment", AsyncMock(return_value=True)
        ) as pay:
            for _ in range(14):
                current = await crud.get_allowance(row.id)
                await tasks.process_allowance(current, datetime.now(timezone.utc))
            pay.assert_awaited_once()
        self.assertGreater((await crud.get_allowance(row.id)).next_payment_date, now)

    async def maintable_columns(self):
        if self.database.type == POSTGRES:
            rows = await self.database.fetchall(
                "SELECT column_name AS name FROM information_schema.columns "
                "WHERE table_schema = :schema AND table_name = 'maintable'",
                {"schema": self.database.schema},
            )
        else:
            rows = await self.database.fetchall("PRAGMA table_info(maintable)")
        return {row["name"] for row in rows}

    async def test_sweep_columns_persist_and_old_rows_read_as_payments(self):
        start = datetime(2090, 1, 6, 8, 55, tzinfo=timezone.utc)
        payment = await crud.create_allowance(
            CreateAllowanceData(
                name="Top-up",
                wallet="fund-wallet",
                lightning_address="recipient@example.invalid",
                amount=25000,
                start_datetime=start,
                next_payment_date=start,
                frequency_type="weekly",
                memo="",
            )
        )
        swept = await crud.create_allowance(
            CreateAllowanceData(
                name="sweep:0123456789ab",
                wallet="allowance-wallet",
                kind="sweep",
                sweep_wallet="fund-wallet",
                sweep_protect_minutes=180,
                lightning_address="",
                amount=100000,
                start_datetime=start,
                next_payment_date=start,
                frequency_type="weekly",
                timezone_name="Europe/London",
                memo="Unspent allowance returned to Fund",
            )
        )
        loaded = await crud.get_allowance(payment.id)
        self.assertEqual(
            (loaded.kind, loaded.sweep_wallet, loaded.sweep_protect_minutes),
            ("payment", None, 0),
        )
        loaded = await crud.get_allowance(swept.id)
        self.assertEqual(
            (loaded.kind, loaded.sweep_wallet, loaded.sweep_protect_minutes),
            ("sweep", "fund-wallet", 180),
        )
        self.assertEqual(loaded.lightning_address, "")
        data = CreateAllowanceData(
            **{
                **loaded.model_dump(),
                "sweep_wallet": "other-fund",
                "sweep_protect_minutes": 30,
            }
        )
        await crud.update_allowance(data)
        loaded = await crud.get_allowance(swept.id)
        self.assertEqual(
            (loaded.sweep_wallet, loaded.sweep_protect_minutes), ("other-fund", 30)
        )
        # A row written by 1.2.4 (no new columns named) reads as a payment.
        await self.database.execute(
            f"INSERT INTO {self.database.references_schema}maintable "
            "(id, name, wallet, lightning_address, amount, currency, start_datetime, "
            "frequency_type, next_payment_date, memo, active, created_at) VALUES "
            "('legacy', 'Legacy', 'w', 'a@example.invalid', 1, 'sats', "
            f"{self.database.timestamp_placeholder('start')}, 'weekly', "
            f"{self.database.timestamp_placeholder('start')}, '', true, "
            f"{self.database.timestamp_placeholder('start')})",
            {"start": int(start.timestamp())},
        )
        legacy = await crud.get_allowance("legacy")
        self.assertEqual(
            (legacy.kind, legacy.sweep_wallet, legacy.sweep_protect_minutes),
            ("payment", None, 0),
        )
        self.assertEqual(
            {row.id for row in await crud.get_all_active_allowances()},
            {payment.id, swept.id, "legacy"},
        )

    async def test_empty_sweep_is_recorded_and_advances_the_schedule(self):
        start = datetime(2020, 1, 6, 8, 55, tzinfo=timezone.utc)
        row = await crud.create_allowance(
            CreateAllowanceData(
                name="sweep:0123456789ab",
                wallet="allowance-wallet",
                kind="sweep",
                sweep_wallet="fund-wallet",
                lightning_address="",
                amount=100000,
                start_datetime=start,
                next_payment_date=start,
                frequency_type="weekly",
                memo="",
            )
        )
        row = await crud.get_allowance(row.id)
        next_date = start + timedelta(days=7)
        await crud.finish_payment_attempt(row, next_date, "empty")
        loaded = await crud.get_allowance(row.id)
        self.assertEqual(loaded.next_payment_date, next_date)
        self.assertIsNone(loaded.pending_payment_hash)
        history = await crud.get_payment_history(row.id)
        self.assertEqual([h["outcome"] for h in history], ["empty"])
        self.assertIsNone(history[0]["payment_hash"])
        logs = await crud.get_payment_logs(row.id)
        self.assertEqual(
            [(log["code"], log["message"]) for log in logs],
            [("empty", "Nothing to sweep.")],
        )
        # Only failed or skipped occurrences can be paid again.
        from lnbits.extensions.allowance.payment_retry import retry_block_reason

        self.assertEqual(
            retry_block_reason(
                loaded, {**history[0], "current": False}, datetime.now(timezone.utc)
            ),
            "Only failed or skipped occurrences can be paid.",
        )

    async def test_payment_log_is_recorded_for_the_occurrence(self):
        allowance = await self.history_fixture()
        await crud.record_payment_log(
            allowance, "sweep", "swept", "Swept 3000 sats to wallet Fund."
        )
        logs = await crud.get_payment_logs(allowance.id)
        self.assertEqual(logs[0]["code"], "swept")
        self.assertEqual(
            logs[0]["scheduled_at"], int(allowance.next_payment_date.timestamp())
        )

    async def test_sweep_migration_failure_rolls_back_and_can_retry(self):
        columns = ("kind", "sweep_wallet", "sweep_protect_minutes")
        for column in columns:
            await self.database.execute(
                f"ALTER TABLE {self.database.references_schema}maintable "
                f"DROP COLUMN {column}"
            )
        execute = migrations._MigrationConnection.execute

        async def fail_last(connection, query, values=None):
            if "sweep_protect_minutes" in query:
                raise RuntimeError("Injected sweep migration failure")
            return await execute(connection, query, values)

        with patch.object(migrations._MigrationConnection, "execute", fail_last):
            async with self.database.connect() as connection:
                with self.assertRaisesRegex(RuntimeError, "Injected sweep"):
                    await migrations.m010_sweep(connection)
        self.assertFalse(set(columns) & await self.maintable_columns())
        async with self.database.connect() as connection:
            await migrations.m010_sweep(connection)
        self.assertTrue(set(columns) <= await self.maintable_columns())

    async def test_released_unsent_sweep_can_still_be_retried_by_hand(self):
        start = datetime(2020, 1, 6, 8, 55, tzinfo=timezone.utc)
        row = await crud.create_allowance(
            CreateAllowanceData(
                name="sweep:0123456789ab",
                wallet="allowance-wallet",
                kind="sweep",
                sweep_wallet="fund-wallet",
                lightning_address="",
                amount=100000,
                start_datetime=start,
                next_payment_date=start,
                frequency_type="weekly",
                memo="",
            )
        )
        row = await crud.get_allowance(row.id)
        self.assertTrue(await crud.claim_payment(row, "never-paid-hash"))
        claimed = await crud.get_allowance(row.id)
        stale = claimed.model_copy(update={"pending_payment_hash": "other-hash"})
        self.assertFalse(await crud.release_unsent_claim(stale))
        self.assertTrue(await crud.release_unsent_claim(claimed))
        released = await crud.get_allowance(row.id)
        self.assertIsNone(released.pending_payment_hash)
        self.assertEqual(released.revision, claimed.revision)
        claimed.pending_payment_hash = None
        await crud.finish_payment_attempt(
            claimed, datetime(2090, 1, 1, tzinfo=timezone.utc), False
        )
        [history] = await crud.get_payment_history(row.id)
        self.assertEqual(history["outcome"], "failed")
        self.assertIsNone(history["payment_hash"])
        from lnbits.extensions.allowance.payment_retry import retry_block_reason

        self.assertIsNone(
            retry_block_reason(
                await crud.get_allowance(row.id),
                {**history, "current": False},
                datetime.now(timezone.utc),
            )
        )
