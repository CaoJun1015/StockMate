"""Self-service repair exercises on disposable, isolated schema 9 databases."""
from dataclasses import replace
from unittest.mock import patch

from PyQt6.QtCore import QTimer
from PyQt6.QtWidgets import QApplication, QMessageBox

import test_pending_regressions as fixtures
from src.models.connection import (
    DatabaseRestoreError, DatabaseWriteBlocked, connect, restrict_database_writes, transaction,
)
from src.models.queries import export_backup_data
from src.models.repair_repository import repair_history
from src.services import historical_repair_service as repair
from src.services.database_service import inspect_database_startup, StartupMode
from src.services.exceptions import ValidationError
from src.services.party_service import CustomerService
from src.ui.repair_center import RepairCenter
from src.ui.startup_recovery import StartupRecoveryWindow


class SelfRepairTests(fixtures._Base):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        super().setUp()
        self.service = repair.HistoricalRepairService(self.db)
        self.supplier = self.parties.create(name="隔离测试上游")
        self.batch = self.stock.receive_batch(product_id=self.product, purchase_price_cents=12345,
            quantity=10, date=self.day, supplier_id=self.supplier)
        self.quote = self.order.create_quote(batch_id=self.batch, customer_id=self.customer,
            quote_price_cents=20001, quote_quantity=3, quote_date=self.day)
        self.stock.ship_quote(self.quote, shipped_date=self.day)
        self.receipt = self.payments.receive_customer_payment(
            self.customer, 20001, self.day, account_id=self.account)
        self.assertTrue(self.service.audit().report.is_clean)

    def corrupt_caches(self):
        with transaction(self.db) as conn:
            conn.execute("UPDATE suppliers SET balance_cents=11 WHERE id=?", (self.supplier,))
            conn.execute("UPDATE batches SET remaining=9 WHERE id=?", (self.batch,))
            conn.execute("UPDATE quotes SET paid='是',status='已收款',received_amount_cents=0 WHERE id=?",
                         (self.quote,))

    def test_simulate_mixed_and_repair_once_in_restricted_startup(self):
        original = export_backup_data(self.db)
        self.corrupt_caches()
        before = export_backup_data(self.db)
        with restrict_database_writes(self.db):
            self.assertEqual(inspect_database_startup(self.db).mode, StartupMode.READ_ONLY)
            plan = self.service.audit()
            self.assertEqual(len(plan.repairable), 3, plan.format_text())
            self.assertEqual(export_backup_data(self.db), before)
            self.assertFalse((self.root / "backup").exists())
            result = self.service.apply(plan, reason="测试确认")
            self.assertTrue(result.remaining_report.is_clean)
            self.assertEqual(export_backup_data(result.backup.path), before)
            with self.assertRaises(DatabaseWriteBlocked):
                connect(self.db)
            with self.assertRaisesRegex(DatabaseRestoreError, "变化"):
                self.service.apply(plan, reason="重复点击")
        self.assertEqual(inspect_database_startup(self.db).mode, StartupMode.NORMAL)
        after = export_backup_data(self.db)
        for table, items in original.items():
            if table not in ("audit_events", "operation_logs"):
                self.assertEqual(after[table], items, table)
            else:
                self.assertEqual(len(after[table]), len(items)+3)
                self.assertEqual(after[table][:len(items)], items)
        self.assertEqual(len(repair_history(self.db)), 3)

    def test_paid_flag_only_and_full_return_status(self):
        with transaction(self.db) as conn:
            conn.execute("UPDATE quotes SET paid='是' WHERE id=?", (self.quote,))
        self.service.apply(self.service.audit(), reason="结清标记")
        self.returns.return_sale(self.quote, quantity=3, return_date=self.day, restock=False, reason="全退")
        with transaction(self.db) as conn:
            conn.execute("UPDATE quotes SET status='已出库' WHERE id=?", (self.quote,))
        plan = self.service.audit()
        self.assertEqual(plan.repairable[0].after["status"], "已全退")
        self.service.apply(plan, reason="退货状态")
        self.assertEqual(self._batch_remaining(self.batch), 7)

    def test_sale_restock_and_purchase_return_keep_original_cost_and_supply(self):
        self.returns.return_sale(self.quote, quantity=1, return_date=self.day, restock=True, reason="回库")
        self.returns.return_purchase(self.batch, quantity=2, return_date=self.day, reason="采购退货")
        original = export_backup_data(self.db)
        self.corrupt_caches()
        plan = self.service.audit()
        self.assertEqual(len(plan.repairable), 3, plan.format_text())
        self.service.apply(plan, reason="核实退货")
        self.assertEqual(self._batch_remaining(self.batch), 6)
        after = export_backup_data(self.db)
        for table in ("inventory_movements","ledger_entries","ledger_lines","purchase_returns",
                      "sales_returns","shipment_allocations","suppliers","quotes"):
            self.assertEqual(after[table], original[table])

    def test_wrong_movement_reference_never_backfills_inventory(self):
        self.corrupt_caches()
        with transaction(self.db) as conn:
            conn.execute("UPDATE inventory_movements SET source_id='888' WHERE movement_type='sales_shipment'")
        before = export_backup_data(self.db)
        plan = self.service.audit()
        self.assertFalse(plan.repairable)
        self.assertIn("暂停", plan.blocked)
        with self.assertRaises(ValidationError):
            self.service.apply(plan, reason="不能部分提交")
        self.assertEqual(export_backup_data(self.db), before)

    def test_zero_only_for_provably_unused_customer(self):
        fixtures.MigrationReconcileRestoreTests._use_legacy_party_balances(self)
        unused = CustomerService(self.db).create(name="空档案样本")
        with transaction(self.db) as conn:
            conn.execute("UPDATE customers SET balance_cents=NULL WHERE id=?", (unused,))
        plan = self.service.audit()
        self.assertEqual(plan.repairable[0].after, {"balance_cents": 0})
        self.service.apply(plan, reason="未使用档案")
        with transaction(self.db) as conn:
            conn.execute("UPDATE customers SET balance_cents=NULL WHERE id=?", (self.customer,))
        self.assertFalse(self.service.audit().repairable)

    def test_cross_customer_allocation_refused(self):
        other = CustomerService(self.db).create(name="客户")
        with transaction(self.db) as conn:
            conn.execute("UPDATE payments SET customer_id=? WHERE id=?", (other, self.receipt.payment_id))
            conn.execute("UPDATE quotes SET received_amount_cents=0 WHERE id=?", (self.quote,))
        self.assertFalse(self.service.audit().repairable)

    def test_lost_allocation_cannot_be_reclassified_as_an_advance(self):
        with transaction(self.db) as conn:
            conn.execute("DELETE FROM payment_allocations WHERE payment_id=?", (self.receipt.payment_id,))
        plan = self.service.audit()
        self.assertFalse(plan.repairable)
        self.assertIn("收款分配", plan.format_text())
        report = self.service.export(plan, self.root / "report.txt")
        self.assertEqual(report.read_text(encoding="utf-8"), plan.format_text())
        with self.assertRaises(FileExistsError):
            self.service.export(plan, self.db)

    def test_reversed_receipt_requires_exact_inverse(self):
        self.payments.void_payment(self.receipt.payment_id, "原收款作废", reversal_date=self.day)
        with transaction(self.db) as conn:
            conn.execute("UPDATE quotes SET received_amount_cents=20001 WHERE id=?", (self.quote,))
        plan = self.service.audit()
        self.assertEqual(plan.repairable[0].after["received_amount_cents"], 0)
        self.service.apply(plan, reason="核对作废")
        with transaction(self.db) as conn:
            conn.execute("UPDATE payment_allocations SET amount_cents=-20000 WHERE amount_cents<0")
        self.assertFalse(self.service.audit().repairable)

    def test_advance_at_shipment_requires_matching_audit_and_allocation(self):
        self.payments.receive_customer_payment(self.customer, 50002, self.day, account_id=self.account)
        q = self.order.create_quote(batch_id=self.batch, customer_id=self.customer,
            quote_price_cents=20000, quote_quantity=1, quote_date=self.day)
        self.stock.ship_quote(q, shipped_date=self.day)
        with transaction(self.db) as conn:
            conn.execute("UPDATE quotes SET received_amount_cents=0 WHERE id=?", (q,))
        plan = self.service.audit()
        self.assertEqual(plan.repairable[0].after["received_amount_cents"], 10000)
        self.service.apply(plan, reason="预收抵扣")
        with transaction(self.db) as conn:
            conn.execute("DELETE FROM payment_allocations WHERE quote_id=?", (q,))
        self.assertFalse(self.service.audit().repairable)

    def test_cash_refund_and_released_allocation_keep_original_sources(self):
        self.payments.receive_customer_payment(self.customer, 40002, self.day, account_id=self.account)
        self.returns.return_sale(self.quote, quantity=1, return_date=self.day, restock=True,
            reason="部分退货", cash_refund_cents=20001, refund_account_id=self.account)
        original = export_backup_data(self.db)
        self.corrupt_caches()
        plan = self.service.audit()
        self.assertEqual(len(plan.repairable), 3, plan.format_text())
        self.service.apply(plan, reason="核对退款")
        after = export_backup_data(self.db)
        for table in ("quotes", "payment_refund_allocations", "payment_allocations", "payments"):
            self.assertEqual(after[table], original[table])

    def test_multiple_batches_reconcile_separate_costs(self):
        second = self.stock.receive_batch(product_id=self.product, purchase_price_cents=17501,
            quantity=6, date=self.day, supplier_id=self.supplier)
        q = self.order.create_quote(batch_id=self.batch, customer_id=self.customer,
            quote_price_cents=20002, quote_quantity=8, quote_date=self.day)
        self.stock.ship_quote(q, shipped_date=self.day, allocations=[
            dict(batch_id=self.batch, quantity=5), dict(batch_id=second, quantity=3)])
        with transaction(self.db) as conn:
            conn.execute("UPDATE batches SET remaining=1")
        plan = self.service.audit()
        self.assertEqual([item.after["remaining"] for item in plan.repairable], [2, 3], plan.format_text())
        self.service.apply(plan, reason="核对批次")
        self.assertEqual((self._batch_remaining(self.batch), self._batch_remaining(second)), (2, 3))

    def test_backup_changed_before_commit_rolls_back_and_is_not_marked_verified(self):
        self.corrupt_caches()
        plan = self.service.audit()
        original = export_backup_data(self.db)
        verify = repair.check_backup_file

        def tamper(path, expected):
            with path.open("ab") as stream:
                stream.write(b"altered")
            return verify(path, expected)

        with patch.object(repair, "check_backup_file", side_effect=tamper), \
                self.assertRaisesRegex(DatabaseRestoreError, "备份复核失败") as caught:
            self.service.apply(plan, reason="模拟外部改写")
        self.assertIsNone(caught.exception.safety_backup)
        self.assertEqual(export_backup_data(self.db), original)

    def test_decline_and_failed_refresh_disable_outdated_actions(self):
        self.corrupt_caches()
        dialog = RepairCenter(None, self.db, self.service.audit())
        self.addCleanup(dialog.close)
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.No):
            dialog.submit.click()
        self.assertFalse(dialog.result())
        with patch.object(dialog.service, "audit", side_effect=ValueError("模拟读取失败")), \
                patch.object(QMessageBox, "warning"):
            dialog._refresh()
        self.assertFalse(dialog.export_button.isEnabled())
        self.assertFalse(dialog.submit.isEnabled())
        dialog._refresh()
        self.assertTrue(dialog.submit.isEnabled())
        self.assertFalse((self.root / "backup").exists())

    def test_supplier_numeric_cache_requires_independent_business_agreement(self):
        with transaction(self.db) as conn:
            conn.execute("UPDATE suppliers SET balance_cents=0 WHERE id=?", (self.supplier,))
            conn.execute("UPDATE ledger_lines SET credit_cents=1000 WHERE supplier_id=? AND credit_cents>0",
                         (self.supplier,))
        self.assertFalse(self.service.audit().repairable)

    def test_supplier_prepayment_sign_is_preserved(self):
        self.payments.record_supplier_payment(self.supplier, 123451, self.day, account_id=self.account)
        with transaction(self.db) as conn:
            conn.execute("UPDATE suppliers SET balance_cents=1 WHERE id=?", (self.supplier,))
        plan = self.service.audit()
        self.assertEqual(plan.repairable[0].after, {"balance_cents": -1})
        self.assertIn("预付或待退 ¥0（1 分）", plan.format_text())
        self.service.apply(plan, reason="核实预付")
        self.assertTrue(self.service.audit().report.is_clean)

    def test_unknown_trigger_blocks_cache_writes(self):
        self.corrupt_caches()
        with transaction(self.db) as conn:
            conn.execute("""CREATE TRIGGER unexpected AFTER UPDATE ON batches
                            BEGIN UPDATE quotes SET remark='意外变更'; END""")
        before = export_backup_data(self.db)
        plan = self.service.audit()
        self.assertFalse(plan.repairable)
        self.assertIn("触发器", plan.blocked)
        self.assertEqual(export_backup_data(self.db), before)

    def test_tampering_stale_plan_and_post_backup_change_rejected(self):
        self.corrupt_caches()
        plan = self.service.audit()
        change = replace(plan.repairable[0], after={"remaining": 800})
        forged = replace(plan, repairable=(change, *plan.repairable[1:]))
        with self.assertRaisesRegex(DatabaseRestoreError, "项目已变化"):
            self.service.apply(forged, reason="改过的预览")
        original_backup = self.service._create_verified_backup
        def late_write():
            backup = original_backup()
            CustomerService(self.db).create(name="备份后变更")
            return backup
        with patch.object(self.service, "_create_verified_backup", side_effect=late_write), \
                self.assertRaisesRegex(DatabaseRestoreError, "备份后数据已变化"):
            self.service.apply(plan, reason="过期")
        self.assertEqual(len(repair_history(self.db)), 0)
        self.assertEqual(self._batch_remaining(self.batch), 9)

    def test_late_verification_or_audit_failure_rolls_back_everything(self):
        self.corrupt_caches()
        plan = self.service.audit()
        before = export_backup_data(self.db)
        with patch.object(repair, "audit", side_effect=RuntimeError("模拟审计失败")), \
                self.assertRaisesRegex(DatabaseRestoreError, "审计失败"):
            self.service.apply(plan, reason="测试")
        self.assertEqual(export_backup_data(self.db), before)
        with patch.object(repair.ReconciliationService, "run", return_value=plan.report), \
                self.assertRaisesRegex(DatabaseRestoreError, "修复未提交"):
            self.service.apply(plan, reason="复核失败")
        self.assertEqual(export_backup_data(self.db), before)

    def test_readonly_ui_review_cancel_apply_and_history(self):
        self.corrupt_caches()
        with restrict_database_writes(self.db):
            window = StartupRecoveryWindow(inspect_database_startup(self.db))
            self.addCleanup(window.close)
            self.assertFalse(window.review_button.isHidden())
            self.assertIn("3 项", window.heading.text())
            with patch.object(RepairCenter, "exec", return_value=0):
                window._review()
            self.assertFalse((self.root / "backup").exists())
            def submit():
                dialog = self.app.activeModalWidget()
                dialog.submit.click()
            QTimer.singleShot(0, submit)
            with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
                window._review()
            self.assertTrue(window.restart_requested)
            history = RepairCenter(None, self.db, self.service.audit())
            self.addCleanup(history.close)
            history.tabs.setCurrentIndex(1)
            self.assertEqual(history.history.rowCount(), 3)
            self.assertFalse(history.submit.isEnabled())
            with self.assertRaises(DatabaseWriteBlocked):
                connect(self.db)
        self.assertEqual(inspect_database_startup(self.db).mode, StartupMode.NORMAL)
