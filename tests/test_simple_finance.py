"""Normal startup and desktop bookkeeping against disposable databases only."""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from openpyxl import load_workbook
from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QDialogButtonBox, QMessageBox

from src.models.connection import create_backup, read_snapshot, transaction
from src.models.finance_queries import get_finance_dashboard, list_financial_accounts
from src.models.finance_repository import BUSINESS_FLOW_CODE, account_balance_cents
from src.models.migrations import migrate_database
from src.models.queries import export_backup_data, get_payment_detail
from src.models.repositories import require_empty_import_target
from src.services.database_service import (
    current_database_is_empty, finish_normal_startup, inspect_database_startup, prepare_desktop_startup, restore_database, StartupMode,
)
from src.services.exceptions import DataConflictError, ValidationError
from src.services.finance_service import FinanceService
from src.services.inventory_service import InventoryService
from src.services.party_service import SupplierService, CustomerService
from src.services.payment_service import PaymentService, PreviewChanged
from src.services.product_service import ProductService
from src.services.reconciliation_service import ReconciliationService
from src.ui.finance_dialogs import ManualEntryDialog
from src.ui.finance_tab import FinanceTab
from src.ui.payment_flow import PaymentDialog, check_spending
from src.utils.excel_export import export_finance_to_excel
from src.utils.json_export import export_all_to_json


class SimpleFinance(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(dir="."))).resolve()
        self.db = self.root / "test.db"
        self.day = date.today().isoformat()
        self.finance = FinanceService(self.db)
        self.pay = PaymentService(self.db)

    def start(self, path=None):
        path = path or self.db
        assessment = inspect_database_startup(path)
        self.assertEqual(assessment.mode, StartupMode.NORMAL, assessment.error or assessment.report)
        finish_normal_startup(assessment)
        return FinanceService(path).business_account_id()

    def clean(self):
        report = ReconciliationService(self.db).run()
        self.assertTrue(report.is_clean, report.format_text())

    def test_empty_profile_auto_starts_once_and_strict_import_stays_closed(self):
        flow = self.start()
        first = export_backup_data(self.db)
        self.assertFalse(first["ledger_entries"])
        self.assertFalse(list_financial_accounts(db_path=self.db))
        self.assertTrue(current_database_is_empty(self.db))
        with read_snapshot(self.db) as conn, self.assertRaises(ValueError):
            require_empty_import_target(conn)
        self.assertEqual(flow, self.start())
        self.assertEqual(export_backup_data(self.db), first)
        self.assertEqual(len(list((self.root / "backup").glob("pre_business_ledger_*.db"))), 1)
        CustomerService(self.db).create(name="只有档案")
        self.assertFalse(current_database_is_empty(self.db))
        self.clean()

    def test_existing_wallet_same_name_untouched_and_correction_reverses_original(self):
        migrate_database(self.db)
        earlier = (date.today() - timedelta(days=10)).isoformat()
        wallet, = self.finance.initialize_finance(earlier, [dict(name="业务收支", opening_balance_cents=90000)])
        supplier = SupplierService(self.db).create(name="上游")
        payment = self.pay.record_supplier_payment(supplier, 1000, earlier, account_id=wallet)
        before = export_backup_data(self.db)
        flow = self.start()
        self.assertNotEqual(flow, wallet)
        after = export_backup_data(self.db)
        for table, original in before.items():
            rows = after[table]
            if table in ("ledger_accounts", "audit_events"):
                self.assertEqual(len(rows), len(original) + 1)
                rows = rows[:-1]
            self.assertEqual(original, rows, table)
        backup, = (self.root / "backup").glob("pre_business_ledger_*.db")
        self.assertEqual(before, export_backup_data(backup))
        self.assertEqual(list_financial_accounts(db_path=self.db)[0]["balance_cents"], 89000)
        dialog = PaymentDialog(None, self.pay, customer=False, owner_id=supplier,
                               payment=get_payment_detail(payment, self.db))
        dialog.amount.setText("21.52")
        dialog.reason.setText("更正金额")
        dialog.check.click()
        self.assertTrue(dialog.submit.isEnabled(), dialog.message.text())
        with patch("src.ui.payment_flow.confirm_negative") as warning:
            dialog.submit.click()
            warning.assert_not_called()
        replacement = get_payment_detail(dialog.saved_id, self.db)
        self.assertEqual(replacement["account_id"], flow)
        self.assertEqual(replacement["amount_cents"], 2152)
        self.assertEqual(get_payment_detail(payment, self.db)["account_id"], wallet)
        with read_snapshot(self.db) as conn:
            self.assertEqual(account_balance_cents(conn, wallet), 90000)
            self.assertEqual(account_balance_cents(conn, flow), -2152)
        self.pay.void_payment(dialog.saved_id, "撤销", reversal_date=self.day)
        self.clean()

    def test_backup_failure_and_late_opening_failure_leave_no_partial_setup(self):
        migrate_database(self.db)
        SupplierService(self.db).create(name="期初供应商")
        before = export_backup_data(self.db)
        for name in ("create_backup", "audit"):
            with patch("src.services.finance_service." + name, side_effect=OSError(name)), self.assertRaises(OSError):
                self.start()
            self.assertEqual(before, export_backup_data(self.db))
        self.start()
        self.clean()

    def test_existing_unopened_inventory_preserved_and_opened_once(self):
        migrate_database(self.db)
        SupplierService(self.db).create(name="旧版供应商")
        with transaction(self.db) as conn:
            conn.execute("INSERT INTO products(series) VALUES('旧机型')")
            conn.execute("INSERT INTO batches(product_id,supplier_id,date,quantity,remaining,purchase_price_cents)"
                         " VALUES(1,1,'2025-01-01',1,1,89932)")
            conn.execute("INSERT INTO inventory_movements(movement_date,movement_type,product_id,batch_id,"
                         "quantity_delta,unit_cost_cents,total_cost_cents,source_type,source_id,idempotency_key)"
                         " VALUES('2025-01-01','purchase_receipt',1,1,1,89932,89932,'batch','1','batch:1:receipt')")
            conn.execute("UPDATE suppliers SET balance_cents=89932 WHERE id=1")
        before = export_backup_data(self.db)
        self.start()
        after = export_backup_data(self.db)
        for table in ("products", "suppliers", "batches", "inventory_movements"):
            self.assertEqual(after[table], before[table])
        self.assertCountEqual([r["event_type"] for r in after["ledger_entries"]],
                              ["opening_inventory", "opening_payable"])
        self.assertEqual(get_finance_dashboard(db_path=self.db)["payable_cents"], 89932)
        self.start()
        self.assertEqual(export_backup_data(self.db), after)
        self.clean()

    def test_conflicting_old_customer_amount_is_not_erased(self):
        migrate_database(self.db)
        with transaction(self.db) as conn:
            conn.execute("INSERT INTO customers(name,balance_cents) VALUES('旧资料', 9999)")
        before = export_backup_data(self.db)
        with self.assertRaises(DataConflictError):
            self.finance.prepare_business_ledger()
        assessment, message = prepare_desktop_startup(self.db)
        self.assertIsNone(message)
        self.assertEqual(assessment.mode, StartupMode.READ_ONLY)
        self.assertIn("历史余额", assessment.report.format_text())
        self.assertEqual(before, export_backup_data(self.db))

    def test_reserved_account_cannot_be_disabled_or_used_for_wallet_adjustments(self):
        flow = self.start()
        wallet = self.finance.create_account("原现金")
        before = export_backup_data(self.db)
        with self.assertRaises(ValidationError):
            self.finance.update_account(flow, name="原现金", is_active=False)
        with self.assertRaises(ValidationError):
            self.finance.adjust_account(account_id=flow, delta_cents=50, entry_date=self.day, reason="测试")
        with self.assertRaises(ValidationError):
            self.finance.transfer(from_account_id=wallet, to_account_id=flow, entry_date=self.day, amount_cents=1)
        self.assertEqual(before, export_backup_data(self.db))
        with transaction(self.db) as conn:
            conn.execute("UPDATE ledger_accounts SET is_active=0 WHERE code=?", (BUSINESS_FLOW_CODE,))
        invalid = export_backup_data(self.db)
        with self.assertRaises(ValidationError):
            self.finance.prepare_business_ledger()
        self.assertEqual(invalid, export_backup_data(self.db))

    def test_negative_net_flow_does_not_override_stale_preview_or_rollback(self):
        flow = self.start()
        supplier = SupplierService(self.db).create(name="上游")
        product = ProductService(self.db).create(series="样机")
        args = dict(supplier_id=supplier, amount_cents=201, pay_date=self.day, account_id=flow)
        old = self.pay.preview_supplier_payment(**args)
        self.pay.record_supplier_payment(**args, expected_preview=old)
        before = export_backup_data(self.db)
        with self.assertRaises(PreviewChanged):
            self.pay.record_supplier_payment(**args, expected_preview=old)
        stock = InventoryService(self.db)
        fields = dict(purchase_price_cents=50000, quantity=1, supplier_id=supplier, account_id=flow)
        impact = stock.preview_receipt_funds(**fields)
        self.assertEqual(impact.amount_cents, 49799)
        with patch("src.services.inventory_service.audit", side_effect=OSError), self.assertRaises(OSError):
            stock.receive_batch(product_id=product, date=self.day, settlement_mode="paid",
                                **fields, **check_spending(None, impact))
        self.assertEqual(before, export_backup_data(self.db))
        stock.receive_batch(product_id=product, date=self.day, settlement_mode="paid",
                            **fields, **check_spending(None, impact))
        with read_snapshot(self.db) as conn:
            self.assertEqual(account_balance_cents(conn, flow), -50000)
        self.clean()

    def test_first_expense_income_ui_and_roundtrip(self):
        flow = self.start()
        tab = FinanceTab(db_path=self.db)
        tab.resize(1300, 800)
        tab.refresh()
        tab.show()
        self.addCleanup(tab.close)
        self.app.processEvents()
        self.assertEqual(tab.section_tabs.tabText(tab.section_tabs.currentIndex()), "应收应付")
        self.assertFalse(hasattr(tab, "setup_button"))
        tab.section_tabs.setCurrentIndex(1)
        self.assertFalse(tab.wallet_toggle.isVisible())
        self.assertFalse(tab.accounts_table.isVisible())
        for kind, amount in (("expense", "200.52"), ("income", "100.01")):
            dialog = ManualEntryDialog(kind, tab, db_path=self.db)
            self.assertFalse(hasattr(dialog, "account_combo"))
            dialog.amount_spin.setText(amount)
            self.assertEqual(dialog.get_data()["account_id"], flow)
            ok = dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Ok)
            QTimer.singleShot(0, lambda: QTest.mouseClick(ok, Qt.MouseButton.LeftButton))
            with patch.object(QMessageBox, "information"), patch("src.ui.payment_flow.confirm_negative") as warning:
                tab._post_form(dialog, kind, "保存成功")
                warning.assert_not_called()
        tab.refresh()
        self.assertEqual(tab.daily_table.rowCount(), 2)
        self.assertEqual(get_finance_dashboard(db_path=self.db)["cash_change_cents"], -10051)
        self.assertEqual(get_finance_dashboard(db_path=self.db)["net_profit_cents"], -10051)
        self.assertFalse(current_database_is_empty(self.db))
        self.clean()
        path = self.root / "ledger.xlsx"
        export_finance_to_excel(path, date_from=self.day, date_to=self.day, db_path=self.db)
        book = load_workbook(path)
        self.assertNotIn("资金账户", book.sheetnames)
        self.assertEqual(book["账户流水"].max_row, 3)
        book.close()
        before = export_backup_data(self.db)
        export_all_to_json(self.root / "export.json", self.db)
        for kind, source in (("json", self.root / "export.json"), ("sqlite", create_backup(self.db).path)):
            target = self.root / kind / "restored.db"
            restore_database(source, target, backup_format=kind)
            self.assertEqual(self.start(target), flow)
            self.assertEqual(export_backup_data(target), before)
