"""Supplier identity and receipt atomicity regressions; never use business data."""
import os
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from PyQt6.QtWidgets import QApplication, QDialog
from PyQt6.QtCore import Qt
from PyQt6.QtTest import QTest
from src.models.connection import connect
from src.models.migrations import migrate_database
from src.services.finance_service import FinanceService
from src.services.inventory_service import InventoryService
from src.services.party_service import SupplierService, CustomerService
from src.services.product_service import ProductService
from src.services.exceptions import ServiceError
from src.services.payment_service import PaymentService
from src.services.return_service import ReturnService
from src.services.reconciliation_service import ReconciliationService
from src.ui.finance_dialogs import BatchDialog


class ReceiptTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(dir=".")
        self.addCleanup(folder.cleanup)
        self.db = Path(folder.name).resolve() / 'receipt.db'
        migrate_database(self.db)
        self.account, = FinanceService(self.db).initialize_finance(
            '2026-12-03', [dict(name='现金', opening_balance_cents=5000000)])
        self.product = ProductService(self.db).create(series='测试')
        self.stock = InventoryService(self.db)
        self.parties = SupplierService(self.db)

    def receive(self, **kwargs):
        args = dict(product_id=self.product, purchase_price_cents=530000,
                    quantity=1, date='2026-12-03', supplier_name='新供应商')
        args.update(kwargs)
        return self.stock.receive_batch(**args)

    def rows(self, sql):
        conn = connect(self.db, read_only=True)
        try:
            return [dict(row) for row in conn.execute(sql)]
        finally:
            conn.close()

    def snapshot(self):
        tables = ['suppliers', 'batches', 'ledger_entries', 'ledger_lines',
                  'inventory_movements', 'payments', 'supplier_payment_allocations',
                  'audit_events', 'operation_logs']
        return {table: self.rows('SELECT * FROM ' + table) for table in tables}

    def test_new_name_replaces_stale_id_and_posts_correct_party(self):
        # A text edit must never charge the former supplier, even with a stale candidate ID.
        old = self.parties.create(name='旧供应商')
        self.receive(supplier_id=old)
        supplier = self.rows("SELECT * FROM suppliers WHERE name='新供应商'")[0]
        self.assertEqual(supplier['balance_cents'], 530000)
        self.assertEqual(self.rows('SELECT supplier_id FROM batches')[0]['supplier_id'], supplier['id'])
        self.assertEqual(self.rows(f'SELECT balance_cents FROM suppliers WHERE id={old}')[0]['balance_cents'], 0)

    def test_existing_trimmed_name_and_customer_separation(self):
        # Names are exact after trimming; customer IDs cannot supply a supplier identity.
        CustomerService(self.db).create(name='新供应商')
        self.receive()
        self.receive(supplier_name=' 新供应商 ')
        self.assertEqual(len(self.rows('SELECT * FROM suppliers')), 1)

    def test_duplicate_name_requires_selection_and_stale_selection_rejected(self):
        # An explicit snapshot disambiguates duplicates, but cannot survive a rename.
        selected = self.parties.create(name='同名')
        self.parties.create(name='同名')
        with self.assertRaises(ServiceError):
            self.receive(supplier_name='同名')
        self.receive(supplier_name='同名', supplier_id=selected, selected_supplier_name='同名')
        self.parties.update(selected, name='改名')
        with self.assertRaises(ServiceError):
            self.receive(supplier_name='同名', supplier_id=selected, selected_supplier_name='同名')

    def test_deleted_name_and_empty_credit_rejected(self):
        # Deleted parties require manual recovery; empty credit cannot inherit an ID.
        selected = self.parties.create(name='删除')
        self.parties.delete(selected)
        for args in [dict(supplier_name='删除'), dict(supplier_name='', supplier_id=selected)]:
            with self.assertRaises(ServiceError):
                self.receive(**args)

    def test_paid_empty_and_paid_new_supplier(self):
        # Clearing supplier on cash purchase is valid; named purchases settle their own AP.
        old = self.parties.create(name='旧')
        self.receive(supplier_name='', supplier_id=old, settlement_mode='paid', account_id=self.account)
        self.assertIsNone(self.rows('SELECT supplier_id FROM batches')[0]['supplier_id'])
        self.receive(settlement_mode='paid', account_id=self.account)
        self.assertEqual(self.rows("SELECT balance_cents FROM suppliers WHERE name='新供应商'")[0]['balance_cents'], 0)

    def test_all_writes_rollback_at_multiple_stages(self):
        # Faults after supplier creation, posting, payment and audit must erase the whole attempt.
        for target in ['insert_batch', 'insert_inventory_movement', 'add_supplier_payment_allocation', 'log_operation']:
            with self.subTest(target=target):
                before = self.snapshot()
                with patch('src.services.inventory_service.' + target, side_effect=RuntimeError('injected')):
                    with self.assertRaises(RuntimeError):
                        self.receive(settlement_mode='paid', account_id=self.account)
                self.assertEqual(before, self.snapshot())

    def test_concurrent_receipts_share_supplier(self):
        # Two real purchase intents produce two batches, but only one newly resolved supplier.
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.receive(), range(2)))
        self.assertEqual(len(set(results)), 2)
        self.assertEqual(len(self.rows('SELECT * FROM suppliers')), 1)

    def test_legacy_id_path(self):
        # Existing service callers need no text-selection contract.
        supplier = self.parties.create(name='旧接口')
        self.receive(supplier_name=None, supplier_id=supplier)
        self.assertEqual(self.rows('SELECT supplier_id FROM batches')[0]['supplier_id'], supplier)

    def test_advances_return_and_reconciliation(self):
        # Only the resolved party's advance is consumed; refund retains the original source.
        supplier = self.parties.create(name='新供应商')
        other = self.parties.create(name='其他供应商')
        payments = PaymentService(self.db)
        payments.record_supplier_payment(supplier, 200000, '2026-12-03', account_id=self.account)
        payments.record_supplier_payment(other, 100000, '2026-12-03', account_id=self.account)
        batch = self.receive(settlement_mode='paid', account_id=self.account)
        self.assertEqual(self.rows(f'SELECT balance_cents FROM suppliers WHERE id={other}')[0]['balance_cents'], -100000)
        self.assertEqual(self.rows(f'SELECT SUM(amount_cents) AS total FROM supplier_payment_allocations WHERE batch_id={batch}')[0]['total'], 530000)
        report = ReconciliationService(self.db).run()
        self.assertTrue(report.is_clean, report.format_text())
        ReturnService(self.db).return_purchase(batch, quantity=1, return_date='2026-12-03',
            reason='测试退货', refund_account_id=self.account, cash_refund_cents=530000)
        report = ReconciliationService(self.db).run()
        self.assertTrue(report.is_clean, report.format_text())

    def test_invalid_inputs_leave_no_records(self):
        # Invalid date, account, product, types and overflow cannot leave a new supplier behind.
        for args in [dict(quantity=True), dict(quantity=1.5), dict(quantity=0),
                     dict(purchase_price_cents=2**63), dict(date='2026-12-02'),
                     dict(date='invalid'), dict(product_id=-1), dict(supplier_name=12),
                     dict(settlement_mode='paid', account_id=-1)]:
            with self.subTest(args=args):
                before = self.snapshot()
                with self.assertRaises(ServiceError):
                    self.receive(**args)
                self.assertEqual(before, self.snapshot())

    def test_explicit_deleted_selection_rejected_with_active_namesake(self):
        # A deleted selection cannot silently redirect to another supplier with the same name.
        selected = self.parties.create(name='同名')
        self.parties.delete(selected)
        self.parties.create(name='同名')
        with self.assertRaises(ServiceError):
            self.receive(supplier_name='同名', supplier_id=selected, selected_supplier_name='同名')


class DialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def dialog(self, **kwargs):
        with patch('src.ui.finance_dialogs.list_suppliers', return_value=[dict(id=50, name='Old')]), patch('src.ui.finance_dialogs.list_financial_accounts', return_value=[]), patch('src.ui.finance_dialogs._restore_last_account'):
            return BatchDialog(db_path='never-opened', **kwargs)

    def test_empty_initial_and_edited_identity(self):
        # Reproduces the original stale currentData bug without any database access.
        dlg = self.dialog()
        self.assertEqual(dlg.supplier_combo.currentText(), '')
        dlg.supplier_combo.setCurrentIndex(0)
        dlg.supplier_combo.setEditText('New')
        self.assertIsNone(dlg.get_data()['supplier_id'])
        self.assertEqual(dlg.get_data()['supplier_name'], 'New')
        dlg.reject()

    def test_failure_preserves_input_and_success_cannot_repeat(self):
        # Callback failure keeps the same form; reentry and post-success clicks do not resubmit.
        calls = []
        def submit(data):
            calls.append(data)
            dlg._accept()
            if len(calls) == 1:
                raise ServiceError('失败')
        dlg = self.dialog(submit=submit)
        dlg.supplier_combo.setEditText('New')
        with patch('src.ui.finance_dialogs.QMessageBox.warning'):
            dlg._accept()
        self.assertEqual(dlg.result(), QDialog.DialogCode.Rejected)
        self.assertEqual(dlg.supplier_combo.currentText(), 'New')
        dlg._accept()
        dlg._accept()
        self.assertEqual(len(calls), 2)
        self.assertEqual(dlg.result(), QDialog.DialogCode.Accepted)

    def test_return_key_does_not_restore_old_identity(self):
        # Real Qt key events must use the final text, without auto-inserting an item.
        submitted = []
        dlg = self.dialog(submit=submitted.append)
        dlg.show()
        dlg.supplier_combo.setCurrentIndex(0)
        editor = dlg.supplier_combo.lineEdit()
        editor.setFocus()
        editor.selectAll()
        QTest.keyClicks(editor, 'New')
        QTest.keyClick(editor, Qt.Key.Key_Return)
        self.app.processEvents()
        self.assertEqual(len(submitted), 1)
        self.assertEqual(submitted[0]['supplier_name'], 'New')
        self.assertIsNone(submitted[0]['supplier_id'])
        self.assertEqual(dlg.supplier_combo.count(), 1)

    def test_duplicate_labels_and_explicit_selection(self):
        # Both duplicate candidates must be distinguishable, while submitted names stay clean.
        with patch('src.ui.finance_dialogs.list_suppliers', return_value=[dict(id=1, name='Same'), dict(id=2, name='Same')]), patch('src.ui.finance_dialogs.list_financial_accounts', return_value=[]), patch('src.ui.finance_dialogs._restore_last_account'):
            dlg = BatchDialog(db_path='never-opened')
        for index in range(2):
            self.assertIn('ID:', dlg.supplier_combo.itemText(index))
            dlg.supplier_combo.setCurrentIndex(index)
            self.assertEqual(dlg.get_data()['supplier_id'], index + 1)
            self.assertEqual(dlg.get_data()['supplier_name'], 'Same')
        dlg.reject()


if __name__ == '__main__':
    unittest.main()
