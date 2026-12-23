import json
import os
import sqlite3
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest.mock import Mock, patch
from urllib.parse import quote

from invoices import MARKETS, Orders, sdk, units


class Payments(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.treasury = "0x" + "1" * 40
        self.provider = Mock(side_effect=self.respond)
        self.orders = Orders(self.db, "bsc", self.treasury, self.provider)
        self.args = ("order-1", "PD-001", "1.25")
        self.result = dict(status="paid", paid=True, received=str(7 + units("1.25")))
        self.empty = dict(status="pending", paid=False, received="7", paymentObserved=False)
        self.patch = {}

    def respond(self, operation, network, treasury, request):
        if operation == "checkOrder":
            return self.result
        chain, symbol, token = MARKETS[network]
        invoice = dict(request, chainId=chain, token=token, symbol=symbol, network=network,
                       treasury=treasury, id="example", address="0x" + "2" * 40,
                       baseline="7", due=str(units(request["amount"])), decimals=18,
                       expiresAt=4102444800000)
        invoice.update(self.patch)
        return invoice

    def test_exact_and_single_claim(self):
        self.orders.create(*self.args)
        self.assertIsNone(self.orders.claim("order-1"))
        for _ in range(2):
            self.assertEqual(self.orders.check("order-1"), "ready")
        self.assertEqual(self.orders.claim("order-1"), dict(order="order-1", sku="PD-001"))
        self.assertEqual(self.orders.check("order-1"), "claimed")
        self.assertIsNone(self.orders.claim("order-1"))

    def test_testnet_cannot_ship(self):
        orders = Orders(self.db, "sp-testnet", self.treasury, self.provider)
        orders.create(*self.args)
        self.assertEqual(orders.check("order-1"), "test_paid")
        self.assertIsNone(orders.claim("order-1"))
        with self.assertRaises(ValueError):
            orders.confirm("order-1", "PD-001", "fulfillment-001")
        self.assertEqual(orders.unconfirmed(), [])
        with self.assertRaises(ValueError):
            self.orders.check("order-1")

    def test_claim_confirmation_is_recoverable_and_idempotent(self):
        self.orders.create(*self.args)
        self.orders.check("order-1")
        with patch("invoices.time.time", return_value=100):
            self.orders.claim("order-1")
        restarted = Orders(self.db, "bsc", self.treasury, self.provider)
        self.assertIsNone(restarted.claim("order-1"))
        self.assertEqual(restarted.unconfirmed(), [
            {"order": "order-1", "sku": "PD-001", "claimed_at": 100}
        ])
        with patch("invoices.time.time", return_value=200):
            record = restarted.confirm("order-1", "PD-001", "fulfillment-001")
        self.assertEqual(record["state"], "delivered")
        self.assertEqual(record["claimed_at"], 100)
        self.assertEqual(record["delivered_at"], 200)
        self.assertNotIn("fulfillment-001", str(record))
        self.assertEqual(self.orders.confirm("order-1", "PD-001", "fulfillment-001"), record)
        self.assertEqual(self.orders.unconfirmed(), [])
        self.assertEqual(self.orders.delivery("order-1"), record)
        self.assertEqual(self.orders.check("order-1"), "delivered")
        self.assertIsNone(self.orders.claim("order-1"))
        with self.assertRaises(ValueError):
            self.orders.confirm("order-1", "PD-001", "other-receipt")
        self.assertEqual(self.orders.delivery("order-1"), record)

    def test_wrong_receipt_merchant_or_unclaimed_order_cannot_confirm(self):
        self.orders.create(*self.args)
        args = ("order-1", "PD-001", "fulfillment-001")
        with self.assertRaises(ValueError):
            self.orders.confirm(*args)
        self.orders.check("order-1")
        with self.assertRaises(ValueError):
            self.orders.confirm(*args)
        self.orders.claim("order-1")
        for sku, receipt in [("PD-002", "fulfillment-001"), ("PD-001", ""),
                             ("PD-001", "https://merchant/receipt")]:
            with self.assertRaises(ValueError):
                self.orders.confirm("order-1", sku, receipt)
        changed = Orders(self.db, "bsc", "new-treasury", self.provider)
        with self.assertRaises(ValueError):
            changed.confirm(*args)
        self.assertEqual(changed.unconfirmed(), [])
        self.assertEqual(self.orders.delivery("order-1")["state"], "claimed")

    def test_receipt_can_confirm_only_one_order(self):
        for ref in ("order-1", "order-2"):
            self.patch.update(id=ref, address="0x" + ref[-1] * 40)
            self.orders.create(ref, "PD-001", "1.25")
            self.orders.check(ref)
            self.orders.claim(ref)
        self.orders.confirm("order-1", "PD-001", "fulfillment-001")
        with self.assertRaises(ValueError):
            self.orders.confirm("order-2", "PD-001", "fulfillment-001")
        self.assertEqual(self.orders.check("order-2"), "claimed")

    def test_legacy_claim_has_no_invented_timestamp(self):
        self.orders.create(*self.args)
        self.orders.check("order-1")
        with self.db:
            self.db.execute("UPDATE orders SET state='claimed'")
            self.db.execute("DROP TABLE deliveries")
        upgraded = Orders(self.db, "bsc", self.treasury, self.provider)
        self.assertIsNone(upgraded.unconfirmed()[0]["claimed_at"])
        self.assertIsNone(upgraded.claim("order-1"))
        record = upgraded.confirm("order-1", "PD-001", "fulfillment-001")
        self.assertIsNone(record["claimed_at"])
        self.assertEqual(record["state"], "delivered")

    def test_delivery_cli_reopens_same_private_ledger(self):
        with TemporaryDirectory() as directory:
            path = str(Path(directory) / "orders.sqlite")
            self.orders.create(*self.args)
            self.orders.check("order-1")
            self.orders.claim("order-1")
            db = sqlite3.connect(path)
            try:
                self.db.backup(db)
            finally:
                db.close()
            env = dict(os.environ, COLLECT_DB=path, COLLECT_NETWORK="bsc",
                       COLLECT_TREASURY=self.treasury)

            def run(*args):
                script = Path(__file__).with_name("invoices.py")
                return json.loads(subprocess.check_output([sys.executable, script, *args], env=env))

            self.assertEqual(run("unconfirmed")[0]["order"], "order-1")
            record = run("confirm", "order-1", "--sku", "PD-001", "--receipt", "shipment-001")
            self.assertEqual(record["state"], "delivered")
            self.assertEqual(run("delivery", "order-1"), record)
            self.assertEqual(run("unconfirmed"), [])
            self.assertIsNone(run("claim", "order-1"))

    def test_rollback_preserves_claim_when_confirmation_fails(self):
        self.db.isolation_level = None
        self.orders.create(*self.args)
        self.orders.check("order-1")
        self.db.execute("""CREATE TRIGGER abort_claim BEFORE INSERT ON deliveries
            BEGIN SELECT RAISE(ABORT, 'failed'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.orders.claim("order-1")
        self.assertEqual(self.orders.check("order-1"), "ready")
        self.db.execute("DROP TRIGGER abort_claim")
        self.orders.claim("order-1")
        self.db.execute("""CREATE TRIGGER abort_confirmation BEFORE UPDATE ON orders
            BEGIN SELECT RAISE(ABORT, 'failed'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.orders.confirm("order-1", "PD-001", "fulfillment-001")
        record = self.orders.delivery("order-1")
        self.assertEqual(record["state"], "claimed")
        self.assertIsNone(record["receipt_digest"])
        self.assertIsNone(record["delivered_at"])

    def test_retry_preserves_channel(self):
        self.provider.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            self.orders.create(*self.args)
        self.provider.side_effect = self.respond
        self.result = self.empty
        first = self.orders.create(*self.args)
        self.assertEqual(self.orders.create(*self.args), first)
        self.assertEqual(self.provider.call_count, 4)
        self.assertEqual(*self.provider.call_args_list[:2])
        with self.assertRaises(ValueError):
            self.orders.create("order-1", "PD-001", "1.26")

    def test_bad_invoice(self):
        for field, value in [("chainId", 1), ("token", self.treasury), ("baseline", "-1"),
                             ("channel", "other"), ("due", "1"), ("treasury", "wrong")]:
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.patch = {field: value}
                self.orders.create(*self.args)

    def test_reused_invoice(self):
        self.orders.create(*self.args)
        with self.assertRaises(sqlite3.IntegrityError):
            self.orders.create("order-2", "PD-002", "1.25")

    def test_hold(self):
        for patch in [{"status": "expired"}, {"paid": False}, {"status": "review"},
                      {"status": "pending"}, {"received": "1"}, {"received": str(10**21)}]:
            with self.subTest(patch=patch):
                self.db.execute("DELETE FROM orders")
                self.orders.create(*self.args)
                self.result = dict(status="paid", paid=True, received=str(7 + units("1.25")))
                self.result.update(patch)
                self.assertNotEqual(self.orders.check("order-1"), "ready")
                self.assertIsNone(self.orders.claim("order-1"))
                with self.assertRaises(ValueError):
                    self.orders.create(*self.args)

    def test_partial_reopen_and_zero_after_restart_do_not_offer_full_payment(self):
        self.orders.create(*self.args)
        paid = self.result
        self.result = dict(self.empty, received="8")
        with self.assertRaises(ValueError):
            self.orders.create(*self.args)
        restarted = Orders(self.db, "bsc", self.treasury, self.provider)
        self.result = self.empty
        self.assertEqual(restarted.check("order-1"), "confirming")
        with self.assertRaises(ValueError):
            restarted.create(*self.args)
        self.assertIsNone(restarted.claim("order-1"))
        self.result = paid
        self.assertEqual(restarted.check("order-1"), "ready")
        self.assertIsNotNone(restarted.claim("order-1"))
        self.assertIsNone(restarted.claim("order-1"))

    def test_one_source_then_expiry_requires_review(self):
        self.orders.create(*self.args)
        self.result = dict(self.empty, paymentObserved=True)
        self.assertEqual(self.orders.check("order-1"), "confirming")
        self.result = dict(self.empty, status="expired")
        self.assertEqual(self.orders.check("order-1"), "review")
        self.assertIsNone(self.orders.claim("order-1"))

    def test_stale_pending_cannot_release_concurrent_hold(self):
        self.orders.create(*self.args)

        def stale(*args):
            self.result = dict(self.empty, paymentObserved=True)
            self.assertEqual(self.orders.check("order-1"), "confirming")
            return self.empty

        second = Orders(self.db, "bsc", self.treasury, stale)
        with self.assertRaises(ValueError):
            second.create(*self.args)
        self.assertEqual(second.load("order-1")["state"], "confirming")

    def test_actual_sdk_host_receipt_survives_rpc_failure(self):
        self.patch = dict(hub="0xC8E7104416d30Bd58782D373EC59B4D4066fc8f1")
        orders = Orders(self.db, "sp-testnet", self.treasury, self.provider)
        orders.create(*self.args)
        orders.provider = sdk
        mock = """globalThis.fetch = async url => {
          if (!url.includes('api.stapleport.com')) throw new Error('RPC down')
          return Response.json({success:true,order:{live_received:'8'}})
        }"""
        with patch.dict(os.environ, NODE_OPTIONS="--import=data:text/javascript," + quote(mock)):
            self.assertEqual(orders.check("order-1"), "confirming")
        with self.assertRaises(ValueError):
            orders.create(*self.args)
        self.assertIsNone(orders.claim("order-1"))

    def test_failed_recheck_never_returns_payment_instructions(self):
        self.orders.create(*self.args)
        self.provider.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            self.orders.create(*self.args)
        self.assertIsNone(self.orders.claim("order-1"))

    def test_expired_local_invoice_cannot_be_paid(self):
        self.orders.create(*self.args)
        with patch("invoices.time.time", return_value=4102444800):
            self.assertEqual(self.orders.check("order-1"), "review")
        self.assertIsNone(self.orders.claim("order-1"))

    def test_prices(self):
        self.assertEqual(units("0.000000000000000001"), 1)
        for price in ["0", "-1", "1e2", "1.1234567890123456789"]:
            with self.assertRaises(ValueError):
                self.orders.create("order-1", "PD-001", price)
        self.provider.assert_not_called()

    def test_actual_sdk_rejects_invalid_channel_offline(self):
        with self.assertRaises(subprocess.CalledProcessError) as failure:
            sdk("createOrder", "sp-testnet", self.treasury, dict(channel="!", amount="1"))
        self.assertIn("Invalid channel", failure.exception.stderr)

    def test_concurrent_claims(self):
        barrier = Barrier(2)
        with TemporaryDirectory() as directory:
            filename = directory + "/store.sqlite"
            db = sqlite3.connect(filename)
            orders = Orders(db, "bsc", self.treasury, self.provider)
            orders.create(*self.args)
            orders.check("order-1")
            db.close()

            def claim(_):
                connection = sqlite3.connect(filename)
                try:
                    worker = Orders(connection, "bsc", self.treasury, self.provider)
                    barrier.wait(timeout=5)
                    return worker.claim("order-1")
                finally:
                    connection.close()

            with ThreadPoolExecutor(2) as workers:
                self.assertEqual(sum(bool(item) for item in workers.map(claim, range(2))), 1)

            def confirm(index):
                connection = sqlite3.connect(filename)
                try:
                    worker = Orders(connection, "bsc", self.treasury, self.provider)
                    barrier.wait(timeout=5)
                    return worker.confirm("order-1", "PD-001", f"fulfillment-{index}")
                except ValueError as error:
                    self.assertIn("Already confirmed", str(error))
                    return None
                finally:
                    connection.close()

            with ThreadPoolExecutor(2) as workers:
                self.assertEqual(sum(bool(item) for item in workers.map(confirm, range(2))), 1)
