import sqlite3
import subprocess
import unittest
from unittest.mock import Mock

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
            self.orders.check("order-1")

    def test_retry_preserves_channel(self):
        self.provider.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            self.orders.create(*self.args)
        self.provider.side_effect = self.respond
        first = self.orders.create(*self.args)
        self.assertEqual(self.orders.create(*self.args), first)
        self.assertEqual(self.provider.call_count, 2)
        self.assertEqual(*self.provider.call_args_list)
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
        self.orders.create(*self.args)
        for patch in [{"status": "expired"}, {"paid": False}, {"status": "review"},
                      {"status": "pending"}, {"received": "1"}, {"received": str(10**21)}]:
            with self.subTest(patch=patch):
                self.result = dict(status="paid", paid=True, received=str(7 + units("1.25")))
                self.result.update(patch)
                self.assertNotEqual(self.orders.check("order-1"), "ready")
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
        from concurrent.futures import ThreadPoolExecutor
        from tempfile import TemporaryDirectory
        from threading import Barrier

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
