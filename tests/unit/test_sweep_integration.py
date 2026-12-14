"""Sweeps against real LNbits core payments on the offline FakeWallet backend.

These tests write to LNbits' own database, so they run only in the disposable
test containers used by CI and `tests/run_postgres_tests.sh`. No network is used:
internal invoices never reach a funding source.
"""

import asyncio
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from uuid import uuid4

from lnbits.core.crud import create_account, create_wallet, delete_wallet, get_wallet
from lnbits.core.crud.payments import get_payments
from lnbits.core.db import db as core_db
from lnbits.core.helpers import migrate_databases
from lnbits.core.services import create_invoice, pay_invoice, update_wallet_balance
from lnbits.db import POSTGRES, SQLITE
from lnbits.extensions.allowance import crud, migrations, sweep, tasks
from lnbits.extensions.allowance.models import CreateAllowanceData
from lnbits.settings import settings

DISPOSABLE_POSTGRES = (
    "postgres://allowance_tests@allowance-postgres-test:5432/allowance_tests"
)


def disposable_runtime() -> bool:
    if core_db.type == SQLITE:
        return settings.lnbits_data_folder == "/tmp/allowance-tests"
    return (
        core_db.type == POSTGRES
        and os.environ.get("ALLOWANCE_POSTGRES_TEST") == "1"
        and os.environ.get("LNBITS_DATABASE_URL") == DISPOSABLE_POSTGRES
    )


async def wait_until(moment: datetime):
    delay = (moment - datetime.now(timezone.utc)).total_seconds()
    if delay > 0:
        await asyncio.sleep(delay + 0.05)


class SweepIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        if not disposable_runtime():
            self.skipTest("Needs the disposable LNbits test container")
        # LNbits serialises SQLite access with an asyncio.Lock that binds to the
        # first event loop that waits on it; every test case has its own loop.
        core_db.lock = asyncio.Lock()
        await migrate_databases()
        if core_db.type == POSTGRES:
            self.database = crud.AllowanceDatabase("ext_allowance_sweep_" + uuid4().hex)
        else:
            folder = tempfile.TemporaryDirectory(prefix="allowance-sweep-")
            self.addCleanup(folder.cleanup)
            with patch.object(settings, "lnbits_data_folder", folder.name):
                self.database = crud.AllowanceDatabase("ext_allowance_sweep")
        patcher = patch.object(crud, "db", self.database)
        patcher.start()
        self.addCleanup(patcher.stop)
        for migration in (
            migrations.m001_initial,
            migrations.m002_namespace_postgres_table,
            migrations.m003_namespace_cockroach_table,
            migrations.m004_pending_payment,
            migrations.m005_allowance_revision,
            migrations.m006_operational_history,
            migrations.m007_retry_and_local_schedule,
            migrations.m008_payment_logs,
            migrations.m009_occurrence_retries,
            migrations.m010_sweep,
        ):
            await migration(self.database)
        account = await create_account()
        self.user = account.id
        self.fund = await create_wallet(user_id=self.user, wallet_name="Fund")
        self.wallet_a = await create_wallet(
            user_id=self.user, wallet_name="Allowance A"
        )
        self.wallet_b = await create_wallet(
            user_id=self.user, wallet_name="Allowance B"
        )

    async def asyncTearDown(self):
        if not hasattr(self, "database"):
            return
        if self.database.type == POSTGRES:
            await self.database.execute(f"DROP SCHEMA {self.database.schema} CASCADE")
        await self.database.engine.dispose()
        await core_db.engine.dispose()

    async def credit(self, wallet, sats):
        await update_wallet_balance(await get_wallet(wallet.id), sats)

    async def balance(self, wallet) -> int:
        return (await get_wallet(wallet.id)).balance_msat

    async def sweep_row(self, due, source=None, **values):
        row = await crud.create_allowance(
            CreateAllowanceData(
                **{
                    "name": "sweep:0123456789ab",
                    "wallet": (source or self.wallet_a).id,
                    "kind": "sweep",
                    "sweep_wallet": self.fund.id,
                    "lightning_address": "",
                    "amount": 100000,
                    "start_datetime": due,
                    "next_payment_date": due,
                    "frequency_type": "weekly",
                    "memo": "Unspent allowance returned to Fund",
                    **values,
                }
            )
        )
        return await crud.get_allowance(row.id)

    async def scheduled_time(self) -> datetime:
        # Timestamps are stored to the second: keep earlier credits clearly before T.
        due = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(seconds=2)
        return due

    async def outgoing(self, wallet):
        return await get_payments(
            wallet_id=wallet.id, outgoing=True, complete=True, limit=100
        )

    async def test_sweep_moves_the_exact_balance_without_a_fee(self):
        await self.credit(self.wallet_a, 3000)
        due = await self.scheduled_time()
        row = await self.sweep_row(due)
        await wait_until(due)
        await tasks.process_allowance(row, datetime.now(timezone.utc))
        self.assertEqual(await self.balance(self.wallet_a), 0)
        self.assertEqual(await self.balance(self.fund), 3_000_000)
        [payment] = await self.outgoing(self.wallet_a)
        self.assertEqual(payment.amount, -3_000_000)
        self.assertEqual(payment.fee, 0)
        self.assertEqual(payment.extra["tag"], "allowance")
        self.assertTrue(payment.extra["sweep"])
        self.assertEqual(payment.memo, "Unspent allowance returned to Fund")
        history = await crud.get_payment_history(row.id)
        self.assertEqual(
            [(h["outcome"], h["payment_hash"]) for h in history],
            [("succeeded", payment.payment_hash)],
        )
        logs = {
            log["code"]: log["message"] for log in await crud.get_payment_logs(row.id)
        }
        self.assertEqual(logs["swept"], "Swept 3000 sats to wallet Fund.")
        loaded = await crud.get_allowance(row.id)
        self.assertEqual(loaded.next_payment_date, due + timedelta(days=7))
        self.assertIsNone(loaded.pending_payment_hash)

    async def test_second_run_of_the_same_occurrence_moves_nothing_more(self):
        await self.credit(self.wallet_a, 3000)
        due = await self.scheduled_time()
        row = await self.sweep_row(due)
        await wait_until(due)
        await tasks.process_allowance(row, datetime.now(timezone.utc))
        await self.credit(self.wallet_a, 25000)
        # Replay the same occurrence (for example a late or repeated run).
        await crud.update_next_payment_date(row.id, due)
        replay = await crud.get_allowance(row.id)
        self.assertEqual(await sweep.execute_sweep(replay), "empty")
        self.assertEqual(await self.balance(self.wallet_a), 25_000_000)
        self.assertEqual(await self.balance(self.fund), 3_000_000)
        self.assertEqual(len(await self.outgoing(self.wallet_a)), 1)

    async def test_late_sweep_takes_only_the_sats_from_before_its_time(self):
        await self.credit(self.wallet_a, 3000)
        due = await self.scheduled_time()
        row = await self.sweep_row(due)
        await wait_until(due + timedelta(seconds=1))
        # The 09:00 top-up lands before the delayed 08:55 sweep runs.
        await self.credit(self.wallet_a, 25000)
        await tasks.process_allowance(row, datetime.now(timezone.utc))
        self.assertEqual(await self.balance(self.wallet_a), 25_000_000)
        self.assertEqual(await self.balance(self.fund), 3_000_000)

    async def test_protect_window_leaves_a_top_up_that_arrived_early(self):
        await self.credit(self.wallet_a, 3000)
        await self.credit(self.wallet_b, 25000)  # unrelated wallet, untouched
        await asyncio.sleep(1.1)
        await self.credit(self.wallet_a, 25000)  # 1 s before T, inside the window
        due = await self.scheduled_time()
        row = await self.sweep_row(due, sweep_protect_minutes=180)
        await wait_until(due)
        await tasks.process_allowance(row, datetime.now(timezone.utc))
        # Both credits are inside the 3-hour window, so nothing is old enough.
        self.assertEqual(await self.balance(self.wallet_a), 28_000_000)
        self.assertEqual(await self.balance(self.wallet_b), 25_000_000)
        self.assertEqual(
            [h["outcome"] for h in await crud.get_payment_history(row.id)], ["empty"]
        )

    async def test_two_concurrent_runs_make_one_payment(self):
        await self.credit(self.wallet_a, 3000)
        due = await self.scheduled_time()
        row = await self.sweep_row(due)
        await wait_until(due)
        first, second = await asyncio.gather(
            sweep.execute_sweep(await crud.get_allowance(row.id)),
            sweep.execute_sweep(await crud.get_allowance(row.id)),
        )
        logs = [
            (log["code"], log["message"]) for log in await crud.get_payment_logs(row.id)
        ]
        self.assertIn(True, (first, second), logs)
        self.assertTrue({first, second} <= {True, None})
        self.assertEqual(len(await self.outgoing(self.wallet_a)), 1)
        self.assertEqual(await self.balance(self.wallet_a), 0)
        self.assertEqual(await self.balance(self.fund), 3_000_000)

    async def test_deleted_destination_or_foreign_wallet_is_never_paid(self):
        other = await create_account()
        foreign = await create_wallet(user_id=other.id, wallet_name="Elsewhere")
        await self.credit(self.wallet_a, 3000)
        due = await self.scheduled_time()
        foreign_row = await self.sweep_row(due, sweep_wallet=foreign.id)
        deleted_row = await self.sweep_row(due, source=self.wallet_a)
        await delete_wallet(user_id=self.user, wallet_id=self.fund.id)
        await wait_until(due)
        for row in (foreign_row, deleted_row):
            await tasks.process_allowance(row, datetime.now(timezone.utc))
            loaded = await crud.get_allowance(row.id)
            self.assertIsNone(loaded.pending_payment_hash)
            self.assertIsNotNone(loaded.retry_after)
            codes = [log["code"] for log in await crud.get_payment_logs(row.id)]
            self.assertIn("sweep_destination_invalid", codes)
        self.assertEqual(await self.balance(self.wallet_a), 3_000_000)
        self.assertEqual(await self.outgoing(self.wallet_a), [])
        self.assertEqual(await self.balance(foreign), 0)

    async def test_spend_between_balance_read_and_payment_is_retried(self):
        await self.credit(self.wallet_a, 3000)
        due = await self.scheduled_time()
        row = await self.sweep_row(due)
        await wait_until(due)
        real_create_invoice = sweep.create_invoice

        async def spend_then_invoice(**kwargs):
            # The person pays something out after the balance was read.
            await update_wallet_balance(await get_wallet(self.wallet_a.id), -1000)
            return await real_create_invoice(**kwargs)

        with patch.object(sweep, "create_invoice", spend_then_invoice):
            await tasks.process_allowance(row, datetime.now(timezone.utc))
        loaded = await crud.get_allowance(row.id)
        self.assertIsNone(loaded.pending_payment_hash)
        self.assertIsNotNone(loaded.retry_after)
        codes = [log["code"] for log in await crud.get_payment_logs(row.id)]
        self.assertIn("retry_scheduled", codes)
        self.assertNotIn("outcome_unknown", codes)
        self.assertEqual(await self.balance(self.fund), 0)
        # The retry reads a fresh balance and sweeps what is left.
        retry = loaded.model_copy(update={"retry_after": None})
        await crud.db.execute(
            f"UPDATE {crud.db.references_schema}maintable "
            "SET retry_after = NULL WHERE id = :id",
            {"id": row.id},
        )
        await tasks.process_allowance(retry, datetime.now(timezone.utc))
        self.assertEqual(await self.balance(self.wallet_a), 0)
        self.assertEqual(await self.balance(self.fund), 2_000_000)

    async def test_more_receipts_than_one_default_page_all_stay(self):
        # LNbits returns 10 payments unless told otherwise; all 12 must count.
        await self.credit(self.wallet_a, 3000)
        due = await self.scheduled_time()
        row = await self.sweep_row(due)
        await wait_until(due + timedelta(seconds=1))
        for _ in range(12):
            await self.credit(self.wallet_a, 100)
        await tasks.process_allowance(row, datetime.now(timezone.utc))
        self.assertEqual(await self.balance(self.wallet_a), 1_200_000)
        self.assertEqual(await self.balance(self.fund), 3_000_000)

    async def test_invoice_created_before_and_paid_after_the_time_is_not_swept(self):
        # The weekly top-up path: the Fund pays an invoice on the allowance wallet.
        # The invoice exists before the sweep time but is settled after it.
        await self.credit(self.wallet_a, 3000)
        await self.credit(self.fund, 25000)
        top_up = await create_invoice(
            wallet_id=self.wallet_a.id,
            amount=25000,
            memo="Weekly top-up",
            internal=True,
        )
        due = await self.scheduled_time()
        row = await self.sweep_row(due)
        await wait_until(due + timedelta(seconds=1))
        paid = await pay_invoice(wallet_id=self.fund.id, payment_request=top_up.bolt11)
        self.assertTrue(paid.success)
        await tasks.process_allowance(row, datetime.now(timezone.utc))
        self.assertEqual(await self.balance(self.wallet_a), 25_000_000)
        self.assertEqual(await self.balance(self.fund), 3_000_000)
