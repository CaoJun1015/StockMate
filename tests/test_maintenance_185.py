"""1.18.5. All identities and business records are synthetic and disposable."""
import os
import sqlite3
import unittest
from unittest.mock import patch
from decimal import Decimal

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PyQt6.QtCore import QDate, Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QMessageBox, QTableWidget, QTableWidgetItem
from openpyxl import load_workbook

import test_daily_payments as daily
from src.models.finance_queries import list_counterparty_balances, get_finance_dashboard, list_finance_categories
from src.models.queries import list_batches, export_backup_data
from src.services.database_service import restore_database
from src.services.exceptions import ValidationError, DataConflictError
from src.services.funds import preview_funds
from src.services.party_service import CustomerService, SupplierService
from src.ui.dialogs import ShipmentDialog, StatementDialog, export_statement_to_excel, QuoteEditDialog
from src.ui.finance_dialogs import BatchDialog
from src.ui.finance_tab import FinanceTab
from src.ui.inputs import MoneyEdit
from src.ui.payment_flow import check_spending
from src.ui.quote_panel import QuotePanel
from src.ui.utils import refreshing_table
from src.utils.json_export import export_all_to_json
from src.utils.shipment_flow import inspect_sns


class Sample(unittest.TestCase):
    start, day = daily.DailyPayments.start, daily.DailyPayments.day
    batch, sale = daily.DailyPayments.batch, daily.DailyPayments.sale
    state, clean = daily.DailyPayments.state, daily.DailyPayments.clean

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        daily.DailyPayments.setUp(self)
        self.enterContext(patch.dict(os.environ, {"DIAOHUO_DATA_DIR":str(self.root)}))
        self.enterContext(patch("src.models.connection.get_database_path", return_value=self.db))
        self.enterContext(patch.object(QMessageBox,"warning",side_effect=AssertionError("unexpected warning")))
        self.enterContext(patch("src.ui.finance_dialogs.QSettings"))
        self.enterContext(patch("src.ui.finance_dialogs._restore_last_account"))

    def receipt(self, amount):
        return self.pay.receive_customer_payment(self.customer, amount, self.day, account_id=self.cash)

    def row(self, kind="customer"):
        return list_counterparty_balances(kind, self.db)[0]

    def purchase(self, price=120000, **kwargs):
        return dict(product_id=self.product, quantity=1, purchase_price_cents=price,
                    date=self.day, settlement_mode="paid", account_id=self.cash, **kwargs)

    def new_quote(self, batch):
        return dict(batch_id=batch, customer_id=self.customer, quote_price_cents=20001,
                    quote_quantity=1, quote_date=self.day)


class Balances(Sample):
    def test_settled_order_retains_advance(self):
        self.sale(1000000)
        self.receipt(1200000)
        r = self.row()
        self.assertEqual((r["open_cents"],r["advance_cents"],r["balance_cents"]), (0,200000,-200000))
        self.clean()

    def test_advance_without_orders(self):
        self.receipt(1)
        self.assertEqual(self.row()["status"], "预收")
        self.assertIsNone(self.row()["oldest_open_date"])

    def test_no_cross_customer_netting(self):
        self.sale(10000)
        other = CustomerService(self.db).create(name="客户甲")
        self.pay.receive_customer_payment(other, 10000, self.day, account_id=self.cash)
        r = get_finance_dashboard(db_path=self.db)
        self.assertEqual((r["receivable_cents"], r["customer_advance_cents"]), (10000,10000))
        self.assertEqual(len(list_counterparty_balances("customer",self.db)), 2)

    def test_no_cross_supplier_netting(self):
        self.batch()
        other = SupplierService(self.db).create(name="上游甲")
        self.pay.record_supplier_payment(other, 15000, self.day, account_id=self.cash)
        r = get_finance_dashboard(db_path=self.db)
        self.assertEqual((r["payable_cents"],r["supplier_advance_cents"]), (10000,15000))

    def test_zero_net_still_visible(self):
        first = self.sale(10000)
        self.receipt(10000)
        self.sale(10000)
        self.returns.return_sale(first,quantity=1,restock=False,return_date=self.day,reason="留存")
        r = self.row()
        self.assertEqual((r["open_cents"],r["advance_cents"],r["balance_cents"]), (10000,10000,0))
        self.assertEqual(r["status"], "应收及预收")
        self.clean()

    def test_release_less_cash_refund(self):
        q = self.sale(10000)
        self.receipt(12000)
        self.returns.return_sale(q,quantity=1,restock=False,return_date=self.day,reason="退款",
                                 cash_refund_cents=7000,refund_account_id=self.cash)
        self.assertEqual(self.row()["advance_cents"], 5000)
        self.clean()

    def test_purchase_return_retained(self):
        b = self.batch(paid=True)
        self.returns.return_purchase(b,quantity=1,return_date=self.day,reason="退款",
                                     cash_refund_cents=3000,refund_account_id=self.bank)
        r = self.row("supplier")
        self.assertEqual((r["advance_cents"], r["balance_cents"]), (7000,-7000))
        self.clean()

    def test_void_zero(self):
        r = self.receipt(1234)
        self.pay.void_payment(r.payment_id,reason="误记",reversal_date=self.day)
        self.assertFalse(list_counterparty_balances("customer", self.db))
        self.assertEqual(list_counterparty_balances("customer", self.db, include_settled=True)[0]["status"],"已结清")

    def test_preview_and_list(self):
        self.receipt(300)
        p = self.pay.preview_customer_payment(self.customer,100,self.day,account_id=self.cash)
        self.assertEqual((p.open_cents, p.advance_cents,p.balance_cents), (0,300,-300))

    def test_settled_toggle(self):
        tab = FinanceTab(db_path=self.db)
        tab._refresh_counterparties()
        self.assertEqual(tab.receivable_table.rowCount(),0)
        tab.include_settled.setChecked(True)
        self.assertEqual(tab.receivable_table.item(0,4).text(),"已结清")

    def test_statement_current_excludes_unshipped(self):
        self.receipt(100)
        self.orders.create_quote(**self.new_quote(self.batch()))
        dialog = StatementDialog()
        dialog.customer_combo.setCurrentIndex(dialog.customer_combo.findData(self.customer))
        dialog.date_from.setDate(QDate(2026,1,1))
        dialog.date_to.setDate(QDate(2026,12,31))
        dialog._query()
        self.assertIn("净往来 ¥-1",dialog.summary_label.text())
        self.assertIn("订单未结 ¥0",dialog.summary_label.text())
        self.assertEqual(dialog.statement_table.item(0,9).text(),"—")
        with patch("src.ui.dialogs.os.path.expanduser",return_value=str(self.root)):
            path = export_statement_to_excel(dialog._records,dialog._party,dialog._current,dialog._range)
        book = load_workbook(path)
        self.assertEqual(book.active["G3"].value,0)
        self.assertIn("净往来",book.active["A7"].value)
        book.close()


class Funds(Sample):
    def test_zero_no_prompt(self):
        with patch("src.ui.payment_flow.confirm_negative") as ask:
            check_spending(None,preview_funds(self.db,self.cash,-100000))
            ask.assert_not_called()

    def test_cancel_negative(self):
        with patch("src.ui.payment_flow.confirm_negative",return_value=False):
            self.assertIsNone(check_spending(None,preview_funds(self.db,self.cash,-100001)))

    def test_new_supplier_preview_readonly(self):
        before = self.state()
        f = self.stock.preview_receipt_funds(account_id=self.cash,purchase_price_cents=120000,
                                             quantity=1,supplier_name="新供应商")
        self.assertEqual(f.after_cents,-20000)
        self.assertEqual(before,self.state())

    def test_purchase_after_advance(self):
        self.pay.record_supplier_payment(self.supplier,21000,self.day,account_id=self.bank)
        f = self.stock.preview_receipt_funds(account_id=self.cash,purchase_price_cents=120000,
                                             quantity=1,supplier_id=self.supplier)
        self.assertEqual(f.amount_cents,99000)
        self.stock.receive_batch(**self.purchase(supplier_id=self.supplier),expected_funds=f)
        self.assertEqual(preview_funds(self.db,self.cash,0).before_cents,1000)
        self.clean()

    def test_supplierless_cash_rollback(self):
        before = self.state()
        f = preview_funds(self.db,self.cash,-120000)
        with self.assertRaises(ValidationError):
            self.stock.receive_batch(**self.purchase(),expected_funds=f)
        self.assertEqual(before,self.state())

    def test_purchase_replay_after_confirmation(self):
        f = preview_funds(self.db,self.cash,-120000)
        data = self.purchase(expected_funds=f,confirm_negative=True,request_key="purchase")
        bid = self.stock.receive_batch(**data)
        before = self.state()
        self.assertEqual(self.stock.receive_batch(**data),bid)
        self.assertEqual(before,self.state())
        self.assertIn('"negative_confirmed": true',before["audit_events"][-1]["after_json"])
        self.clean()

    def test_purchase_advance_stales(self):
        f = preview_funds(self.db,self.cash,-120000)
        self.pay.record_supplier_payment(self.supplier,1,self.day,account_id=self.bank)
        before = self.state()
        with self.assertRaises(DataConflictError):
            self.stock.receive_batch(**self.purchase(supplier_id=self.supplier),expected_funds=f,confirm_negative=True)
        self.assertEqual(before,self.state())

    def test_refund_negative_rollback(self):
        q = self.sale(200000)
        self.pay.receive_customer_payment(self.customer,200000,self.day,account_id=self.bank)
        f = preview_funds(self.db,self.cash,-200000)
        args = dict(quantity=1,restock=True,return_date=self.day,reason="退货",cash_refund_cents=200000,
                    refund_account_id=self.cash,expected_funds=f)
        before = self.state()
        with self.assertRaises(ValidationError):
            self.returns.return_sale(q,**args)
        self.assertEqual(before,self.state())
        self.returns.return_sale(q,**args,confirm_negative=True)
        self.clean()

    def test_transfer_negative_and_replay(self):
        args = dict(from_account_id=self.cash,to_account_id=self.bank,amount_cents=100001,
                    entry_date=self.day,operation_id="T",expected_funds=preview_funds(self.db,self.cash,-100001))
        with self.assertRaises(ValidationError):
            self.finance.transfer(**args)
        result = self.finance.transfer(**args,confirm_negative=True)
        before = self.state()
        self.assertEqual(result,self.finance.transfer(**args))
        self.assertEqual(before,self.state())
        self.clean()

    def test_expense_negative(self):
        category = list_finance_categories("expense",db_path=self.db)[0]["id"]
        args = dict(account_id=self.cash,amount_cents=100001,category_id=category,entry_date=self.day,
                    expected_funds=preview_funds(self.db,self.cash,-100001))
        with self.assertRaises(ValidationError):
            self.finance.record_expense(**args)
        self.finance.record_expense(**args,confirm_negative=True)
        self.assertEqual(preview_funds(self.db,self.cash,0).before_cents,-1)
        self.clean()

    def test_adjust_and_reconcile_stale(self):
        f = preview_funds(self.db,self.cash,100,actual=True)
        self.finance.adjust_account(account_id=self.cash,delta_cents=1,entry_date=self.day,
                                    reason="核对",expected_funds=preview_funds(self.db,self.cash,1))
        with self.assertRaises(DataConflictError):
            self.finance.reconcile_account(account_id=self.cash,actual_balance_cents=100,entry_date=self.day,
                                           reason="核对",expected_funds=f)
        self.clean()


class SerialNumbers(Sample):
    def serial(self, codes):
        return self.stock.receive_batch(**self.purchase(1000,sn_list=codes))

    def ship_dialog(self, n=1):
        return ShipmentDialog(quote={"quote_quantity":n},batches=list_batches(self.product,self.db),db_path=self.db)

    def test_delimiters_and_case(self):
        values, errors, _ = inspect_sns("SN-123，sn-123\tABC.123\nABC.124, ABC.125",5)
        self.assertFalse(errors)
        self.assertEqual(len(values),5)

    def test_bad_tokens_and_duplicates(self):
        _, errors, msg = inspect_sns("SN1234,SN1234,ABC,INVALID#",4)
        self.assertIn("重复 1",msg)
        self.assertIn("异常 2",msg)
        self.assertIn("SN1234",errors[0])

    def test_optional_or_complete(self):
        self.assertFalse(inspect_sns("",2,optional=True)[1])
        self.assertTrue(inspect_sns("SN0001",2,optional=True)[1])

    def test_receipt_bad_count_and_repeat(self):
        before = self.state()
        for text in ("SN1234","SN1234,SN1234"):
            data = self.purchase(500,sn_list=text)
            data["quantity"] = 2
            with self.assertRaises(ValidationError):
                self.stock.receive_batch(**data)
        self.assertEqual(before,self.state())

    def test_receipt_enter_does_not_submit(self):
        dialog = BatchDialog(db_path=self.db)
        dialog.quantity_spin.setValue(2)
        for code in ("SN0001","SN0002"):
            QTest.keyClicks(dialog.sn_edit,code)
            QTest.keyClick(dialog.sn_edit,Qt.Key.Key_Return)
        self.assertEqual(dialog.get_data()["sn_list"],"SN0001,SN0002")
        self.assertEqual(dialog.result(),0)
        self.assertIn("有效 2",dialog.sn_hint.text())

    def test_shipment_scans_across_batches(self):
        self.serial("SN0001")
        self.serial("SN0002")
        dialog = self.ship_dialog(2)
        for code in ("SN0001","SN0002"):
            QTest.keyClicks(dialog.scan_edit,code)
            QTest.keyClick(dialog.scan_edit,Qt.Key.Key_Return)
        self.assertEqual(len(dialog._allocations()),2)
        self.assertEqual(dialog.result(),0)
        dialog._validate_and_accept()
        self.assertTrue(dialog.result())

    def test_invalid_paste_retained_and_correctable(self):
        self.serial("SN0001")
        dialog = self.ship_dialog()
        raw = "SN0001\nSN0001"
        dialog.paste_edit.setPlainText(raw)
        dialog._consume_paste_input()
        self.assertEqual(dialog.paste_edit.toPlainText(),raw)
        self.assertFalse(dialog._allocations())
        dialog.paste_edit.setPlainText("SN0001")
        dialog._consume_paste_input()
        self.assertEqual(dialog._allocations()[0]["sn_list"],"SN0001")

    def test_manual_duplicate_not_silently_removed(self):
        self.serial("SN0001")
        dialog = self.ship_dialog()
        field = dialog.allocation_rows[0][2]
        field.setText("SN0001，SN0001")
        dialog._validate_and_accept()
        self.assertFalse(dialog.result())
        self.assertIn("重复",dialog.scan_summary.text())

    def test_different_batch_rejected(self):
        self.serial("SN0001")
        self.serial("SN0002")
        dialog = self.ship_dialog()
        dialog.allocation_rows[0][2].setText("SN0001")
        dialog._validate_and_accept()
        self.assertFalse(dialog.result())
        self.assertIn("不属于",dialog.scan_summary.text())

    def test_ship_return_resale(self):
        bid = self.serial("SN0001")
        q = self.orders.create_quote(**self.new_quote(bid))
        self.stock.ship_quote(q,shipped_date=self.day,sn_list="SN0001")
        self.assertFalse(self.ship_dialog()._consume_scans("SN0001"))
        self.returns.return_sale(q,quantity=1,restock=True,reason="退",return_date=self.day)
        self.assertTrue(self.ship_dialog()._consume_scans("SN0001"))
        q2 = self.orders.create_quote(**self.new_quote(bid))
        self.stock.ship_quote(q2,shipped_date=self.day,sn_list="SN0001")
        self.clean()

    def test_refund_only_not_released(self):
        bid = self.serial("SN0001")
        q = self.orders.create_quote(**self.new_quote(bid))
        self.stock.ship_quote(q,shipped_date=self.day,sn_list="SN0001")
        self.returns.return_sale(q,quantity=1,restock=False,reason="退",return_date=self.day)
        self.assertFalse(self.ship_dialog()._consume_scans("SN0001"))
        self.clean()


class Interaction(Sample):
    def panel(self):
        self.batch()
        panel = QuotePanel()
        panel.load_product(self.product,"样机","i5","","","","","")
        panel.batch_table.selectRow(0)
        panel.quote_price_spin.setText("300.01")
        panel.customer_combo.setCurrentIndex(panel.customer_combo.findData(self.customer))
        return panel

    def test_output_reuse(self):
        panel = self.panel()
        with patch.object(QApplication, "clipboard") as clipboard:
            panel.save_btn.click()
            panel.on_quote_and_copy()
            panel.on_quote_and_copy()
            self.assertEqual(clipboard.return_value.setText.call_count, 2)
            self.assertIn("报价: ¥300", clipboard.return_value.setText.call_args.args[0].splitlines())
        self.assertEqual(len(self.state()["quotes"]),1)
        self.assertEqual(self.state()["quotes"][0]["quote_price_cents"],30001)

    def test_copy_rounds_the_unit_and_extended_amount_independently(self):
        panel = self.panel()
        text = panel._format_quote_text({"series": "样机"}, Decimal("3699.50"), "", 2)
        self.assertEqual(text.splitlines()[1], "报价: ¥3,700 × 2 台，合计 ¥7,399")
        text = panel._format_quote_text({"series": "样机"}, Decimal("3699"), "", 2)
        self.assertEqual(text.splitlines()[1], "报价: ¥3,699 × 2 = ¥7,398")

    def test_new_like_and_changed(self):
        panel = self.panel()
        panel.on_quote_and_copy()
        panel._new_quote()
        panel.on_quote_and_copy()
        panel.quote_price_spin.setText("300.02")
        panel.on_quote_and_copy()
        self.assertEqual(len(self.state()["quotes"]),3)

    def test_output_failure_retry(self):
        panel = self.panel()
        with patch.object(QApplication, "clipboard", side_effect=OSError("clipboard unavailable")):
            panel.on_quote_and_copy()
        self.assertIn("输出失败",panel.quote_result.text())
        panel.on_quote_and_copy()
        self.assertEqual(len(self.state()["quotes"]),1)

    def test_lost_save_response_locked(self):
        panel = self.panel()
        original = panel.order_service.create_quote
        def lost(**kwargs):
            original(**kwargs)
            raise OSError("lost response")
        with patch.object(panel.order_service,"create_quote",side_effect=lost):
            panel.on_quote_and_copy()
            panel.on_quote_and_copy()
        self.assertFalse(panel.quote_copy_btn.isEnabled())
        self.assertEqual(len(self.state()["quotes"]),1)

    def test_new_customer_atomic_disk_full(self):
        args = self.new_quote(self.batch())
        args.update(customer_id=None,customer_name="张三")
        before = self.state()
        with patch("src.services.order_service.audit",side_effect=sqlite3.OperationalError("database or disk is full")):
            with self.assertRaises(sqlite3.OperationalError):
                self.orders.create_quote(**args)
        self.assertEqual(before,self.state())

    def test_ambiguous_customer(self):
        other = CustomerService(self.db).create(name="客户甲")
        args = self.new_quote(self.batch())
        args.update(customer_id=None,customer_name="客户甲")
        with self.assertRaises(ValidationError):
            self.orders.create_quote(**args)
        args["customer_id"] = other
        self.orders.create_quote(**args)
        self.assertEqual(self.state()["quotes"][0]["customer_id"],other)

    def test_edit_preserves_customer_and_cents(self):
        q = dict(self.new_quote(self.batch()),id=1)
        dialog = QuoteEditDialog(quote=q)
        self.assertEqual(dialog.get_data()["customer_id"], self.customer)
        self.assertEqual(dialog.get_data()["quote_price"], Decimal("200.01"))

    def test_decimal_strict(self):
        edit = MoneyEdit()
        for text in ("1.0001","3e5","1.111","NaN","-0.01",""):
            edit.setText(text)
            with self.assertRaises(ValueError):
                edit.value()
        edit.setText("0.01")
        self.assertEqual(edit.value(),Decimal("0.01"))

    def test_refresh_preserves_inputs(self):
        panel = self.panel()
        panel.tax_combo.setCurrentIndex(2)
        panel.quote_remark_edit.setText("留存")
        snapshot = panel._signature()
        panel.refresh()
        self.assertEqual(snapshot,panel._signature())

    def test_scroll_and_selection(self):
        table = QTableWidget(100,1)
        table.setSortingEnabled(True)
        with refreshing_table(table,0):
            for i in range(100):
                table.setItem(i,0,QTableWidgetItem(f"{i:03d}"))
        table.show()
        self.app.processEvents()
        table.selectRow(25)
        table.verticalScrollBar().setValue(21)
        selected = table.currentItem().text()
        with refreshing_table(table,0):
            table.setRowCount(0)
            table.setRowCount(100)
            for i in range(100):
                table.setItem(i,0,QTableWidgetItem(f"{99-i:03d}"))
        self.assertEqual(table.currentItem().text(),selected)
        self.assertEqual(table.verticalScrollBar().value(),21)
        table.hide()

    def test_page_retained(self):
        from src.ui.record_tab import RecordTab
        args = self.new_quote(self.batch())
        for _ in range(3):
            self.orders.create_quote(**args)
        tab = RecordTab(None)
        tab._page_size = 1
        tab.date_from.setDate(QDate(2026,1,1))
        tab.date_to.setDate(QDate(2026,12,31))
        tab.refresh_records()
        tab.refresh_records(page=1)
        tab.refresh_records()
        self.assertEqual(tab._page,1)
        self.assertEqual(tab._total_count,3)

    def test_backup_pair(self):
        self.sale(10000)
        self.receipt(10001)
        self.finance.transfer(from_account_id=self.bank,to_account_id=self.cash,
                              amount_cents=200,entry_date=self.day,operation_id="replay",
                              expected_funds=preview_funds(self.db,self.bank,-200))
        path = self.root / "copy.json"
        export_all_to_json(path,self.db)
        snapshot = self.state()
        self.assertEqual(len(snapshot),26)
        for source, fmt in ((path,"json"),(self.db,"sqlite")):
            target = self.root / fmt / "restored.db"
            restore_database(source,target,backup_format=fmt)
            self.assertEqual(export_backup_data(target),snapshot)
            self.assertEqual(list_counterparty_balances("customer",target)[0]["advance_cents"],1)

    def test_deferred_real_tabs(self):
        from src.main import MainWindow
        with patch("src.main.get_database_path", return_value=self.db):
            w = MainWindow(startup_message="测试")
        self.addCleanup(w.close)
        w.search_edit.setText("样机")
        QTest.qWait(160)
        w.product_tab.product_table.selectRow(0)
        self.batch()
        w.refresh_after_write()
        self.assertEqual(w.search_edit.text(),"样机")
        self.assertEqual(w.quote_panel.batch_table.rowCount(),1)
        self.assertTrue(w.finance_tab.refresh_pending)
        w.tabs.setCurrentWidget(w.finance_tab)
        self.assertFalse(w.finance_tab.refresh_pending)
        self.assertEqual(w.finance_tab.payable_table.rowCount(),1)
        w.tabs.setCurrentIndex(0)
        self.assertEqual(w.quote_panel.current_product_id,self.product)

    def test_no_recopy_after_cancelled(self):
        panel = self.panel()
        panel.on_quote_and_copy()
        self.orders.cancel_quote(self.state()["quotes"][0]["id"])
        panel.on_quote_and_copy()
        self.assertIn("不可用",panel.quote_result.text())
        self.assertEqual(len(self.state()["quotes"]),1)

    def test_stale_confirmation_never_writes(self):
        impact = preview_funds(self.db,self.cash,-120000)
        self.receipt(1)
        before = self.state()
        with self.assertRaises(DataConflictError):
            self.finance.transfer(from_account_id=self.cash,to_account_id=self.bank,amount_cents=120000,
                                  entry_date=self.day,expected_funds=impact,confirm_negative=True)
        self.assertEqual(before,self.state())

    def test_inbound_form_cancel_then_retry(self):
        data = []
        def save(row):
            data.append(row)
            return len(data) > 1
        dialog = BatchDialog(db_path=self.db,submit=save)
        dialog.price_spin.setText("1000.05")
        dialog.supplier_combo.setEditText("供应商")
        dialog._accept()
        self.assertFalse(dialog.result())
        self.assertTrue(dialog.buttons.isEnabled())
        dialog._accept()
        dialog._accept()
        self.assertTrue(dialog.result())
        self.assertEqual(len(data),2)
        self.assertEqual(data[0],data[1])

    def test_sale_return_scan_and_refund_preview(self):
        from src.ui.finance_dialogs import ReturnDialog
        from src.models.queries import list_shipment_allocations
        b = self.stock.receive_batch(**self.purchase(1000,sn_list="SERIAL1"))
        q = self.orders.create_quote(**self.new_quote(b))
        self.stock.ship_quote(q,shipped_date=self.day,sn_list="SERIAL1")
        self.receipt(20001)
        def preview(data):
            return self.returns.preview_sale_return(q,quantity=1,restock=True,
                refund_account_id=data["account_id"],cash_refund_cents=1001,restock_allocations=data["restock_allocations"])
        dialog = ReturnDialog("销售退货",db_path=self.db,allow_restock=True,
                              allocations=list_shipment_allocations(q,self.db),preview_callback=preview)
        dialog.reason_edit.setText("退一台")
        dialog.refund_spin.setText("10.01")
        flow = self.finance.prepare_business_ledger()
        self.assertEqual(dialog.get_data()["account_id"], flow)
        dialog.auto_sn_edit.setText("SERIAL1")
        QTest.keyClick(dialog.auto_sn_edit, Qt.Key.Key_Return)
        self.assertFalse(dialog.result())
        before = self.state()
        dialog._accept()
        self.assertTrue(dialog.result(),dialog.preview_label.text())
        self.assertEqual(dialog.funds_args["expected_funds"].amount_cents,1001)
        self.assertEqual(before,self.state())
