"""Regression checks for shared verification and bounded JSON inserts."""
from contextlib import closing
import sqlite3
from unittest.mock import patch

from test_pending_regressions import _Base
from src.models.connection import connect, transaction, DatabaseRestoreError
from src.models.queries import export_backup_data
from src.models.repositories import import_group
from src.services import database_service as ds
from src.services.reconciliation_service import ReconciliationService
from src.utils.json_export import export_all_to_json


class SnapshotPerformance(_Base):
    def test_strict_snapshot_single_scan_per_transaction_and_no_stale_result(self):
        calls = []
        original = ds.connect

        def traced(*args, **kwargs):
            c = original(*args, **kwargs)
            c.set_trace_callback(lambda sql: calls.append(sql.strip().upper()))
            return c

        with patch.object(ds, "connect", traced):
            self.assertEqual(ds.inspect_database_startup(self.db).mode, ds.StartupMode.NORMAL)
            self.assertEqual(calls.count("PRAGMA INTEGRITY_CHECK"), 1)
            self.assertEqual(calls.count("PRAGMA FOREIGN_KEY_CHECK"), 1)
            ds._require_clean_database(self.db)
            self.assertEqual(calls.count("PRAGMA INTEGRITY_CHECK"), 2)
            self.assertEqual(calls.count("PRAGMA FOREIGN_KEY_CHECK"), 2)
        with transaction(self.db) as c:
            c.execute("DROP TRIGGER stockmate_v10_products_insert")
        self.assertEqual(ds.inspect_database_startup(self.db).mode, ds.StartupMode.RECOVERY)

    def test_foreign_key_defect_still_blocks_startup_and_restore(self):
        with closing(connect(self.db)) as c, c:
            # Damage a synthetic fixture outside the normal business path.
            c.execute("PRAGMA foreign_keys=OFF")
            c.execute("UPDATE ledger_lines SET entry_id=987654321")
        report = ds.inspect_database_startup(self.db)
        self.assertEqual(report.mode, ds.StartupMode.RECOVERY)
        self.assertIn("外键", str(report.error))
        with self.assertRaisesRegex(DatabaseRestoreError, "外键"):
            ds.restore_database(self.db, self.root / "reject.db")
        self.assertFalse((self.root / "reject.db").exists())

    def test_reconciliation_requires_current_in_transaction(self):
        with closing(connect(self.db, read_only=True)) as conn:
            with self.assertRaisesRegex(RuntimeError, "同一事务"):
                ReconciliationService().run(conn=conn, require_current=True)
            conn.execute("BEGIN")
            self.assertTrue(ReconciliationService().run(conn=conn, require_current=True).is_clean)

    @staticmethod
    def log(i):
        return dict(id=i, operation="write", table_name="products", record_id=1,
                    description=f"合成记录 {i}", created_at="2026-12-06 10:23:00")

    def test_final_partial_batch_and_id_collision_rollback(self):
        before = export_backup_data(self.db)
        with self.assertRaises(sqlite3.IntegrityError):
            with transaction(self.db) as conn:
                with import_group(conn, "operation_logs", full=True) as append:
                    for i in range(1000, 1301):
                        append(self.log(i))
                    append(self.log(1000))
        self.assertEqual(before, export_backup_data(self.db))

    def test_full_json_multiple_batches_and_truncated_last_row(self):
        with transaction(self.db) as conn:
            with import_group(conn, "operation_logs", full=True) as append:
                for i in range(1000, 1301):
                    append(self.log(i))
        expected = export_backup_data(self.db)
        self.assertEqual(sum(x["id"] >= 1000 for x in expected["operation_logs"]), 301)
        source = export_all_to_json(self.root / "copy.json", self.db)
        target = self.root / "restored.db"
        ds.restore_database(source, target, backup_format="json")
        self.assertEqual(expected, export_backup_data(target))

        from src.models import backup_contract
        verify = backup_contract.verify_import

        def corrupt(conn, payload):
            conn.execute("UPDATE operation_logs SET description='' WHERE id=1300")
            verify(conn, payload)

        with patch("src.utils.json_export.verify_import", corrupt):
            with self.assertRaisesRegex(DatabaseRestoreError, "description"):
                ds.restore_database(source, target, backup_format="json")
        self.assertEqual(expected, export_backup_data(target))

    def test_modal_wait_keeps_ui_responsive_and_returns_the_worker_error(self):
        from threading import Event, get_ident
        from PyQt6.QtCore import QTimer
        from PyQt6.QtWidgets import QApplication, QDialog
        from src.ui.background_tasks import has_background_tasks, wait_for_database
        app = QApplication.instance() or QApplication([])
        parent = QDialog()
        release = Event()
        observed = []

        def tick():
            modal = app.activeModalWidget()
            observed.append((has_background_tasks(parent), bool(modal), get_ident()))
            if modal:
                modal.reject()
                observed.append(modal.isVisible())
            release.set()

        def work():
            if not release.wait(5):
                raise TimeoutError("Qt event loop did not run")
            return get_ident()

        QTimer.singleShot(20, tick)
        worker = wait_for_database(parent, "模拟核对", work, delay=0)
        self.assertNotEqual(worker, get_ident())
        self.assertEqual(observed, [(True, True, get_ident()), True])
        self.assertFalse(has_background_tasks(parent))

        def fail():
            raise DatabaseRestoreError("模拟复核失败")

        with self.assertRaisesRegex(DatabaseRestoreError, "模拟复核失败"):
            wait_for_database(parent, "模拟复核", fail)
        self.assertFalse(has_background_tasks(parent))

    def test_progress_failure_cannot_hide_committed_result(self):
        from threading import Event
        from PyQt6.QtWidgets import QApplication, QDialog
        from src.ui import background_tasks as tasks
        app = QApplication.instance() or QApplication([])
        ready = Event()

        def unavailable():
            ready.set()
            raise RuntimeError("模拟进度窗口异常")

        with patch.object(tasks._DatabaseProgress, "exec", side_effect=unavailable):
            self.assertTrue(tasks.wait_for_database(QDialog(), "验证", lambda: ready.wait(5), delay=0))
        app.processEvents()

    def test_json_records_round_trip_escaped_text_and_atomic_mid_stream_failure(self):
        from src.utils import json_export
        self.parties.create(name='上游 "张三"\\B\n😀')
        self.parties.create(name="第二位上游")
        path = self.root / "export.json"
        export_all_to_json(path, self.db)
        old = path.read_bytes()
        snapshot = export_backup_data(self.db)
        document = json_export.read_json_backup(path)
        self.assertEqual(snapshot["suppliers"], document["data"]["suppliers"])
        restored = self.root / "restored.db"
        ds.restore_database(path, restored, backup_format="json")
        self.assertEqual(export_backup_data(restored), snapshot)

        encode = json_export.json.JSONEncoder.encode

        def fail(encoder, record):
            if isinstance(record, dict) and record.get("name") == "第二位上游":
                raise OSError("模拟记录写入失败")
            return encode(encoder, record)

        with patch.object(json_export.json.JSONEncoder, "encode", fail), self.assertRaises(OSError):
            export_all_to_json(path, self.db)
        self.assertEqual(path.read_bytes(), old)
        self.assertFalse(list(self.root.glob("*.tmp")))

    def test_party_preview_matches_full_ledger_after_reversal_and_refunds(self):
        from src.models.finance_queries import counterparty_rows
        from src.services.party_service import CustomerService

        supplier = self.parties.create(name="甲")
        other = CustomerService(self.db).create(name="乙")
        batch = self.stock.receive_batch(product_id=self.product, supplier_id=supplier,
                                         purchase_price_cents=1001, quantity=3, date=self.day)
        order = self.order.create_quote(batch_id=batch, customer_id=self.customer,
                                        quote_price_cents=2001, quote_quantity=1, quote_date=self.day)
        self.stock.ship_quote(order, shipped_date=self.day)
        self.payments.receive_customer_payment(other, 901, self.day, account_id=self.account)
        payment = self.payments.receive_customer_payment(self.customer, 501, self.day,
                                                        account_id=self.account)
        self.payments.void_payment(payment.payment_id, "测试冲销", reversal_date=self.day)
        self.payments.receive_customer_payment(self.customer, 2301, self.day, account_id=self.account)
        self.payments.record_supplier_payment(supplier, 3203, self.day, account_id=self.account)
        self.returns.return_sale(order, quantity=1, return_date=self.day, reason="部分退现金",
                                 restock=True, refund_account_id=self.account, cash_refund_cents=1101)
        self.returns.return_purchase(batch, quantity=1, return_date=self.day, reason="采购退货",
                                     refund_account_id=self.account, cash_refund_cents=501)
        with closing(connect(self.db, read_only=True)) as c:
            c.execute("BEGIN")
            for kind in ("customer", "supplier"):
                all_rows = counterparty_rows(c, kind, include_settled=True)
                for expected in all_rows:
                    selected = counterparty_rows(c, kind, include_settled=True, party_id=expected["id"])
                    self.assertEqual(selected, [expected])
                self.assertEqual(counterparty_rows(c, kind, party_id=9999), [])
            customer, = counterparty_rows(c, "customer", party_id=self.customer)
            upstream, = counterparty_rows(c, "supplier", party_id=supplier)
            self.assertEqual(customer["advance_cents"], 1200)
            self.assertEqual(upstream["advance_cents"], 700)
        self.assertTrue(ds.reconcile_database(self.db).is_clean)
