"""AC-B01 to AC-B06. Only disposable synthetic databases, never user data."""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from openpyxl import load_workbook
from PyQt6.QtCore import QDate
from PyQt6.QtWidgets import QApplication, QDialog, QPushButton, QTextEdit

from src.models.connection import transaction
from src.models.daily_queries import linked_entries
from src.models.migrations import migrate_database
from src.models.queries import export_backup_data, get_payment_detail
from src.services.daily_service import load_day
from src.services.database_service import restore_database
from src.services.exceptions import DataConflictError, ValidationError
from src.services.finance_service import FinanceService
from src.services.inventory_service import InventoryService
from src.services.ledger_posting_service import LedgerPostingService
from src.services.order_service import OrderService
from src.services.party_service import CustomerService, SupplierService
from src.services.payment_service import PaymentService, PreviewChanged
from src.services.product_service import ProductService
from src.services.reconciliation_service import ReconciliationService
from src.services.return_service import ReturnService
from src.ui.daily_flow import DailyFlow, export_day
from src.ui.payment_flow import PaymentDialog, parse_amount, receipt_text, show_receipt
from src.utils.json_export import export_all_to_json
from src.utils.shipment_flow import check_draft, generate_shipment_receipt


class DailyPayments(unittest.TestCase):
    start = "2026-11-01"
    day = "2026-12-11"

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        folder = tempfile.TemporaryDirectory(dir=".")
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.db = self.root / "sample.db"
        migrate_database(self.db)
        self.finance = FinanceService(self.db)
        self.cash, self.bank = self.finance.initialize_finance(self.start, [
            dict(name="现金", opening_balance_cents=100000),
            dict(name="银行", opening_balance_cents=10000000)])
        self.supplier = SupplierService(self.db).create(name="上游甲")
        self.customer = CustomerService(self.db).create(name="客户甲")
        self.product = ProductService(self.db).create(series="样机")
        self.pay = PaymentService(self.db)
        self.stock = InventoryService(self.db)
        self.returns = ReturnService(self.db)
        self.orders = OrderService(self.db)

    def batch(self, price=10000, quantity=1, day=None, paid=False):
        return self.stock.receive_batch(product_id=self.product, purchase_price_cents=price,
            quantity=quantity, supplier_id=self.supplier, date=day or self.start,
            settlement_mode="paid" if paid else "credit", account_id=self.bank if paid else None)

    def sale(self, price, cost=10000, day=None):
        batch = self.batch(cost)
        quote = self.orders.create_quote(batch_id=batch, customer_id=self.customer,
            quote_price_cents=price, quote_quantity=1, quote_date=self.start)
        self.stock.ship_quote(quote, shipped_date=day or self.day)
        return quote

    def state(self):
        return export_backup_data(self.db)

    def clean(self):
        report = ReconciliationService(self.db).run()
        self.assertTrue(report.is_clean, report.format_text())

    def daily_sample(self):
        first = self.batch(80000, 2)
        second = self.batch(90000, 2, self.day)
        quote = self.orders.create_quote(batch_id=first, customer_id=self.customer,
            quote_price_cents=120000, quote_quantity=2, quote_date=self.day)
        self.stock.ship_quote(quote, shipped_date=self.day,
            allocations=[dict(batch_id=first, quantity=1), dict(batch_id=second, quantity=1)])
        self.returns.return_purchase(first, quantity=1, return_date=self.day, reason="退一台")
        for amount in [800000] * 7 + [691000]:
            self.pay.record_supplier_payment(self.supplier, amount, self.day, account_id=self.bank)
        for amount in [1000000, 1075000]:
            self.pay.receive_customer_payment(self.customer, amount, self.day, account_id=self.cash)
        # Set known UTC fixture timestamps either side of the local midnight.
        def utc(stamp):
            return datetime.fromisoformat(stamp).astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        with transaction(self.db) as conn:
            conn.execute("UPDATE ledger_entries SET created_at=? WHERE entry_date=?",
                         (utc("2026-12-11 23:59:59"), self.day))
            conn.execute("UPDATE ledger_entries SET created_at=? WHERE id=(SELECT MAX(id) FROM ledger_entries)",
                         (utc("2026-12-12 00:00:00"),))

    def test_day_snapshot_across_pages_midnight_and_export(self):
        self.daily_sample()
        self.clean()
        report = load_day(self.db, self.day)
        self.assertEqual(len(report.records), 13)
        self.assertEqual(report.breakdown["customer_receipt"]["net"], 2075000)
        self.assertEqual(report.breakdown["supplier_payment"]["net"], 6291000)
        self.assertEqual(report.totals["毛利"], 70000)
        self.assertEqual(len(report.filter("customer_receipt").records), 2)
        self.assertEqual(len(report.filter("supplier_payment").records), 8)
        late = report.records[0]
        self.assertTrue(late["late"])
        self.assertEqual(late["recorded"], "2026-12-12 00:00:00")
        actual = load_day(self.db, self.day, by_recorded=True)
        self.assertEqual(len([r for r in actual.records if r["entry_date"] == self.day]), 12)
        dialog = DailyFlow(db_path=self.db)
        dialog.page_size = 7
        dialog.day.setDate(QDate(2026, 12, 11))
        dialog.reload()
        self.assertEqual(dialog.table.rowCount(), 7)
        dialog.next.click()
        self.assertEqual(dialog.table.rowCount(), 6)
        dialog.previous.click()
        dialog.table.selectRow(0)
        dialog.locate()
        self.assertEqual(dialog.selected()["id"], late["id"])
        self.assertEqual(dialog.report.day, "2026-12-12")
        path = self.root / "daily.xlsx"
        export_day(report, path)
        book = load_workbook(path)
        self.assertEqual(book.worksheets[1].max_row, 14)
        self.assertEqual({r[0] for r in list(book.worksheets[1].values)[1:]}, {r["id"] for r in report.records})
        self.assertIn(62910, [r[4] for r in list(book.active.values)[4:]])
        book.close()
        dialog.close()

    def test_unknown_recording_time_and_readonly(self):
        self.batch(day=self.day)
        with transaction(self.db) as conn:
            conn.execute("UPDATE ledger_entries SET created_at='unverified' WHERE entry_date=?", (self.day,))
        report = load_day(self.db, self.day, readonly=True)
        self.assertEqual(report.unknown_count, 1)
        self.assertIsNone(report.records[0]["recorded"])
        self.assertFalse(report.breakdown or report.totals)
        self.assertEqual(load_day(self.db, self.day, by_recorded=True).unknown_count, 1)
        with self.assertRaises(PermissionError):
            export_day(report, self.root / "blocked.xlsx")
        self.assertIn("无完整账本", load_day(self.db, "2026-10-01").note)

    def test_paid_batch_has_two_separate_linked_documents(self):
        self.batch(day=self.day, paid=True)
        a, b = load_day(self.db, self.day).records
        for left, right in ((a, b), (b, a)):
            self.assertEqual([x["id"] for x in linked_entries(self.db, left["id"])], [right["id"]])

    def test_cross_month_void_and_return_without_cash(self):
        quote = self.sale(1000000, 800000, "2026-11-28")
        receipt = self.pay.receive_customer_payment(self.customer, 1000000, self.day, account_id=self.cash)
        self.pay.void_payment(receipt.payment_id, "误收", reversal_date="2026-12-12")
        self.returns.return_sale(quote, quantity=1, restock=True, return_date="2026-12-13", reason="退货")
        self.assertEqual(load_day(self.db, "2026-11-28").totals, {"净销售": 1000000, "毛利": 200000, "客户净收款": 0})
        self.assertEqual(load_day(self.db, self.day).totals, {"净销售": 0, "毛利": 0, "客户净收款": 1000000})
        void = load_day(self.db, "2026-12-12")
        self.assertEqual(void.breakdown["customer_receipt"]["net"], -1000000)
        returned = load_day(self.db, "2026-12-13")
        self.assertEqual(returned.totals, {"净销售": -1000000, "毛利": -200000, "客户净收款": 0})
        self.assertEqual(returned.breakdown["sales_return"]["restocked"], 1)
        self.clean()

    def test_customer_preview_replay_and_original_after_return(self):
        first, last = self.sale(300000), self.sale(600000)
        before = self.state()
        small = self.pay.preview_customer_payment(self.customer, 200000, self.day, account_id=self.cash, quote_id=last)
        self.assertEqual([(x.target_id, x.amount_cents) for x in small.rows], [(first, 200000), (last, 0)])
        args = dict(customer_id=self.customer, amount_cents=1000000, pay_date=self.day, account_id=self.cash)
        preview = self.pay.preview_customer_payment(**args, quote_id=last)
        self.assertEqual(before, self.state())
        self.assertEqual([r.amount_cents for r in preview.rows], [300000, 600000])
        self.assertEqual(preview.unapplied_cents, 100000)
        args.update(request_key="customer", expected_preview=preview)
        receipt = self.pay.receive_customer_payment(**args)
        self.returns.return_sale(first, quantity=1, restock=False, return_date=self.day, reason="退货",
                                 refund_account_id=self.cash, cash_refund_cents=200000)
        before = self.state()
        self.assertEqual(receipt, self.pay.receive_customer_payment(**args))
        with self.assertRaises(DataConflictError):
            self.pay.receive_customer_payment(**dict(args, amount_cents=1234))
        detail = self.pay.payment_detail(receipt.payment_id)
        self.assertEqual([a["amount_cents"] for a in detail["original"]["allocations"]], [300000, 600000])
        self.assertEqual(detail["current"], {last: 600000})
        self.assertEqual(detail["available_cents"], 200000)
        self.assertIn("现金退款", receipt_text(detail))
        self.assertEqual(self.state(), before)
        self.clean()
        document = self.root / "backup.json"
        export_all_to_json(document, self.db)
        for source, fmt in ((document, "json"), (self.db, "sqlite")):
            target = self.root / fmt / "restored.db"
            restore_database(source, target, backup_format=fmt)
            self.assertEqual(detail, PaymentService(target).payment_detail(receipt.payment_id))

    def test_supplier_same_name_and_cent_precision(self):
        other = SupplierService(self.db).create(name="上游甲")
        one, two = self.batch(10001), self.batch(20002)
        args = dict(supplier_id=self.supplier, amount_cents=31004, pay_date=self.day, account_id=self.cash)
        p = self.pay.preview_supplier_payment(**args)
        self.assertEqual([(r.target_id, r.amount_cents) for r in p.rows], [(one, 10001), (two, 20002)])
        self.assertEqual(p.unapplied_cents, 1001)
        number = self.pay.record_supplier_payment(**args, expected_preview=p)
        self.assertEqual(self.pay.payment_detail(number)["available_cents"], 1001)
        self.assertEqual(self.pay.preview_supplier_payment(other, 1, self.day, account_id=self.cash).balance_cents, 0)
        self.clean()

    def test_amount_and_stale_preview(self):
        for bad in ("", "0", "-1", "1.005", "1e2", "1000000000", "nan", "0.000"):
            with self.assertRaises(ValidationError):
                parse_amount(bad)
        self.assertEqual([parse_amount(x) for x in ("0.01", "12.3", "10000")], [1, 1230, 1000000])
        quote = self.sale(50000)
        args = dict(customer_id=self.customer, amount_cents=5000, pay_date=self.day, account_id=self.cash)
        p = self.pay.preview_customer_payment(**args)
        self.returns.return_sale(quote, quantity=1, restock=True, return_date=self.day, reason="退货")
        before = self.state()
        with self.assertRaises(PreviewChanged):
            self.pay.receive_customer_payment(**args, expected_preview=p, request_key="stale")
        self.assertEqual(before, self.state())

    def test_overdraft_cancel_accept_stale_and_retry(self):
        args = dict(supplier_id=self.supplier, amount_cents=100001, pay_date=self.day, account_id=self.cash)
        old = self.pay.preview_supplier_payment(**args)
        self.assertEqual(old.funds.after_cents, -1)
        before = self.state()
        with self.assertRaises(ValidationError):
            self.pay.record_supplier_payment(**args, expected_preview=old)
        self.assertEqual(before, self.state())
        self.pay.receive_customer_payment(self.customer, 10, self.day, account_id=self.cash)
        with self.assertRaises(PreviewChanged):
            self.pay.record_supplier_payment(**args, expected_preview=old, confirm_negative=True)
        now = self.pay.preview_supplier_payment(**args)
        self.assertEqual(now.funds.after_cents, 9)
        number = self.pay.record_supplier_payment(**args, expected_preview=now, request_key="pay")
        self.assertEqual(number, self.pay.record_supplier_payment(**args, expected_preview=old, request_key="pay"))
        self.clean()

    def test_correction_original_account_and_changing_accounts(self):
        original = self.pay.record_supplier_payment(self.supplier, 100000, self.day, account_id=self.cash)
        self.assertEqual(get_payment_detail(original, self.db)["account_id"], self.cash)
        same = self.pay.preview_correction(original, 120000, self.day, account_id=self.cash)
        self.assertEqual((same.before_cents, same.restored_cents, same.after_cents), (0, 100000, -20000))
        with self.assertRaises(ValidationError):
            self.pay.correct_payment(original, amount_cents=120000, pay_date=self.day, reason="更正",
                                     remark="", expected_funds=same)
        other = self.pay.preview_correction(original, 120000, self.day, account_id=self.bank)
        self.assertEqual(other.after_cents, 9880000)
        new = self.pay.correct_payment(original, amount_cents=120000, pay_date=self.day,
            account_id=self.bank, reason="更正", remark="", expected_funds=other)
        self.assertEqual(self.pay.payment_detail(original)["replacement_id"], new)
        self.assertEqual(self.pay.payment_detail(new)["original"]["funds"]["after_cents"], other.after_cents)
        self.clean()

    def test_negative_dialog_and_duplicate_click(self):
        dialog = PaymentDialog(None, self.pay, customer=False, owner_id=self.supplier)
        dialog.account.setCurrentIndex(dialog.account.findData(self.cash))
        dialog.day.setDate(QDate(2026, 12, 11))
        dialog.amount.setText("1000.00")
        dialog.calculate()
        self.assertEqual(dialog.preview.funds.after_cents, 0)
        dialog.amount.setText("1000.01")
        self.assertFalse(dialog.submit.isEnabled())
        dialog.calculate()
        state = self.state()
        with patch("src.ui.payment_flow.confirm_negative", return_value=False):
            dialog.commit()
        self.assertEqual(state, self.state())
        with patch("src.ui.payment_flow.confirm_negative", return_value=True), patch("src.ui.payment_flow._remember_account"):
            dialog.commit()
            dialog.commit()
        self.assertEqual(len(self.state()["payments"]), 1)
        self.assertTrue(self.pay.payment_detail(dialog.saved_id)["original"]["negative_confirmed"])
        self.clean()

    def test_receipt_missing_evidence_and_no_open_items(self):
        p = self.pay.preview_customer_payment(self.customer, 1, self.day, account_id=self.cash)
        self.assertEqual(p.unapplied_cents, 1)
        self.assertFalse(p.rows)
        receipt = self.pay.receive_customer_payment(self.customer, 1, self.day, account_id=self.cash, expected_preview=p)
        with transaction(self.db) as conn:
            conn.execute("UPDATE audit_events SET after_json='{}' WHERE action='receive' AND entity_type='payments'")
        self.assertIn("原分配明细不可核实", receipt_text(self.pay.payment_detail(receipt.payment_id)))

    def test_draft_validates_all_and_does_not_ship(self):
        batch = self.batch()
        quote = self.orders.create_quote(batch_id=batch, customer_id=self.customer, quote_price_cents=20000,
                                         quote_quantity=1, quote_date=self.day)
        before = self.state()
        for raw, count in (("SN123456,SN123456", 2), ("SN123456,?", 1), ("SN123456", 2)):
            self.assertTrue(check_draft(raw, count)[1])
        values, errors, _ = check_draft("SN123456", 1)
        self.assertFalse(errors)
        self.assertIn("尚未扣减库存或记账", generate_shipment_receipt({"quote_quantity": 1}, values))
        self.assertEqual(before, self.state())
        self.stock.ship_quote(quote, shipped_date=self.day)
        after = self.state()
        for table in ("inventory_movements", "ledger_entries", "shipment_snapshots"):
            self.assertEqual(len(after[table]), len(before[table]) + 1)
        self.clean()

    def test_full_day_over_a_thousand_and_filtered_export(self):
        with transaction(self.db) as conn:
            for index in range(1001):
                LedgerPostingService.post(conn, entry_date=self.day, event_type="account_transfer",
                    source_type="manual", source_id=index, idempotency_key=f"sample:{index}",
                    lines=[dict(account_id=self.bank, debit_cents=1), dict(account_id=self.cash, credit_cents=1)])
        self.batch(day=self.day)
        all_rows = load_day(self.db, self.day)
        self.assertEqual(len(all_rows.records), 1002)
        filtered = all_rows.filter("account_transfer")
        self.assertEqual(filtered.breakdown["account_transfer"]["net"], 1001)
        path = self.root / "transfers.xlsx"
        export_day(filtered, path)
        book = load_workbook(path, read_only=True)
        try:
            self.assertEqual(book.worksheets[1].max_row, 1002)
            self.assertEqual(book.worksheets[1]["F1002"].value, 0.01)
            self.assertEqual(book.active["E5"].value, 10.01)
            self.assertEqual(book.worksheets[1]["F1002"].number_format, "#,##0")
            self.assertEqual(book.active["E5"].number_format, "#,##0")
            self.assertEqual(book.active["B3"].number_format, "#,##0")
        finally:
            book.close()
        self.clean()

    def test_lost_response_and_receipt_reload_never_repost(self):
        self.sale(30000)
        focus = self.sale(60000)
        dialog = PaymentDialog(None, self.pay, customer=True, owner_id=self.customer, quote_id=focus)
        dialog.day.setDate(QDate(2026, 12, 11))
        dialog.account.setCurrentIndex(dialog.account.findData(self.cash))
        dialog.amount.setText("200")
        dialog.calculate()
        self.assertEqual(dialog.preview.rows[1].amount_cents, 0)
        write = self.pay.receive_customer_payment
        keys = []

        def interrupted(*args, **kwargs):
            keys.append(kwargs["request_key"])
            result = write(*args, **kwargs)
            if len(keys) == 1:
                raise OSError("lost response")
            return result

        with patch.object(self.pay, "receive_customer_payment", side_effect=interrupted), \
                patch("src.ui.document_submission.QMessageBox") as box, patch("src.ui.payment_flow._remember_account"):
            box.return_value.clickedButton.return_value = box.return_value.addButton.return_value
            dialog.commit()
        self.assertEqual(keys, [dialog.request_key, dialog.request_key])
        state = self.state()
        self.assertEqual(len(state["payments"]), 1)
        detail = self.pay.payment_detail(dialog.saved_id)
        self.assertIn(f"入口报价 #{focus}", receipt_text(detail))

        def inspect(window):
            text = window.findChild(QTextEdit)
            self.assertIn("详情加载失败", text.toPlainText())
            next(b for b in window.findChildren(QPushButton) if b.text() == "重新加载详情").click()
            self.assertIn("提交时分配", text.toPlainText())

        with patch.object(self.pay, "payment_detail", side_effect=[OSError("timeout"), detail]), \
                patch.object(QDialog, "exec", inspect):
            show_receipt(None, self.pay, dialog.saved_id, saved=True)
        self.assertEqual(state, self.state())

    def test_confirmed_negative_correction_and_reversal_with_retry(self):
        args = dict(supplier_id=self.supplier, amount_cents=70000, pay_date=self.day,
                    account_id=self.cash, request_key="first")
        payment = self.pay.record_supplier_payment(**args)
        expected = self.pay.preview_correction(payment, 110001, self.day, account_id=self.cash)
        new = self.pay.correct_payment(payment, amount_cents=110001, pay_date=self.day,
            reason="少计", remark="", expected_funds=expected, confirm_negative=True)
        before = self.state()
        self.assertEqual(self.pay.record_supplier_payment(**args), payment)
        self.assertEqual(before, self.state())
        self.assertIn("已冲销", receipt_text(self.pay.payment_detail(payment)))
        detail = self.pay.payment_detail(new)
        self.assertTrue(detail["original"]["negative_confirmed"])
        self.assertEqual(detail["original"]["funds"]["after_cents"], -10001)
        self.assertEqual(self.pay.preview_supplier_payment(self.supplier, 1, self.day,
                         account_id=self.cash).funds.before_cents, -10001)
        self.assertEqual(load_day(self.db, self.day).breakdown["supplier_payment"]["net"], 110001)
        self.clean()

    def test_advance_used_later_and_cross_day_adjustment(self):
        receipt = self.pay.receive_customer_payment(self.customer, 20001, self.day, account_id=self.cash)
        quote = self.sale(15000)
        detail = self.pay.payment_detail(receipt.payment_id)
        self.assertEqual(detail["original"]["allocations"], [])
        self.assertEqual(detail["current"], {quote: 15000})
        self.assertEqual(detail["available_cents"], 5001)
        entry = self.finance.adjust_account(account_id=self.bank, delta_cents=-99, entry_date=self.day, reason="调整")
        self.finance.void_entry(entry, entry_date="2026-12-12", reason="撤回")
        self.assertEqual(load_day(self.db, self.day).breakdown["funds_adjustment"]["net"], -99)
        self.assertEqual(load_day(self.db, "2026-12-12").breakdown["funds_adjustment"]["net"], 99)
        self.clean()
