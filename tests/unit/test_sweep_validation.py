import json
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI
from lnbits.core.models import Wallet
from lnbits.extensions.allowance import sweep, views_api
from lnbits.extensions.allowance.models import Allowance, AllowanceCreateRequest
from lnbits.extensions.allowance.payment_retry import payment_snapshot
from pydantic import ValidationError

START = "2090-01-06T08:55:00Z"


def wallet(wallet_id, user="owner"):
    return Wallet(
        id=wallet_id,
        name=wallet_id.title(),
        user=user,
        adminkey="synthetic-admin",
        inkey="synthetic-invoice",
    )


def sweep_body(**values):
    return {
        "name": "sweep:0123456789ab",
        "kind": "sweep",
        "sweep_wallet": "fund",
        "amount": 100000,
        "memo": "Unspent allowance returned to Fund",
        "start_datetime": START,
        "frequency_type": "weekly",
        "timezone_name": "Europe/London",
        "sweep_protect_minutes": 180,
        **values,
    }


class SweepRequestTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.caller = SimpleNamespace(id="wallet", user="owner")
        self.super_user = False
        app = FastAPI()
        app.include_router(views_api.allowance_api_router)
        app.dependency_overrides[views_api.require_admin_key] = lambda: self.caller
        app.dependency_overrides[views_api.require_invoice_key] = lambda: self.caller
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        )
        self.wallets = {"wallet": wallet("wallet"), "fund": wallet("fund")}
        lookup = AsyncMock(
            side_effect=lambda wallet_id, **_: self.wallets.get(wallet_id)
        )
        patcher = patch.object(sweep, "get_wallet", lookup)
        patcher.start()
        self.addCleanup(patcher.stop)
        users = patch.object(
            views_api,
            "get_user",
            AsyncMock(
                side_effect=lambda user_id: SimpleNamespace(super_user=self.super_user)
            ),
        )
        users.start()
        self.addCleanup(users.stop)

    async def asyncTearDown(self):
        await self.client.aclose()

    def sweep_row(self, **values):
        return Allowance(
            **{
                "id": "sweep",
                "wallet": "wallet",
                "name": "sweep:0123456789ab",
                "kind": "sweep",
                "sweep_wallet": "fund",
                "amount": 100000,
                "lightning_address": "",
                "frequency_type": "weekly",
                "start_datetime": datetime(2090, 1, 6, tzinfo=timezone.utc),
                "next_payment_date": datetime(2090, 1, 6, tzinfo=timezone.utc),
                **values,
            }
        )

    def payment_row(self):
        return self.sweep_row(
            kind="payment", sweep_wallet=None, lightning_address="a@example.invalid"
        )

    async def test_sweep_is_created_without_a_lightning_address(self):
        with patch.object(
            views_api,
            "create_allowance",
            AsyncMock(side_effect=lambda data: Allowance(**data.model_dump())),
        ) as save:
            response = await self.client.post("/api/v1/allowance", json=sweep_body())
            self.assertEqual(response.status_code, 201, response.text)
            data = save.await_args.args[0]
            self.assertEqual(data.kind, "sweep")
            self.assertEqual(data.lightning_address, "")
            self.assertEqual(data.sweep_wallet, "fund")
            self.assertEqual(data.sweep_protect_minutes, 180)
            self.assertEqual(data.wallet, "wallet")
            self.assertEqual(data.timezone_name, "Europe/London")

    async def test_invalid_sweep_requests_never_write(self):
        for name, body in {
            "lightning address": sweep_body(lightning_address="a@example.invalid"),
            "fiat": sweep_body(currency="USD"),
            "no destination": {
                k: v for k, v in sweep_body().items() if k != "sweep_wallet"
            },
            "negative window": sweep_body(sweep_protect_minutes=-1),
            "window over a week": sweep_body(sweep_protect_minutes=10081),
            "string window": sweep_body(sweep_protect_minutes="5"),
            "fractional sats": sweep_body(amount=0.5),
            "unknown kind": sweep_body(kind="drain"),
            "same wallet": sweep_body(sweep_wallet="wallet"),
            "foreign wallet": sweep_body(sweep_wallet="stranger"),
        }.items():
            self.wallets["stranger"] = wallet("stranger", user="other")
            with self.subTest(name), patch.object(
                views_api, "create_allowance", AsyncMock()
            ) as save:
                response = await self.client.post("/api/v1/allowance", json=body)
                self.assertEqual(response.status_code, 422, response.text)
                save.assert_not_awaited()

    async def test_foreign_and_missing_destinations_share_one_error(self):
        self.wallets["stranger"] = wallet("stranger", user="other")
        texts = set()
        for destination in ("stranger", "missing"):
            with patch.object(views_api, "create_allowance", AsyncMock()) as save:
                response = await self.client.post(
                    "/api/v1/allowance", json=sweep_body(sweep_wallet=destination)
                )
                self.assertEqual(response.status_code, 422)
                texts.add(response.json()["detail"])
                save.assert_not_awaited()
        self.assertEqual(texts, {sweep.SWEEP_DESTINATION_ERROR})

    async def test_sweep_cannot_be_created_with_another_wallets_key(self):
        with patch.object(views_api, "create_allowance", AsyncMock()) as save:
            response = await self.client.post(
                "/api/v1/allowance", json=sweep_body(wallet="victim-source")
            )
            self.assertEqual(response.status_code, 403)
            save.assert_not_awaited()

    def test_payment_requests_keep_their_rules(self):
        base = {
            "name": "Pocket money",
            "amount": 1,
            "start_datetime": START,
            "lightning_address": "a@example.invalid",
        }
        self.assertEqual(AllowanceCreateRequest(**base).kind, "payment")
        for invalid in (
            {k: v for k, v in base.items() if k != "lightning_address"},
            {**base, "sweep_wallet": "fund"},
            {**base, "sweep_protect_minutes": 5},
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValidationError):
                AllowanceCreateRequest(**invalid)

    async def test_kind_cannot_change(self):
        for row, kind in ((self.sweep_row(), "payment"), (self.payment_row(), "sweep")):
            with self.subTest(kind=kind), patch.object(
                views_api, "get_allowance", AsyncMock(return_value=row)
            ), patch.object(views_api, "update_allowance", AsyncMock()) as save:
                response = await self.client.put(
                    "/api/v1/allowance/sweep", json={"revision": 0, "kind": kind}
                )
                self.assertEqual(response.status_code, 422)
                save.assert_not_awaited()

    async def test_invalid_sweep_updates_never_write(self):
        self.wallets["stranger"] = wallet("stranger", user="other")
        for payload in (
            {"lightning_address": "a@example.invalid"},
            {"currency": "USD"},
            {"sweep_wallet": "stranger"},
            {"sweep_wallet": "wallet"},
            {"sweep_protect_minutes": 10081},
            {"amount": 0.5},
        ):
            with self.subTest(payload=payload), patch.object(
                views_api, "get_allowance", AsyncMock(return_value=self.sweep_row())
            ), patch.object(views_api, "update_allowance", AsyncMock()) as save:
                response = await self.client.put(
                    "/api/v1/allowance/sweep", json={"revision": 0, **payload}
                )
                self.assertEqual(response.status_code, 422, response.text)
                save.assert_not_awaited()

    async def test_payment_rows_cannot_gain_sweep_fields(self):
        for payload in ({"sweep_wallet": "fund"}, {"sweep_protect_minutes": 5}):
            with self.subTest(payload=payload), patch.object(
                views_api, "get_allowance", AsyncMock(return_value=self.payment_row())
            ), patch.object(views_api, "update_allowance", AsyncMock()) as save:
                response = await self.client.put(
                    "/api/v1/allowance/sweep", json={"revision": 0, **payload}
                )
                self.assertEqual(response.status_code, 422)
                save.assert_not_awaited()

    async def test_valid_sweep_update_and_pause_with_a_deleted_destination(self):
        self.wallets["savings"] = wallet("savings")
        row = self.sweep_row()
        with patch.object(
            views_api, "get_allowance", AsyncMock(return_value=row)
        ), patch.object(
            views_api, "update_allowance", AsyncMock(return_value=row)
        ) as save:
            response = await self.client.put(
                "/api/v1/allowance/sweep",
                json={
                    "revision": 0,
                    "sweep_wallet": "savings",
                    "sweep_protect_minutes": 30,
                    "amount": 5000,
                },
            )
            self.assertEqual(response.status_code, 200, response.text)
            data = save.await_args.args[0]
            self.assertEqual(
                (data.sweep_wallet, data.sweep_protect_minutes), ("savings", 30)
            )
        del self.wallets["fund"]
        with patch.object(
            views_api, "get_allowance", AsyncMock(return_value=row)
        ), patch.object(
            views_api, "update_allowance", AsyncMock(return_value=row)
        ) as save:
            response = await self.client.put(
                "/api/v1/allowance/sweep", json={"revision": 0, "active": False}
            )
            self.assertEqual(response.status_code, 200, response.text)

    async def test_super_user_cannot_point_a_sweep_at_a_foreign_wallet(self):
        # The caller is a super user editing someone else's sweep. The destination
        # is checked against the source wallet's owner, not against the caller.
        self.super_user = True
        self.wallets["victim-source"] = wallet("victim-source", user="victim")
        row = self.sweep_row(wallet="victim-source", sweep_wallet="victim-fund")
        self.wallets["victim-fund"] = wallet("victim-fund", user="victim")
        with patch.object(
            views_api, "get_allowance", AsyncMock(return_value=row)
        ), patch.object(views_api, "update_allowance", AsyncMock()) as save:
            response = await self.client.put(
                "/api/v1/allowance/sweep",
                json={"revision": 0, "sweep_wallet": "wallet"},
            )
            self.assertEqual(response.status_code, 422)
            self.assertEqual(response.json()["detail"], sweep.SWEEP_DESTINATION_ERROR)
            save.assert_not_awaited()

    def test_payment_snapshot_is_unchanged_for_payment_rows(self):
        # Byte-identical to 1.2.4, so recorded failures do not read "details changed".
        self.assertEqual(
            payment_snapshot(self.payment_row()),
            '{"amount": 100000.0, "currency": "sats", '
            '"lightning_address": "a@example.invalid", "memo": ""}',
        )
        details = json.loads(payment_snapshot(self.sweep_row()))
        self.assertEqual(details["kind"], "sweep")
        self.assertEqual(details["sweep_wallet"], "fund")
        self.assertEqual(details["sweep_protect_minutes"], 0)
