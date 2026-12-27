"""Regression cases for the three 1.19.1 stability probes.
All databases, including restore targets, belong to temporary test fixtures.
"""
from contextlib import closing
import json
import sqlite3
from unittest import TestCase
from unittest.mock import patch

import test_backup_quote_profit
import test_legacy_money
import test_quote_tax
from PyQt6.QtCore import Qt
from PyQt6.QtTest import QTest

from src.models.connection import connect, DatabaseRestoreError, copy_database, create_backup
from src.models import repositories
from src.models.queries import export_backup_data
from src.services.database_service import (
    prepare_database_restore, inspect_database_startup, restore_database, StartupMode, reconcile_database,
)
from src.services.exceptions import ValidationError
from src.services.order_service import OrderService
from src.services.party_service import CustomerService
from src.ui.inputs import selected_customer
from src.utils.json_export import export_all_to_json, read_json_backup


def allocations(db):
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        return conn.execute("SELECT id,payment_id,quote_id,amount_cents,created_at "
                            "FROM payment_allocations ORDER BY id").fetchall()


class StabilityTests(TestCase):
    def test_schema2_repair_preserves_existing_allocations(self):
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
        target = db.with_name("target.db")
        restore_database(db, target)
        self.assertEqual(allocations(target), links)
        self.assertEqual(sample.snapshot(db), before)
        result = inspect_database_startup(db)
        self.assertEqual(result.mode, StartupMode.NORMAL, result.error)
        self.assertEqual(allocations(db), links)
        sample.check_backup(result.migration_backup, before)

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
        for change in (None, {"quote_price_cents": None}, {"tax_rate": -1}, {"quote_quantity": 0},
                       {"quote_price_cents": False}, {"quote_price_cents": "30001"},
                       {"quote_price_cents": 30001.0}, {"quote_price_cents": -1},
                       {"quote_price_cents": 2**62, "quote_quantity": 2},
                       {"quote_price_cents": None, "quote_price": 300.01},
                       {"received_amount_cents": None}, {"quote_quantity": True},
                       {"quote_quantity": 1.5}, {"tax_rate": True}, {"tax_rate": 1.01}):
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

    def test_typed_new_customer_preserves_explicit_tax(self):
        fixture = test_quote_tax.QuoteTaxTests
        fixture.setUpClass()
        sample = fixture()
        self.addCleanup(sample.doCleanups)
        sample.setUp()
        alice = CustomerService(sample.db).create(name="Alice", default_tax_rate=.13)
        panel = sample.panel()
        panel.customer_combo.setCurrentIndex(panel.customer_combo.findData(alice))
        panel.tax_combo.setEditText("6.5%")
        edit = panel.customer_combo.lineEdit()
        edit.selectAll()
        QTest.keyClicks(edit, "FreshName")
        panel.save_btn.click()
        self.assertEqual(sample.state()["quotes"][0]["tax_rate"], .065)


class AmountSafetyTests(TestCase):
    def setUp(self):
        self.sample = test_backup_quote_profit.QuoteAndBackupTests()
        self.addCleanup(self.sample.doCleanups)
        self.sample.setUp()
        self.db = self.sample.db
        self.batch = self.sample.batch(10000)
        self.orders = OrderService(self.db)
        self.args = dict(customer_id=self.sample.customer, batch_id=self.batch,
                         quote_date=self.sample.day, quote_quantity=1)
        self.path = self.sample.root / "backup.json"
        self.target = self.sample.root / "target.db"

    def export(self):
        export_all_to_json(self.path, self.db)
        return json.loads(self.path.read_text(encoding="utf-8"))

    def write(self, document):
        self.path.write_text(json.dumps(document), encoding="utf-8")

    def test_header_rejects_legacy_reader_and_accepts_prior_schema9(self):
        self.orders.create_quote(**self.args, quote_price_cents=30001)
        data = self.export()
        self.assertNotIn("version", data)  # 1.10 checks only for version and data.
        self.assertEqual(data["backup_format"], "stockmate-json-2")
        self.assertEqual(data["money_unit"], "cents")
        for key in ("backup_format", "app_version", "schema_version", "money_unit"):
            self.write({k:v for k,v in data.items() if k != key})
            with self.assertRaises(ValueError):
                read_json_backup(self.path)
        del data["backup_format"], data["app_version"]
        data["version"] = "v1.19.1"
        data["schema_version"] = 9  # prior version emitted only schema 9
        self.write(data)
        restore_database(self.path, self.target, backup_format="json")
        self.assertEqual(export_backup_data(self.target), data["data"])
        del data["data"]["operation_logs"]
        self.write(data)
        with self.assertRaisesRegex(ValueError, "operation_logs"):
            read_json_backup(self.path)

    def test_schema2_yuan_exact_conversion_and_conflict(self):
        self.orders.create_quote(**self.args, quote_price_cents=30001)
        tables = self.export()["data"]
        legacy = {k:tables[k] for k in ("products", "batches", "quotes", "customers", "suppliers", "payments")}
        row = legacy["quotes"][0]
        row["quote_price"] = 300.01
        row["quote_price_cents"] = None
        doc = dict(version="v1.14", schema_version=2, data=legacy)
        self.write(doc)
        restore_database(self.path, self.target, backup_format="json")
        self.assertEqual(export_backup_data(self.target)["quotes"][0]["quote_price_cents"], 30001)
        for price in (None, True, "NaN", "", "300.01000000000000000000000000001", 300.011):
            row["quote_price"] = price
            self.write(doc)
            with self.assertRaises(ValueError):
                read_json_backup(self.path)
        row.update(quote_price=300.01, quote_price_cents=0)
        self.write(doc)
        with self.assertRaisesRegex(ValueError, "冲突"):
            read_json_backup(self.path)

    def test_current_amount_fields_cannot_default_to_zero(self):
        self.orders.create_quote(**self.args, quote_price_cents=30001)
        for table, key in (("quotes", "received_amount_cents"), ("quotes", "quote_quantity"),
                           ("batches", "purchase_price_cents"), ("customers", "balance_cents"),
                           ("ledger_lines", "debit_cents"), ("inventory_movements", "total_cost_cents")):
            with self.subTest(table=table, key=key):
                data = self.export()
                del data["data"][table][0][key]
                self.write(data)
                with self.assertRaisesRegex(ValueError, key):
                    read_json_backup(self.path)

    def test_latest_audit_allows_real_zero_but_blocks_altered_prices(self):
        qid = self.orders.create_quote(**self.args, quote_price_cents=30001)
        self.orders.update_quote(qid, **self.args, quote_price_cents=0)
        data = self.export()
        restore_database(self.path, self.target, backup_format="json")
        report = reconcile_database(self.target)
        self.assertTrue(report.is_clean)
        self.assertIn(f"报价#{qid}", report.format_text())
        self.assertEqual(len(report.zero_prices), 1)
        before = export_backup_data(self.target)
        data["data"]["quotes"][0]["quote_price_cents"] = 30001
        self.write(data)
        with self.assertRaisesRegex(DatabaseRestoreError, "PRICE_AUDIT"):
            restore_database(self.path, self.target, backup_format="json")
        self.assertEqual(export_backup_data(self.target), before)

    def test_explicit_zero_conflicts_with_evidence_and_is_never_auto_repaired(self):
        self.orders.create_quote(**self.args, quote_price_cents=30001)
        data = self.export()
        data["data"]["quotes"][0]["quote_price_cents"] = 0
        data["data"]["batches"][0]["purchase_price_cents"] = 0
        self.write(data)
        with self.assertRaisesRegex(DatabaseRestoreError, "PRICE_AUDIT"):
            restore_database(self.path, self.target, backup_format="json")
        self.assertFalse(self.target.exists())
        backup = create_backup(self.db)
        with closing(connect(backup.path)) as conn, conn:
            conn.execute("UPDATE quotes SET quote_price_cents=0")
            conn.execute("UPDATE batches SET purchase_price_cents=0")
        before = export_backup_data(backup.path)
        result = inspect_database_startup(backup.path)
        self.assertEqual(result.mode, StartupMode.READ_ONLY)
        self.assertEqual(len(result.report.zero_prices), 2)
        self.assertEqual(sum(i.code == "PRICE_AUDIT" for i in result.report.issues), 2)
        self.assertEqual(export_backup_data(backup.path), before)

    def test_equal_total_price_swap_during_import_rolls_back(self):
        for price in (30001, 30002):
            self.orders.create_quote(**self.args, quote_price_cents=price)
        self.export()
        original = export_backup_data(self.db)

        def swap(conn, table, row):
            if table == "quotes":
                row = dict(row, quote_price_cents=60003-row["quote_price_cents"])
            return repositories.import_record(conn, table, row)

        with patch("src.utils.json_export.import_record", swap), self.assertRaisesRegex(
                DatabaseRestoreError, "quote_price_cents 恢复前后不一致"):
            restore_database(self.path, self.db, backup_format="json")
        self.assertEqual(export_backup_data(self.db), original)

    def test_bad_rates_block_service_writes(self):
        before = export_backup_data(self.db)
        for rate in (True, -1, 1.01, float("nan"), float("inf"), "13"):
            with self.assertRaises(ValidationError):
                self.orders.create_quote(**self.args, quote_price_cents=100, tax_rate=rate)
            with self.assertRaises(ValidationError):
                CustomerService(self.db).create(name="Invalid", default_tax_rate=rate)
        self.assertEqual(export_backup_data(self.db), before)

    def test_single_and_mixed_cost_snapshots(self):
        quote = self.orders.create_quote(**self.args, quote_price_cents=30001)
        self.sample.stock.ship_quote(quote, shipped_date=self.sample.day)
        self.sample.shipment()
        data = self.export()
        snapshots = data["data"]["shipment_snapshots"]
        self.assertEqual([s["unit_cost_cents"] for s in snapshots], [10000, None])
        restore_database(self.path, self.target, backup_format="json")
        original = export_backup_data(self.target)
        self.assertEqual(original, data["data"])
        snapshots[0]["unit_cost_cents"] = None
        self.write(data)
        with self.assertRaisesRegex(DatabaseRestoreError, "SHIPMENT_PRICE"):
            restore_database(self.path, self.target, backup_format="json")
        self.assertEqual(export_backup_data(self.target), original)

    def test_post_copy_swap_without_price_audit_restores_safety_backup(self):
        # A legacy document has no quotation audit. Swapping prices preserves the total.
        data = self.export()["data"]
        legacy = {k:data[k] for k in ("products", "batches", "customers", "suppliers", "payments")}
        legacy["quotes"] = [dict(id=n, batch_id=self.batch, customer_id=self.sample.customer,
                                 quote_price_cents=30000+n, quote_quantity=1,
                                 received_amount_cents=0, quote_date=self.sample.day) for n in (1, 2)]
        self.write(dict(version="v1.15", schema_version=3, money_unit="cents", data=legacy))
        before = export_backup_data(self.db)
        def inject(source, target):
            copy_database(source, target)
            if source.name == "prepared.db" and target == self.db:
                with closing(connect(target)) as conn, conn:
                    conn.execute("UPDATE quotes SET quote_price_cents=60003-quote_price_cents")

        with patch("src.services.database_service.copy_database", inject), self.assertRaisesRegex(
                DatabaseRestoreError, "quote_price_cents 恢复前后不一致") as failure:
            restore_database(self.path, self.db, backup_format="json")
        self.assertEqual(export_backup_data(self.db), before)
        self.assertEqual(export_backup_data(failure.exception.safety_backup.path), before)

    def test_duplicate_field_is_not_silently_overwritten(self):
        self.orders.create_quote(**self.args, quote_price_cents=30001)
        self.export()
        raw = self.path.read_text(encoding="utf-8")
        self.path.write_text(raw.replace('"quote_price_cents": 30001',
                            '"quote_price_cents": 30001, "quote_price_cents": 0'), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "JSON 字段重复"):
            read_json_backup(self.path)
