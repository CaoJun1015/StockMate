from unittest.mock import patch

from PyQt6.QtCore import QDate
from PyQt6.QtWidgets import QApplication, QMessageBox, QDialogButtonBox

from test_pending_regressions import _Base
from src.models.queries import export_backup_data, list_batches, get_quote_detail
from src.services.database_service import inspect_database_startup, StartupMode
from src.services.exceptions import DataConflictError, ValidationError
from src.services.finance_service import FinanceService
from src.services.product_service import ProductService
from src.ui.dialogs import ShipmentDialog
from src.ui.finance_dialogs import BatchDialog, ReturnDialog


class ReceiptReturnForms(_Base):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        super().setUp()
        self.flow = FinanceService(self.db).prepare_business_ledger()
        self.supplier = self.parties.create(name="原供应商")
        self.batch = self.stock.receive_batch(product_id=self.product, supplier_id=self.supplier,
            purchase_price_cents=100000, quantity=10, date=self.day)
        self.payments.record_supplier_payment(self.supplier, 600000, self.day, account_id=self.account)

    def test_change_model_retains_draft_and_paid_without_supplier_is_explained(self):
        other = ProductService(self.db).create(series="同系列", cpu="新配置")
        calls = []
        dlg = BatchDialog(product_id=self.product, db_path=self.db, submit=calls.append)
        dlg.settlement_combo.setCurrentIndex(1)
        self.assertIn("无法办理采购退货", dlg.supplier_hint.text())
        dlg.supplier_combo.setCurrentIndex(dlg.supplier_combo.findData(self.supplier))
        self.assertFalse(dlg.supplier_hint.text())
        self.assertFalse(hasattr(dlg, "account_combo"))
        self.assertEqual(dlg.get_data()["account_id"], self.flow)
        dlg.quantity_spin.setValue(2)
        dlg.sn_edit.setText("SN1234,SN1235")
        dlg.remark_edit.setText("保留原输入")
        before = dlg.get_data()
        dlg.product_combo.setCurrentIndex(dlg.product_combo.findData(other))
        self.assertEqual(dlg.get_data(), dict(before, product_id=other))
        with patch.object(QMessageBox, "warning") as warning:
            dlg._accept()
            self.assertIn("零成本", warning.call_args.args[-1])
        self.assertFalse(calls)
        dlg.price_spin.setText("1,000.09")
        dlg._accept()
        dlg._accept()
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["product_id"], other)

    def test_purchase_preview_revalidates_and_uses_purchase_not_sale_limit(self):
        args = dict(quantity=5, return_date=self.day, cash_refund_cents=500000, refund_account_id=self.account)
        before = export_backup_data(self.db)
        plan = self.returns.preview_purchase_return(self.batch, **args)
        self.assertEqual(plan["refund_limit_cents"], 500000)
        for value in [True, 0.5, 500001]:
            with self.assertRaises(ValidationError):
                self.returns.preview_purchase_return(self.batch, **dict(args, cash_refund_cents=value))
        self.assertEqual(export_backup_data(self.db), before)
        self.payments.record_supplier_payment(self.supplier, 1, self.day, account_id=self.account)
        changed = export_backup_data(self.db)
        with self.assertRaisesRegex(DataConflictError, "预览已变化"):
            self.returns.return_purchase(self.batch, **args, reason="退供", expected_preview=plan)
        self.assertEqual(export_backup_data(self.db), changed)
        plan = self.returns.preview_purchase_return(self.batch, **args)
        self.returns.return_purchase(self.batch, **args, reason="退供", expected_preview=plan)
        self.assertEqual(self._batch_remaining(self.batch), 5)
        self.assertEqual(inspect_database_startup(self.db).mode, StartupMode.NORMAL)

    def test_failed_purchase_submit_keeps_values_and_does_not_preview_a_cash_expense(self):
        calls = []

        def preview(data):
            return self.returns.preview_purchase_return(self.batch, quantity=data["quantity"],
                return_date=data["date"], cash_refund_cents=int(data["refund"] * 100),
                refund_account_id=data["account_id"])

        def save(data, plan):
            calls.append(data)
            if len(calls) == 1:
                raise DataConflictError("库存变化")

        dlg = ReturnDialog("采购退货", db_path=self.db, max_quantity=10, source_date=self.day,
                           preview_callback=preview, submit=save)
        self.assertNotIn("出库", dlg.return_summary.text())
        dlg.date_edit.setDate(QDate(2026, 12, 5))
        self.assertIn("早于入库", dlg.date_hint.text())
        dlg.date_edit.setDate(QDate(2026, 12, 6))
        self.assertNotIn("早于", dlg.date_hint.text())
        dlg.quantity_spin.setValue(5)
        dlg.refund_spin.setText("5,000")
        self.assertFalse(hasattr(dlg, "account_combo"))
        self.assertEqual(dlg.get_data()["account_id"], self.flow)
        dlg.reason_edit.setText("多台退供")
        ok = dlg.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Ok)
        with patch("src.ui.payment_flow.check_spending") as expense:
            ok.click()
            self.assertEqual(dlg.preview_label.text(), "库存变化")
            self.assertFalse(dlg.result())
            self.assertEqual(dlg.get_data(), calls[0])
            ok.click()
            ok.click()
            expense.assert_not_called()
        self.assertTrue(dlg.result())
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1]["quantity"], 5)

    def test_source_dates_are_visible_without_changing_backdating_rules(self):
        q = self.order.create_quote(batch_id=self.batch, customer_id=self.customer, quote_quantity=1,
                                    quote_date=self.day, quote_price_cents=120000)
        dlg = ShipmentDialog(quote=get_quote_detail(q,self.db), batches=list_batches(self.product,self.db),
                             db_path=self.db)
        dlg.allocation_rows[0][1].setValue(1)
        dlg.shipped_date_edit.setDate(QDate(2026, 12, 5))
        self.assertIn("早于", dlg.remaining_label.text())
        dlg.shipped_date_edit.setDate(QDate(2026, 12, 6))
        self.assertNotIn("早于", dlg.remaining_label.text())
        self.stock.ship_quote(q, shipped_date="2026-12-08")
        self.assertEqual(get_quote_detail(q,self.db)["shipped_date"], "2026-12-08")
        sale = ReturnDialog("销售退货", db_path=self.db, allow_restock=True, source_date="2026-12-08")
        sale.date_edit.setDate(QDate(2026, 12, 7))
        self.assertIn("早于出库", sale.date_hint.text())
