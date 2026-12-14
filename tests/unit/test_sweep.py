import asyncio
import unittest
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from lnbits.core.models import Wallet
from lnbits.extensions.allowance import sweep, tasks, views_api
from lnbits.extensions.allowance.models import Allowance

T = datetime(2020, 1, 6, 8, 55, tzinfo=timezone.utc)


def wallet(wallet_id, user="owner", balance_msat=0, **values):
    return Wallet(
        id=wallet_id,
        name=values.pop("name", wallet_id.title()),
        user=user,
        adminkey="synthetic-admin",
        inkey="synthetic-invoice",
        balance_msat=balance_msat,
        **values,
    )


def incoming(msat, at, settled=None):
    return SimpleNamespace(amount=msat, success=True, time=at, updated_at=settled or at)


def no_fee(amount_msat, internal=False):
    return 0


class SweepAmountTests(unittest.TestCase):
    def allowance(self, **values):
        return Allowance(
            **{
                "id": "sweep",
                "wallet": "source",
                "name": "Sweep",
                "kind": "sweep",
                "sweep_wallet": "fund",
                "amount": 100000,
                "lightning_address": "",
                "frequency_type": "weekly",
                "start_datetime": T,
                "next_payment_date": T,
                **values,
            }
        )

    def sats(self, balance_msat, payments=(), fee=no_fee, **values):
        return sweep.sweepable_sats(
            self.allowance(**values), balance_msat, list(payments), fee
        )

    def test_whole_balance_without_recent_receipts(self):
        self.assertEqual(self.sats(3_000_000), (3000, False))

    def test_receipts_at_or_after_the_scheduled_time_stay(self):
        payments = [incoming(25_000_000, T), incoming(1_000, T + timedelta(hours=2))]
        self.assertEqual(self.sats(28_001_000, payments), (3000, False))

    def test_receipts_before_the_scheduled_time_are_swept(self):
        payments = [incoming(5_000_000, T - timedelta(seconds=1))]
        self.assertEqual(self.sats(5_000_000, payments), (5000, False))

    def test_protect_window_leaves_recent_receipts(self):
        payments = [incoming(25_000_000, T - timedelta(minutes=55))]
        self.assertEqual(
            self.sats(28_000_000, payments, sweep_protect_minutes=180), (3000, False)
        )
        self.assertEqual(
            self.sats(28_000_000, payments, sweep_protect_minutes=30), (28000, False)
        )

    def test_invoice_created_before_and_settled_after_the_time_stays(self):
        payments = [incoming(25_000_000, T - timedelta(minutes=5), T + timedelta(1))]
        self.assertEqual(self.sats(28_000_000, payments), (3000, False))

    def test_spent_new_allowance_sweeps_nothing(self):
        payments = [incoming(25_000_000, T + timedelta(minutes=1))]
        self.assertEqual(self.sats(20_000_000, payments), (0, False))

    def test_cap_limits_the_sweep_and_is_reported(self):
        self.assertEqual(self.sats(150_000_000, amount=100000), (100000, True))

    def test_millisatoshi_remainder_stays(self):
        self.assertEqual(self.sats(3_000_999), (3000, False))
        self.assertEqual(self.sats(999), (0, False))

    def test_naive_payment_times_are_utc(self):
        naive = (T + timedelta(minutes=1)).replace(tzinfo=None)
        self.assertEqual(self.sats(3_000_000, [incoming(3_000_000, naive)]), (0, False))

    def test_internal_service_fee_fits_inside_the_old_balance(self):
        def one_percent(amount_msat, internal=False):
            self.assertTrue(internal)
            return amount_msat // 100

        sats, _ = self.sats(10_100_000, fee=one_percent)
        self.assertEqual(sats, 10000)
        self.assertLessEqual(sats * 1000 + one_percent(sats * 1000, True), 10_100_000)


class SweepDestinationTests(unittest.IsolatedAsyncioTestCase):
    async def check(self, wallets, source="source", destination="fund"):
        lookup = AsyncMock(side_effect=lambda wallet_id, **_: wallets.get(wallet_id))
        with patch.object(sweep, "get_wallet", lookup):
            return await sweep.validate_sweep_wallets(source, destination)

    async def test_same_account_destination_is_accepted(self):
        wallets = {"source": wallet("source"), "fund": wallet("fund")}
        source, destination = await self.check(wallets)
        self.assertEqual((source.id, destination.id), ("source", "fund"))

    async def test_invalid_destinations_share_one_error(self):
        cases = {
            "missing": ({"source": wallet("source")}, "fund"),
            "empty": ({"source": wallet("source")}, ""),
            "same as source": ({"source": wallet("source")}, "source"),
            "other user": (
                {"source": wallet("source"), "fund": wallet("fund", user="other")},
                "fund",
            ),
            "shared": (
                {
                    "source": wallet("source"),
                    "fund": wallet(
                        "fund", wallet_type="lightning-shared", shared_wallet_id="x"
                    ),
                },
                "fund",
            ),
            "deleted": (
                {"source": wallet("source"), "fund": wallet("fund", deleted=True)},
                "fund",
            ),
            "missing source": ({"fund": wallet("fund")}, "fund"),
        }
        for name, (wallets, destination) in cases.items():
            with self.subTest(name):
                with self.assertRaises(sweep.SweepDestinationError) as error:
                    await self.check(wallets, destination=destination)
                self.assertEqual(str(error.exception), sweep.SWEEP_DESTINATION_ERROR)


class SweepExecutionTests(unittest.IsolatedAsyncioTestCase):
    def allowance(self, **values):
        return Allowance(
            **{
                "id": "sweep",
                "wallet": "source",
                "name": "Sweep",
                "kind": "sweep",
                "sweep_wallet": "fund",
                "amount": 100000,
                "lightning_address": "",
                "memo": "Unspent allowance returned to Fund",
                "frequency_type": "weekly",
                "start_datetime": T,
                "next_payment_date": T,
                **values,
            }
        )

    def prepare(self, stack, allowance, balance_msat=3_000_000, payments=()):
        wallets = {
            "source": wallet("source", balance_msat=balance_msat),
            "fund": wallet("fund", name="Fund"),
        }
        mocks = {
            "get_wallet": stack.enter_context(
                patch.object(
                    sweep,
                    "get_wallet",
                    AsyncMock(side_effect=lambda wallet_id, **_: wallets[wallet_id]),
                )
            ),
            "get_payments": stack.enter_context(
                patch.object(
                    sweep, "get_payments", AsyncMock(return_value=list(payments))
                )
            ),
        }
        for name, value in {
            "get_allowance": allowance,
            "claim_payment": True,
            "create_invoice": SimpleNamespace(
                payment_hash="sweep-hash", bolt11="lnbcrt-sweep", amount=None
            ),
            "get_standalone_payment": None,
            "update_allowance_error": True,
            "update_allowance_success": True,
            "record_payment_log": None,
            "pay_invoice": SimpleNamespace(
                amount=-3_000_000,
                fee=0,
                extra={
                    "allowance_id": allowance.id,
                    "scheduled_at": int(T.timestamp()),
                },
                success=True,
                pending=False,
            ),
        }.items():
            mocks[name] = stack.enter_context(
                patch.object(sweep, name, AsyncMock(return_value=value))
            )
        mocks["create_invoice"].side_effect = lambda **kwargs: SimpleNamespace(
            payment_hash="sweep-hash",
            bolt11="lnbcrt-sweep",
            amount=kwargs["amount"] * 1000,
        )
        mocks["defer_payment"] = stack.enter_context(
            patch.object(tasks, "defer_payment", AsyncMock(return_value=True))
        )
        stack.enter_context(patch.object(sweep, "fee_reserve_total", no_fee))
        return mocks

    async def test_sweeps_the_old_balance_into_the_destination(self):
        allowance = self.allowance()
        with ExitStack() as stack:
            mocks = self.prepare(stack, allowance)
            self.assertIs(await sweep.execute_sweep(allowance), True)
            invoice = mocks["create_invoice"].call_args.kwargs
            self.assertEqual(invoice["wallet_id"], "fund")
            self.assertEqual(invoice["amount"], 3000)
            self.assertTrue(invoice["internal"])
            self.assertLessEqual(invoice["expiry"], 600)
            self.assertTrue(invoice["extra"]["sweep"])
            payment = mocks["pay_invoice"].await_args.kwargs
            self.assertEqual(payment["wallet_id"], "source")
            self.assertEqual(payment["payment_request"], "lnbcrt-sweep")
            self.assertEqual(payment["max_sat"], 3000)
            self.assertEqual(payment["tag"], "allowance")
            self.assertTrue(payment["extra"]["sweep"])
            self.assertEqual(payment["extra"]["allowance_id"], allowance.id)
            self.assertEqual(payment["extra"]["scheduled_at"], int(T.timestamp()))
            self.assertNotIn("fund", str(payment["extra"]))
            mocks["claim_payment"].assert_awaited_once_with(allowance, "sweep-hash")
            codes = [
                call.args[2] for call in mocks["record_payment_log"].await_args_list
            ]
            self.assertEqual(codes, ["swept"])
            self.assertIn("3000 sats", mocks["record_payment_log"].await_args.args[3])
            self.assertIn("Fund", mocks["record_payment_log"].await_args.args[3])

    async def test_receipts_since_the_scheduled_time_are_never_swept(self):
        allowance = self.allowance()
        with ExitStack() as stack:
            mocks = self.prepare(
                stack,
                allowance,
                balance_msat=28_000_000,
                payments=[incoming(25_000_000, T + timedelta(seconds=30))],
            )
            self.assertIs(await sweep.execute_sweep(allowance), True)
            self.assertEqual(mocks["pay_invoice"].await_args.kwargs["max_sat"], 3000)
            query = mocks["get_payments"].await_args.kwargs
            self.assertEqual(query["wallet_id"], "source")
            self.assertTrue(query["incoming"] and query["complete"])
            self.assertLessEqual(query["since"], int(T.timestamp()) - 24 * 3600)
            # LNbits pages payments 10 at a time unless told otherwise.
            self.assertGreater(query["limit"], 10)

    async def test_zero_and_dust_end_empty_without_invoice_or_payment(self):
        for balance in (0, 999):
            with self.subTest(balance=balance), ExitStack() as stack:
                allowance = self.allowance()
                mocks = self.prepare(stack, allowance, balance_msat=balance)
                self.assertEqual(await sweep.execute_sweep(allowance), "empty")
                mocks["create_invoice"].assert_not_called()
                mocks["claim_payment"].assert_not_awaited()
                mocks["pay_invoice"].assert_not_awaited()
                mocks["defer_payment"].assert_not_awaited()

    async def test_cap_is_applied_and_logged(self):
        allowance = self.allowance(amount=1000)
        with ExitStack() as stack:
            mocks = self.prepare(stack, allowance, balance_msat=3_000_000)
            self.assertIs(await sweep.execute_sweep(allowance), True)
            self.assertEqual(mocks["pay_invoice"].await_args.kwargs["max_sat"], 1000)
            codes = [
                call.args[2] for call in mocks["record_payment_log"].await_args_list
            ]
            self.assertEqual(codes, ["sweep_capped", "swept"])

    async def test_invalid_destination_never_creates_or_pays(self):
        allowance = self.allowance()
        for owner in ("other", None):
            with self.subTest(owner=owner), ExitStack() as stack:
                mocks = self.prepare(stack, allowance)
                fund = None if owner is None else wallet("fund", user=owner)
                mocks["get_wallet"].side_effect = lambda wallet_id, fund=fund, **_: (
                    wallet("source", balance_msat=3_000_000)
                    if wallet_id == "source"
                    else fund
                )
                self.assertIsNone(await sweep.execute_sweep(allowance))
                mocks["create_invoice"].assert_not_called()
                mocks["pay_invoice"].assert_not_awaited()
                self.assertEqual(
                    mocks["update_allowance_error"].await_args.kwargs["code"],
                    "sweep_destination_invalid",
                )
                mocks["defer_payment"].assert_awaited_once()

    async def test_refused_claim_never_pays(self):
        allowance = self.allowance()
        with ExitStack() as stack:
            mocks = self.prepare(stack, allowance)
            mocks["claim_payment"].return_value = False
            self.assertIsNone(await sweep.execute_sweep(allowance))
            mocks["pay_invoice"].assert_not_awaited()

    async def test_stale_or_paused_rows_never_pay(self):
        for current in (
            self.allowance(revision=1),
            self.allowance(active=False),
            None,
        ):
            with self.subTest(current=current), ExitStack() as stack:
                allowance = self.allowance()
                mocks = self.prepare(stack, allowance)
                mocks["get_allowance"].return_value = current
                self.assertIsNone(await sweep.execute_sweep(allowance))
                mocks["create_invoice"].assert_not_called()
                mocks["pay_invoice"].assert_not_awaited()

    async def test_insufficient_balance_after_claim_releases_and_retries(self):
        allowance = self.allowance()
        with ExitStack() as stack:
            mocks = self.prepare(stack, allowance)
            mocks["pay_invoice"].side_effect = ValueError("Insufficient balance.")
            self.assertIsNone(await sweep.execute_sweep(allowance))
            mocks["get_standalone_payment"].assert_awaited_once_with(
                "sweep-hash", wallet_id="source"
            )
            mocks["defer_payment"].assert_awaited_once()
            codes = [
                call.kwargs.get("code")
                for call in mocks["update_allowance_error"].await_args_list
            ]
            self.assertNotIn("outcome_unknown", codes)

    async def test_owned_outgoing_row_after_an_error_is_reconciled(self):
        allowance = self.allowance()
        paid = SimpleNamespace(
            amount=-3_000_000,
            extra={"allowance_id": allowance.id, "scheduled_at": int(T.timestamp())},
            success=True,
            pending=False,
        )
        with ExitStack() as stack:
            mocks = self.prepare(stack, allowance)
            mocks["pay_invoice"].side_effect = TimeoutError()
            mocks["get_standalone_payment"].return_value = paid
            with patch.object(
                tasks, "get_standalone_payment", AsyncMock(return_value=paid)
            ), patch.object(
                tasks, "update_allowance_success", AsyncMock(return_value=True)
            ):
                self.assertIs(await sweep.execute_sweep(allowance), True)
            mocks["defer_payment"].assert_not_awaited()

    async def test_lookup_failure_after_an_error_keeps_the_claim(self):
        allowance = self.allowance()
        with ExitStack() as stack:
            mocks = self.prepare(stack, allowance)
            mocks["pay_invoice"].side_effect = TimeoutError()
            mocks["get_standalone_payment"].side_effect = RuntimeError("database")
            self.assertIsNone(await sweep.execute_sweep(allowance))
            mocks["defer_payment"].assert_not_awaited()

    async def test_cancelled_sweep_never_releases_claim(self):
        allowance = self.allowance()
        with ExitStack() as stack:
            mocks = self.prepare(stack, allowance)
            mocks["pay_invoice"].side_effect = asyncio.CancelledError
            with self.assertRaises(asyncio.CancelledError):
                await sweep.execute_sweep(allowance)
            mocks["defer_payment"].assert_not_awaited()

    def claimed_invoice(self, mocks, created):
        invoice = SimpleNamespace(amount=3_000_000, time=created, created_at=created)
        mocks["get_standalone_payment"].side_effect = lambda payment_hash, **kw: (
            invoice if kw.get("incoming") else None
        )

    async def test_crash_after_claim_without_outgoing_row_is_retried(self):
        allowance = self.allowance(pending_payment_hash="sweep-hash")
        with ExitStack() as stack:
            mocks = self.prepare(stack, allowance)
            self.claimed_invoice(
                mocks, datetime.now(timezone.utc) - timedelta(minutes=5)
            )
            with patch.object(tasks, "finish_payment_attempt", AsyncMock()) as finish:
                await tasks.process_allowance(allowance, T + timedelta(minutes=1))
            mocks["get_standalone_payment"].assert_any_await(
                "sweep-hash", wallet_id="source"
            )
            mocks["defer_payment"].assert_awaited_once()
            mocks["pay_invoice"].assert_not_awaited()
            finish.assert_not_awaited()

    async def test_fresh_claim_of_another_attempt_is_left_alone(self):
        # A claim seconds old may belong to an attempt still paying in another
        # LNbits process; only a claim older than one poll is treated as unsent.
        allowance = self.allowance(pending_payment_hash="sweep-hash")
        with ExitStack() as stack:
            mocks = self.prepare(stack, allowance)
            self.claimed_invoice(mocks, datetime.now(timezone.utc))
            with patch.object(tasks, "finish_payment_attempt", AsyncMock()) as finish:
                await tasks.process_allowance(allowance, T + timedelta(minutes=1))
            mocks["defer_payment"].assert_not_awaited()
            finish.assert_not_awaited()

    async def test_crash_after_claim_with_owned_success_is_recorded_once(self):
        allowance = self.allowance(pending_payment_hash="sweep-hash")
        paid = SimpleNamespace(
            amount=-3_000_000,
            extra={"allowance_id": allowance.id, "scheduled_at": int(T.timestamp())},
            success=True,
            pending=False,
        )
        with ExitStack() as stack:
            mocks = self.prepare(stack, allowance)
            mocks["get_standalone_payment"].return_value = paid
            with patch.object(
                tasks, "get_standalone_payment", AsyncMock(return_value=paid)
            ), patch.object(
                tasks, "update_allowance_success", AsyncMock(return_value=True)
            ), patch.object(
                tasks, "finish_payment_attempt", AsyncMock()
            ) as finish:
                await tasks.process_allowance(allowance, T + timedelta(minutes=1))
            finish.assert_awaited_once()
            self.assertIs(finish.await_args.args[2], True)
            mocks["defer_payment"].assert_not_awaited()
            mocks["pay_invoice"].assert_not_awaited()

    async def test_process_routes_rows_by_kind(self):
        with patch.object(
            tasks, "execute_sweep", AsyncMock(return_value="empty")
        ) as swept, patch.object(
            tasks, "execute_lightning_address_payment", AsyncMock()
        ) as paid, patch.object(
            tasks, "finish_payment_attempt", AsyncMock()
        ) as finish:
            await tasks.process_allowance(self.allowance(), T + timedelta(minutes=1))
            swept.assert_awaited_once()
            paid.assert_not_awaited()
            self.assertEqual(finish.await_args.args[2], "empty")

    async def test_full_page_of_recent_receipts_refuses_the_sweep(self):
        # One stable query; a full page could hide receipts, so nothing is swept.
        receipt = incoming(1000, T + timedelta(minutes=1))
        allowance = self.allowance()
        with ExitStack() as stack:
            mocks = self.prepare(
                stack, allowance, balance_msat=5_000_000, payments=[receipt] * 1000
            )
            self.assertIsNone(await sweep.execute_sweep(allowance))
            query = mocks["get_payments"].await_args.kwargs
            self.assertEqual(query["limit"], 1000)
            self.assertNotIn("offset", query)
            mocks["get_payments"].assert_awaited_once()
            mocks["create_invoice"].assert_not_called()
            mocks["pay_invoice"].assert_not_awaited()
            self.assertEqual(
                mocks["update_allowance_error"].await_args.kwargs["stage"],
                "sweep_balance",
            )
            mocks["defer_payment"].assert_awaited_once()

    async def test_recent_receipts_under_the_limit_are_read_in_one_query(self):
        receipts = [incoming(1000, T)] * 999
        with patch.object(
            sweep, "get_payments", AsyncMock(return_value=receipts)
        ) as read:
            self.assertEqual(
                len(await sweep.recent_incoming("source", T - timedelta(days=1))), 999
            )
            read.assert_awaited_once()
            self.assertEqual(read.await_args.kwargs["limit"], 1000)
            self.assertNotIn("offset", read.await_args.kwargs)

    async def test_stalled_payment_in_this_process_keeps_its_claim(self):
        # pay_invoice stalls for longer than the 60 s rule. Neither the next poll
        # nor the reconcile endpoint may release the claim and pay a second time.
        allowance = self.allowance()
        release = asyncio.Event()
        started = asyncio.Event()
        with ExitStack() as stack:
            mocks = self.prepare(stack, allowance)
            self.claimed_invoice(
                mocks, datetime.now(timezone.utc) - timedelta(minutes=5)
            )
            paid = mocks["pay_invoice"].return_value

            async def stall(**_):
                started.set()
                await release.wait()
                return paid

            mocks["pay_invoice"].side_effect = stall
            first = asyncio.create_task(sweep.execute_sweep(allowance))
            await asyncio.wait_for(started.wait(), 5)
            claimed = self.allowance(pending_payment_hash="sweep-hash")
            with patch.object(tasks, "finish_payment_attempt", AsyncMock()) as finish:
                await tasks.process_allowance(claimed, T + timedelta(minutes=2))
                finish.assert_not_awaited()
            with patch.object(
                views_api, "get_allowance", AsyncMock(return_value=claimed)
            ), patch.object(
                views_api, "finish_payment_attempt", AsyncMock(), create=True
            ):
                result = await views_api.api_allowance_reconcile(
                    claimed.id, SimpleNamespace(id="source")
                )
            self.assertTrue(result["pending"])
            mocks["defer_payment"].assert_not_awaited()
            self.assertEqual(mocks["pay_invoice"].await_count, 1)
            release.set()
            self.assertIs(await first, True)
            # Once the attempt has finished, the 60 s rule applies again.
            self.assertNotIn(allowance.id, sweep._in_flight)

    async def test_unsent_sweep_out_of_retry_time_releases_its_claim(self):
        # No outgoing payment exists, so history must not keep the invoice hash:
        # that would read "This payment was submitted" and block a manual retry.
        allowance = self.allowance(
            pending_payment_hash="sweep-hash",
            retry_deadline=datetime.now(timezone.utc) - timedelta(minutes=1),
        )
        with ExitStack() as stack:
            mocks = self.prepare(stack, allowance)
            self.claimed_invoice(
                mocks, datetime.now(timezone.utc) - timedelta(minutes=5)
            )
            release = stack.enter_context(
                patch.object(
                    sweep, "release_unsent_claim", AsyncMock(return_value=True)
                )
            )
            seen = {}

            async def finish(row, next_date, outcome):
                seen["hash"], seen["outcome"] = row.pending_payment_hash, outcome

            with patch.object(tasks, "finish_payment_attempt", finish):
                await tasks.process_allowance(allowance, T + timedelta(days=2))
            release.assert_awaited_once()
            self.assertEqual(release.await_args.args[0].id, allowance.id)
            self.assertEqual(seen, {"hash": None, "outcome": False})
            mocks["defer_payment"].assert_not_awaited()
