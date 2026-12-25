"""Run explicitly with unittest discover -s tests -p probe_stability_191.py -v.

These safety checks fail on 831dace. Promote them to the default suite as fixed.
All databases, including restore targets, belong to temporary test fixtures.
"""
from contextlib import closing
import json
import sqlite3
from unittest import TestCase

import test_backup_quote_profit
import test_legacy_money
import test_quote_tax
from PyQt6.QtCore import Qt
from PyQt6.QtTest import QTest

from src.models.connection import DatabaseRestoreError
from src.models.queries import export_backup_data
from src.services.database_service import prepare_database_restore, inspect_database_startup
from src.services.order_service import OrderService
from src.services.party_service import CustomerService
from src.ui.inputs import selected_customer
from src.utils.json_export import export_all_to_json


def allocations(db):
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        return conn.execute("SELECT id,payment_id,quote_id,amount_cents,created_at "
                            "FROM payment_allocations ORDER BY id").fetchall()


class StabilityProbes(TestCase):
    def test_schema2_repair_preserves_existing_allocations_or_refuses(self):
        fixture = test_legacy_money.LegacyMoneyTests
        fixture.setUpClass()
        sample = fixture()
        self.addCleanup(sample.doCleanups)
        db = sample.seed([(0, 0)])
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("ALTER TABLE customers DROP COLUMN default_tax_rate")
            conn.execute("INSERT INTO products(series) VALUES ('测试')")
            conn.execute("INSERT INTO batches(product_id,purchase_price,purchase_price_cents,"
                         "quantity,remaining,date) VALUES (1,1.25,125,2,2,'2026-01-01')")
            for day in (1, 2):
                conn.execute("INSERT INTO quotes(batch_id,customer_id,quote_price,quote_price_cents,"
                             "received_amount,received_amount_cents,quote_date) "
                             "VALUES (1,1,20,2000,10,1000,?)", (f"2026-01-0{day}",))
                conn.execute("INSERT INTO payments(customer_id,type,amount,amount_cents,pay_date) "
                             "VALUES (1,'receivable',10,1000,?)", (f"2026-01-0{day+2}",))
            conn.executemany("INSERT INTO payment_allocations(payment_id,quote_id,amount_cents,created_at) "
                             "VALUES (?,?,1000,?)", [(1, 2, "2026-01-03 13:01:00"),
                                                     (2, 1, "2026-01-04 14:12:00")])
        before = sample.snapshot(db)
        links = allocations(db)
        with self.subTest(route="sqlite restore"):
            try:
                with prepare_database_restore(db, db.with_name("target.db")) as ready:
                    self.assertEqual(allocations(ready.staged), links)
            except DatabaseRestoreError:
                pass  # Refusal is safe if the source stays intact.
        self.assertEqual(sample.snapshot(db), before)
        with self.subTest(route="startup"):
            result = inspect_database_startup(db)
            if result.error:
                self.assertEqual(sample.snapshot(db), before)
            else:
                self.assertEqual(allocations(db), links)

    def test_schema9_preflight_rejects_damaged_pending_quote(self):
        sample = test_backup_quote_profit.QuoteAndBackupTests()
        self.addCleanup(sample.doCleanups)
        sample.setUp()
        OrderService(sample.db).create_quote(
            customer_id=sample.customer, batch_id=sample.batch(10000), quote_price_cents=30001,
            quote_quantity=1, quote_date=sample.day, tax_rate=.065, quote_tax_inclusive=True)
        source = sample.root / "quote.json"
        export_all_to_json(source, sample.db)
        original = export_backup_data(sample.db)
        with prepare_database_restore(source, sample.db, backup_format="json") as ready:
            self.assertEqual(export_backup_data(ready.staged), original)
        candidate = sample.root / "damaged.json"
        for change in (None, {"quote_price_cents": None}, {"tax_rate": -1}, {"quote_quantity": 0}):
            document = json.loads(source.read_text(encoding="utf-8"))
            quote = document["data"]["quotes"][0]
            if change is None:
                del quote["quote_price_cents"]
            else:
                quote.update(change)
            candidate.write_text(json.dumps(document), encoding="utf-8")
            with self.subTest(change=change or "missing quote_price_cents"):
                with self.assertRaises(DatabaseRestoreError):
                    with prepare_database_restore(candidate, sample.db, backup_format="json"):
                        pass
            self.assertEqual(export_backup_data(sample.db), original)

    def test_typed_new_customer_does_not_inherit_previous_default(self):
        fixture = test_quote_tax.QuoteTaxTests
        fixture.setUpClass()
        sample = fixture()
        self.addCleanup(sample.doCleanups)
        sample.setUp()
        alice = CustomerService(sample.db).create(name="Alice", default_tax_rate=.13)
        panel = sample.panel()
        combo = panel.customer_combo
        combo.setCurrentIndex(combo.findData(alice))
        self.assertEqual(panel.tax_combo.currentText(), "13%")
        edit = combo.lineEdit()
        edit.setFocus()
        edit.selectAll()
        QTest.keyClicks(edit, "FreshName")
        panel.quote_price_spin.setFocus()
        sample.app.processEvents()
        self.assertEqual(selected_customer(combo), (None, "FreshName"))
        QTest.mouseClick(panel.save_btn, Qt.MouseButton.LeftButton)
        sample.app.processEvents()
        saved = sample.state()
        quote, = saved["quotes"]
        customer, = [row for row in saved["customers"] if row["name"] == "FreshName"]
        self.assertEqual(quote["customer_id"], customer["id"])
        self.assertIsNone(customer["default_tax_rate"])
        self.assertIsNone(quote["tax_rate"])
