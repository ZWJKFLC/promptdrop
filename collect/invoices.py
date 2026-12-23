import argparse
import hashlib
import json
import os
import re
import secrets
import sqlite3
import subprocess
import time
from pathlib import Path


HERE = Path(__file__).resolve().parent
MARKETS = {
    "sp-testnet": (78756, "USDSP", "0x" + "0" * 40),
    "bsc": (56, "USDT", "0x55d398326f99059ff775485246999027b3197955"),
}


def sdk(operation, network, treasury, request):
    data = dict(operation=operation, network=network, treasury=treasury, request=request)
    result = subprocess.run(
        ["node", str(HERE / "provider.mjs")], input=json.dumps(data),
        text=True, capture_output=True, timeout=60, check=True,
    )
    return json.loads(result.stdout)


def units(amount):
    if not re.fullmatch(r"(0|[1-9][0-9]{0,39})(\.[0-9]{1,18})?", amount):
        raise ValueError("Invalid decimal quote")
    whole, _, fraction = amount.partition(".")
    value = int(whole + fraction.ljust(18, "0"))
    if value <= 0:
        raise ValueError("Expected a positive quote")
    return value


class Orders:
    def __init__(self, db, network, treasury, provider=sdk):
        self.db = db
        self.network = network
        self.market = MARKETS[network]
        self.treasury = treasury
        self.provider = provider
        db.row_factory = sqlite3.Row
        db.execute("""CREATE TABLE IF NOT EXISTS orders (
            ref TEXT PRIMARY KEY, sku TEXT NOT NULL, amount TEXT NOT NULL,
            network TEXT NOT NULL, treasury TEXT NOT NULL, channel TEXT UNIQUE NOT NULL,
            invoice TEXT, provider_id TEXT UNIQUE, address TEXT UNIQUE,
            state TEXT NOT NULL DEFAULT 'pending')""")
        db.execute("""CREATE TABLE IF NOT EXISTS deliveries (
            ref TEXT PRIMARY KEY REFERENCES orders(ref), claimed_at INTEGER,
            receipt_digest TEXT UNIQUE, delivered_at INTEGER)""")

    def load(self, ref):
        row = self.db.execute("SELECT * FROM orders WHERE ref=?", (ref,)).fetchone()
        if not row or (row["network"], row["treasury"]) != (self.network, self.treasury):
            raise ValueError("Unknown order or changed merchant configuration")
        return row

    def create(self, ref, sku, amount):
        if not re.fullmatch(r"[A-Za-z0-9_-]{4,64}", ref):
            raise ValueError("Invalid merchant order ID")
        if not re.fullmatch(r"PD-[0-9]{3}", sku) or not any(
            (HERE.parent / "prompts").glob(sku.lower() + "-*.md")
        ):
            raise ValueError("Unknown SKU")
        units(amount)
        with self.db:
            inserted = self.db.execute("""INSERT INTO orders(ref,sku,amount,network,treasury,channel)
                VALUES(?,?,?,?,?,?) ON CONFLICT(ref) DO NOTHING""",
                (ref, sku, amount, self.network, self.treasury, secrets.token_hex(16)))
        row = self.load(ref)
        if (row["sku"], row["amount"]) != (sku, amount) or row["state"] != "pending":
            raise ValueError("Conflicting or completed order")
        recheck = True
        if not row["invoice"]:
            request = dict(channel=row["channel"], amount=amount)
            invoice = self.provider("createOrder", self.network, self.treasury, request)
            self.validate(row, invoice)
            with self.db:
                saved = self.db.execute("""UPDATE orders SET invoice=?, provider_id=?, address=?
                    WHERE ref=? AND invoice IS NULL""",
                    (json.dumps(invoice), invoice["id"], invoice["address"].lower(), ref))
                recheck = inserted.rowcount != 1 or saved.rowcount != 1
        if recheck:
            self.check(ref)
        row = self.load(ref)
        if row["state"] != "pending":
            raise ValueError("Payment on hold or completed. Do not send again")
        invoice = json.loads(row["invoice"])
        self.validate(row, invoice)
        if invoice["expiresAt"] <= time.time() * 1000:
            raise ValueError("Expired invoice")
        return {k: invoice[k] for k in ("chainId", "symbol", "amount", "address", "expiresAt")}

    def validate(self, row, invoice):
        market = invoice["chainId"], invoice["symbol"], invoice["token"].lower()
        if not (
            market == self.market and invoice["network"] == self.network
            and invoice["treasury"].lower() == self.treasury.lower()
            and invoice["channel"] == row["channel"] and invoice["id"]
            and invoice["amount"] == row["amount"] and invoice["decimals"] == 18
            and invoice["due"] == str(units(row["amount"]))
            and re.fullmatch(r"0|[1-9][0-9]{0,77}", invoice["baseline"])
        ):
            raise ValueError("Invoice mismatch")

    def check(self, ref):
        row = self.load(ref)
        if row["state"] not in ("pending", "confirming"):
            return row["state"]
        if not row["invoice"]:
            raise ValueError("Retry invoice creation with the original quote")
        invoice = json.loads(row["invoice"])
        self.validate(row, invoice)
        result = self.provider("checkOrder", self.network, self.treasury, invoice)
        expired = invoice["expiresAt"] <= time.time() * 1000
        status = result["status"]
        empty = (result.get("paymentObserved") is False
                 and result.get("received") == invoice["baseline"]
                 and result["paid"] is False)
        if (not expired and status == "paid" and result["paid"] is True
                and result.get("received") == str(int(invoice["baseline"]) + int(invoice["due"]))):
            state = "ready" if self.network == "bsc" else "test_paid"
        elif status == "expired" or expired:
            state = "expired" if empty else "review"
        elif status in ("pending", "confirming") and result["paid"] is False:
            if empty and status == "pending":
                return self.load(ref)["state"]
            state = "confirming"
        else:
            state = "review"
        with self.db:
            self.db.execute("""UPDATE orders SET state=CASE
                    WHEN state='confirming' AND ?='expired' THEN 'review' ELSE ? END
                WHERE ref=? AND state IN ('pending','confirming')""", (state, state, ref))
        return self.load(ref)["state"]

    def claim(self, ref):
        if self.network != "bsc":
            self.load(ref)
            return None
        with self.db:
            if not self.db.in_transaction:
                self.db.execute("BEGIN IMMEDIATE")
            row = self.load(ref)
            changed = self.db.execute("""UPDATE orders SET state='claimed'
                WHERE ref=? AND network='bsc' AND state='ready'""", (ref,))
            if changed.rowcount == 1:
                self.db.execute("INSERT INTO deliveries(ref, claimed_at) VALUES(?,?)",
                                (ref, int(time.time())))
                return {"order": ref, "sku": row["sku"]}
        return None

    def unconfirmed(self):
        return [dict(row) for row in self.db.execute("""
            SELECT o.ref AS "order", o.sku, d.claimed_at FROM orders o
            LEFT JOIN deliveries d ON o.ref=d.ref
            WHERE o.network='bsc' AND o.network=? AND o.treasury=? AND o.state='claimed'
            ORDER BY d.claimed_at, o.ref""", (self.network, self.treasury))]

    def delivery(self, ref):
        self.load(ref)
        return dict(self.db.execute("""
            SELECT o.ref AS "order", o.sku, o.state, d.claimed_at,
                   d.delivered_at, d.receipt_digest
            FROM orders o LEFT JOIN deliveries d ON o.ref=d.ref
            WHERE o.ref=? AND o.network=? AND o.treasury=?""",
            (ref, self.network, self.treasury)).fetchone())

    def confirm(self, ref, sku, receipt):
        if not re.fullmatch(r"[A-Za-z0-9_-]{4,128}", receipt):
            raise ValueError("Use a unique merchant delivery reference")
        digest = hashlib.sha256(receipt.encode("ascii")).hexdigest()
        with self.db:
            if not self.db.in_transaction:
                self.db.execute("BEGIN IMMEDIATE")
            row = self.load(ref)
            if self.network != "bsc" or row["sku"] != sku:
                raise ValueError("Delivery mismatch")
            if row["state"] == "delivered":
                prior = self.delivery(ref)
                if prior["receipt_digest"] != digest:
                    raise ValueError("Already confirmed with another reference")
                return prior
            if row["state"] != "claimed":
                raise ValueError("Order has not been claimed")
            if self.db.execute("SELECT 1 FROM deliveries WHERE receipt_digest=?",
                               (digest,)).fetchone():
                raise ValueError("Delivery reference already used")
            self.db.execute("INSERT INTO deliveries(ref) VALUES(?) ON CONFLICT(ref) DO NOTHING",
                            (ref,))
            changed = self.db.execute("""UPDATE deliveries SET delivered_at=?, receipt_digest=?
                WHERE ref=? AND delivered_at IS NULL AND receipt_digest IS NULL""",
                (int(time.time()), digest, ref))
            if changed.rowcount != 1:
                raise ValueError("Conflicting delivery record")
            self.db.execute("UPDATE orders SET state='delivered' WHERE ref=?", (ref,))
            return self.delivery(ref)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("create", "check", "claim", "confirm",
                                          "delivery", "unconfirmed"))
    parser.add_argument("ref", nargs="?")
    parser.add_argument("--sku")
    parser.add_argument("--amount")
    parser.add_argument("--receipt")
    args = parser.parse_args()
    if args.action == "unconfirmed":
        if args.ref:
            parser.error("unconfirmed lists all outstanding deliveries")
    elif not args.ref:
        parser.error("order reference is required")
    os.umask(0o077)
    db_path = Path(os.environ["COLLECT_DB"]).resolve()
    if HERE.parent in db_path.parents:
        parser.error("Store the database outside the checkout")
    orders = Orders(sqlite3.connect(db_path), os.getenv("COLLECT_NETWORK", "sp-testnet"),
                    os.environ["COLLECT_TREASURY"])
    if args.action == "create":
        if not args.sku or not args.amount:
            parser.error("create requires --sku and --amount")
        output = orders.create(args.ref, args.sku, args.amount)
    elif args.action == "confirm":
        if not args.sku or not args.receipt:
            parser.error("confirm requires --sku and --receipt")
        output = orders.confirm(args.ref, args.sku, args.receipt)
    elif args.action == "unconfirmed":
        output = orders.unconfirmed()
    else:
        output = getattr(orders, args.action)(args.ref)
    print(json.dumps(output))
