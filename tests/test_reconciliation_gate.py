"""Only synthetic business records under the test fixture's temporary directory."""
from contextlib import closing
import os
from unittest.mock import patch

from PyQt6.QtCore import QEvent, QTimer, QSettings
from PyQt6.QtWidgets import QApplication, QFileDialog, QMessageBox

from test_pending_regressions import _Base
from src.models.connection import DatabaseWriteBlocked, connect, copy_database, transaction
from src.models.queries import export_backup_data
from src.services.database_service import StartupMode, inspect_database_startup
from src.services.exceptions import DataConflictError, ValidationError
from src.services.historical_repair_service import HistoricalRepairService
from src.services.party_service import CustomerService
from src.services.reconciliation_service import ReconciliationService


class TradingDay(_Base):
    def setUp(self):
        super().setUp()
        self.other = CustomerService(self.db).create(name="客户乙")
        self.batch = self.stock.receive_batch(product_id=self.product, purchase_price_cents=80000,
            quantity=20, date=self.day, supplier_id=self.parties.create(name="上游"))
        self.quote = self.new_quote(self.customer, 10, 100000)
        self.stock.ship_quote(self.quote, shipped_date=self.day)
        self.pending = self.new_quote(self.other, 1, 500000)
        self.first = self.receive(600000, request_key="first")
        self.repair = HistoricalRepairService(self.db)

    def new_quote(self, customer, quantity, price):
        return self.order.create_quote(batch_id=self.batch, customer_id=customer,
            quote_price_cents=price, quote_quantity=quantity, quote_date=self.day)

    def receive(self, amount, **kwargs):
        return self.payments.receive_customer_payment(self.customer, amount, self.day,
                                                       account_id=self.account, **kwargs)

    def damage(self, sql="UPDATE quotes SET received_amount_cents=601000 WHERE id=1"):
        with transaction(self.db) as conn:
            conn.execute(sql)

    def refund(self, cents):
        return self.returns.return_sale(self.quote, quantity=5, return_date=self.day, restock=True,
            reason="退货", refund_account_id=self.account, cash_refund_cents=cents, operation_id="return")

    def unchanged(self, error, action):
        before = export_backup_data(self.db)
        with self.assertRaises(error):
            action()
        self.assertEqual(export_backup_data(self.db), before)


class SettlementChecks(TradingDay):
    def test_preview_and_commit_refuse_inflated_refund_even_without_manual_check(self):
        self.damage()
        self.unchanged(DataConflictError, lambda: self.returns.preview_sale_return(
            self.quote, quantity=5, restock=True, refund_account_id=self.account,
            cash_refund_cents=101000, restock_allocations=None))
        self.unchanged(DataConflictError, lambda: self.refund(101000))
        self.unchanged(DataConflictError, lambda: self.refund(0))

    def test_healthy_refund_exact_limit_and_retry(self):
        self.unchanged(ValidationError, lambda: self.refund(100001))
        rid = self.refund(100000)
        self.assertEqual(self.refund(100000), rid)
        rows = export_backup_data(self.db)
        self.assertEqual(rows["quotes"][0]["received_amount_cents"], 500000)
        self.assertEqual([r["amount_cents"] for r in rows["payment_refund_allocations"]], [100000])
        self.assertTrue(self.repair.audit().report.is_clean)

    def test_change_between_preview_and_commit_and_request_replay(self):
        preview = self.payments.preview_customer_payment(self.customer, 400000, self.day, account_id=self.account)
        self.damage()
        self.assertEqual(self.receive(600000, request_key="first"), self.first)
        self.unchanged(DataConflictError, lambda: self.receive(400000, expected_preview=preview))
        self.unchanged(DataConflictError, lambda: self.receive(400000))
        self.unchanged(DataConflictError, lambda: self.payments.void_payment(
            self.first.payment_id, "误收", reversal_date=self.day))
        self.unchanged(DataConflictError, lambda: self.payments.correct_payment(
            self.first.payment_id, amount_cents=599000, pay_date=self.day, reason="更正", remark=""))

    def test_fifo_cannot_skip_or_underpay_older_order_even_if_offsets_net_to_zero(self):
        second = self.new_quote(self.customer, 1, 350000)
        self.stock.ship_quote(second, shipped_date=self.day)
        self.damage()
        self.unchanged(DataConflictError, lambda: self.receive(400000))
        self.damage("UPDATE quotes SET status='已收款',paid='是',received_amount_cents=1000000 WHERE id=1")
        self.unchanged(DataConflictError, lambda: self.receive(400000))
        self.damage("UPDATE quotes SET status='已出库',paid='否',received_amount_cents=600000 WHERE id=1")
        self.receive(401000)
        self.damage("UPDATE quotes SET received_amount_cents=received_amount_cents+CASE id "
                    f"WHEN 1 THEN -1000 WHEN {second} THEN 1000 ELSE 0 END")
        self.unchanged(DataConflictError, lambda: self.payments.preview_customer_payment(
            self.customer, 1000, self.day, account_id=self.account, quote_id=second))

    def test_status_drift_and_cross_customer_allocation_are_not_fifo_inputs(self):
        self.damage("UPDATE quotes SET paid='是',status='已收款' WHERE id=1")
        self.unchanged(DataConflictError, lambda: self.receive(100))
        self.damage("UPDATE quotes SET paid='否',status='已出库' WHERE id=1")
        self.damage(f"UPDATE payments SET customer_id={self.other} WHERE id=1")
        self.unchanged(DataConflictError, lambda: self.refund(100000))
        self.assertFalse(self.repair.audit().repairable)

    def test_new_shipment_must_check_older_customer_orders_before_using_advances(self):
        self.receive(410000)
        next_id = self.new_quote(self.customer, 1, 500000)
        self.damage("UPDATE quotes SET received_amount_cents=999000 WHERE id=1")
        self.unchanged(DataConflictError, lambda: self.stock.ship_quote(next_id, shipped_date=self.day))

    def test_failure_to_update_received_cache_rolls_back_entire_payment(self):
        with patch("src.services.payment_service.add_quote_received_amount"):
            self.unchanged(DataConflictError, lambda: self.receive(1000))

    def test_pause_that_ends_while_a_transaction_is_open_still_invalidates_it(self):
        from src.models.connection import restrict_database_writes

        def delayed():
            with transaction(self.db) as conn:
                conn.execute("UPDATE quotes SET remark='未提交' WHERE id=1")
                with restrict_database_writes(self.db):
                    pass

        self.unchanged(DatabaseWriteBlocked, delayed)

    def test_connection_opened_before_restriction_cannot_write_through_it(self):
        import sqlite3
        from src.models.connection import restrict_database_writes
        with closing(connect(self.db)) as conn, restrict_database_writes(self.db):
            with self.assertRaises((DatabaseWriteBlocked, sqlite3.DatabaseError)):
                conn.execute("UPDATE quotes SET remark='迟到的操作' WHERE id=1")


class RepairEvidenceChecks(TradingDay):
    def correct(self, number, amount, day="2027-01-02"):
        return self.payments.correct_payment(number, amount_cents=amount, pay_date=day,
                                             remark="", reason="按原始银行回单更正")

    def verify_repair(self, quote, received):
        original = export_backup_data(self.db)
        self.damage(f"UPDATE quotes SET received_amount_cents=received_amount_cents+1000 WHERE id={quote}")
        plan = self.repair.audit()
        self.assertEqual(len(plan.repairable), 1, plan.format_text())
        self.assertEqual(plan.repairable[0].after["received_amount_cents"], received)
        result = self.repair.apply(plan, reason="已确认原单与更正记录")
        self.assertTrue(result.remaining_report.is_clean)
        after = export_backup_data(self.db)
        for table, rows in original.items():
            if table not in ("audit_events", "operation_logs"):
                self.assertEqual(after[table], rows, table)

    def test_cross_month_corrections_reconcile_without_new_money(self):
        replacement = self.correct(self.first.payment_id, 110000)
        self.correct(replacement, 100000, "2027-02-01")
        self.verify_repair(self.quote, 100000)

    def test_corrected_receipt_advance_release_and_new_shipment(self):
        self.correct(self.first.payment_id, 1100000, self.day)
        self.refund(60000)
        quote = self.new_quote(self.customer, 1, 700000)
        self.stock.ship_quote(quote, shipped_date=self.day)
        self.verify_repair(quote, 540000)
        self.verify_repair(self.quote, 500000)

    def test_missing_or_conflicting_correction_evidence_never_unlocks_repair(self):
        self.correct(self.first.payment_id, 100000)
        self.damage("UPDATE quotes SET received_amount_cents=101000 WHERE id=1")
        self.assertTrue(self.repair.audit().repairable)
        for index, change in enumerate((
            "DELETE FROM audit_events WHERE action='receive' AND entity_type='payments'",
            "DELETE FROM audit_events WHERE action='void'",
            "DELETE FROM audit_events WHERE action='correct'",
            "UPDATE audit_events SET before_json=NULL WHERE action='void'",
            "UPDATE audit_events SET before_json=json_set(before_json,'$.customer_id',2) WHERE action='void'",
            "UPDATE audit_events SET before_json=json_set(before_json,'$.amount_cents',100) WHERE action='void'",
            "UPDATE audit_events SET after_json=json_set(after_json,'$.reversal_id',99) WHERE action='void'",
            "UPDATE audit_events SET after_json=json_set(after_json,'$.allocations',json('[]')) WHERE action='void'",
            "UPDATE audit_events SET after_json=json_set(after_json,'$.supersedes_id',99) WHERE action='correct'",
            "UPDATE audit_events SET after_json=json_set(after_json,'$.allocations[0].amount_cents',1) "
            "WHERE action='correct'",
            "UPDATE payments SET customer_id=2 WHERE supersedes_id IS NOT NULL",
            "UPDATE ledger_entries SET supersedes_id=NULL WHERE status='corrected'",
            "UPDATE ledger_entries SET reversal_of_id=NULL WHERE status='reversal'",
            "DELETE FROM payment_allocations WHERE payment_id=3",
        )):
            with self.subTest(sql=change):
                sample = self.root / f"case{index}.db"
                copy_database(self.db, sample)
                with transaction(sample) as conn:
                    conn.execute(change)
                before = export_backup_data(sample)
                self.assertFalse(HistoricalRepairService(sample).audit().repairable)
                self.assertEqual(before, export_backup_data(sample))

    def test_missing_business_column_blocks_startup_and_replacement(self):
        from src.models.connection import DatabaseRestoreError
        from src.services.database_service import restore_database
        source = self.root / "missing.db"
        copy_database(self.db, source)
        with transaction(source) as conn:
            conn.execute("ALTER TABLE products RENAME COLUMN series TO unavailable")
        self.assertEqual(inspect_database_startup(source).mode, StartupMode.RECOVERY)
        self.unchanged(DatabaseRestoreError, lambda: restore_database(source, self.db))


class DesktopChecks(TradingDay):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        super().setUp()
        self.alternate = self.db
        self.db = self.root / "diaohuo.db"
        copy_database(self.alternate, self.db)
        for service in (self.payments, self.stock, self.returns, self.order, self.repair):
            service.db_path = self.db
        self.enterContext(patch.dict(os.environ, {"DIAOHUO_DATA_DIR": str(self.root)}))
        self.settings = QSettings(str(self.root / "tables.ini"), QSettings.Format.IniFormat)
        self.enterContext(patch("src.ui.tables.QSettings", return_value=self.settings))
        self.enterContext(patch.object(QMessageBox, "warning"))
        self.enterContext(patch.object(QMessageBox, "critical"))
        self.enterContext(patch.object(QMessageBox, "information"))
        self.addCleanup(self.close_window)
        self.open_window()

    def open_window(self):
        from src.main import MainWindow
        self.window = MainWindow()
        self.window.show()
        self.app.processEvents()

    def close_window(self):
        if getattr(self, "window", None) is not None:
            self.window.close()
            self.window.deleteLater()
            self.app.sendPostedEvents(self.window, QEvent.Type.DeferredDelete)
            self.window = None

    def run_menu(self, name):
        menu = next(a.menu() for a in self.window.menuBar().actions() if a.text() == "数据安全")
        action = next(a for a in menu.actions() if a.text() == name)
        self.assertTrue(action.isEnabled())
        action.trigger()

    def ship_other(self):
        self.stock.ship_quote(self.pending, shipped_date=self.day, request_key="B5000")

    def assert_paused(self):
        self.assertTrue(self.window.paused)
        self.assertFalse(self.window.tabs.isVisible())
        self.assertIn("只读", self.window.data_button.text())
        self.unchanged(DatabaseWriteBlocked, self.ship_other)
        self.unchanged(DatabaseWriteBlocked, lambda: CustomerService(self.db).create(name="新建"))
        self.unchanged(DatabaseWriteBlocked, lambda: self.receive(100))

    def test_live_reconcile_repair_restart_then_trade_other_customer(self):
        healthy = export_backup_data(self.db)
        self.damage()
        damaged = export_backup_data(self.db)
        self.run_menu("运行自动对账")
        self.assert_paused()
        self.assertEqual(inspect_database_startup(self.db).mode, StartupMode.READ_ONLY)
        CustomerService(self.alternate).create(name="另一独立临时库")
        dialogs = []

        def click(label):
            box = self.app.activeModalWidget()
            if not isinstance(box, QMessageBox):
                QTimer.singleShot(35, lambda: click(label))
                return
            dialogs.append((box.text(), box.defaultButton().text()))
            next(b for b in box.buttons() if b.text() == label).click()

        QTimer.singleShot(0, lambda: click("暂不处理"))
        self.run_menu("数据健康与修复中心…")
        self.assertEqual(export_backup_data(self.db), damaged)
        self.assertFalse(list((self.root / "backup").glob("pre_historical_repair_*.db")))
        self.assert_paused()
        QTimer.singleShot(0, lambda: click("备份并重算"))
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes), \
                patch.object(QApplication, "quit") as quit_app:
            self.run_menu("数据健康与修复中心…")
            quit_app.assert_called_once()
        self.assertTrue(self.window.restart_requested)
        self.assertEqual(len(dialogs), 2)
        self.assertEqual(dialogs[0][1], "暂不处理")
        for field in ("报价 #1", "客户 #1", "显示已收将减少 ¥10。", "凭证", "分配"):
            self.assertIn(field, dialogs[0][0])
        backup, = (self.root / "backup").glob("pre_historical_repair_*.db")
        self.assertEqual(export_backup_data(backup), damaged)
        repaired = export_backup_data(self.db)
        for table, rows in healthy.items():
            if table in ("audit_events", "operation_logs"):
                self.assertEqual(repaired[table][:-1], rows)
            else:
                self.assertEqual(repaired[table], rows, table)
        self.assertEqual(repaired["audit_events"][-1]["action"], "historical_repair")
        self.assert_paused()
        self.close_window()
        self.assertEqual(inspect_database_startup(self.db).mode, StartupMode.NORMAL)
        self.open_window()
        self.ship_other()
        self.ship_other()
        for _ in range(2):
            self.payments.receive_customer_payment(self.other, 500000, self.day, account_id=self.account,
                                                   request_key="B-paid")
        self.close_window()
        self.assertEqual(inspect_database_startup(self.db).mode, StartupMode.NORMAL)
        after = export_backup_data(self.db)
        self.assertEqual(after["quotes"][0], healthy["quotes"][0])
        self.assertEqual(after["quotes"][1]["received_amount_cents"], 500000)
        self.assertEqual([p["amount_cents"] for p in after["payments"]], [600000, 500000])
        self.assertEqual(after["batches"][0]["remaining"], 9)
        self.assertEqual(len(after["shipment_snapshots"]), 2)
        self.assertEqual(after["shipment_snapshots"][1]["cost_cents"], 80000)
        self.assertEqual(after["shipment_snapshots"][1]["revenue_cents"], 500000)

    def test_daily_flow_check_also_pauses_main_window(self):
        from src.ui.daily_flow import DailyFlow
        daily = DailyFlow(self.window.finance_tab, self.db)
        self.damage()
        daily.reconcile()
        self.assert_paused()

    def test_cancel_report_export_after_discovery_keeps_protection(self):
        self.damage()
        with patch.object(QFileDialog, "getSaveFileName", return_value=("", "")):
            self.run_menu("导出对账报告…")
        self.assert_paused()

    def test_export_anomalies_pauses_even_when_file_dialog_is_cancelled(self):
        self.damage()
        with patch.object(QFileDialog, "getSaveFileName", return_value=("", "")):
            self.run_menu("导出历史异常清单…")
        self.assert_paused()

    def test_healthy_result_cannot_clear_pause_after_failed_check(self):
        with patch.object(ReconciliationService, "run", side_effect=RuntimeError("检查中断")):
            self.run_menu("运行自动对账")
        self.assert_paused()
        self.run_menu("运行自动对账")
        self.assert_paused()

    def test_guard_rejects_during_check_and_releases_after_clean_result(self):
        report = ReconciliationService(self.db).run()
        attempts = []

        def run(**kwargs):
            try:
                self.ship_other()
            except DatabaseWriteBlocked:
                attempts.append("blocked")
            return report

        with patch.object(ReconciliationService, "run", side_effect=run):
            self.run_menu("运行自动对账")
        self.assertEqual(attempts, ["blocked"])
        self.assertFalse(self.window.paused)
        self.ship_other()

    def test_preview_after_clean_check_blocks_all_trading(self):
        self.run_menu("运行自动对账")
        self.damage()
        self.unchanged(DataConflictError, lambda: self.payments.preview_customer_payment(
            self.customer, 400000, self.day, account_id=self.account))
        self.assert_paused()

    def test_real_completion_dialog_displays_literal_text(self):
        from src.ui.workflow import saved_choice
        seen = []

        def finish():
            box = self.app.activeModalWidget()
            seen.append(box.text())
            box.defaultButton().click()

        QTimer.singleShot(0, finish)
        self.assertIsNone(saved_choice(self.window, "出库完成", "报价 #2", ["登记收款"]))
        self.assertEqual(seen, ["报价 #2"])
