"""Round-trip the workbooks, including amounts outside numeric cell precision."""
from openpyxl import load_workbook
from unittest.mock import patch

from test_pending_regressions import _Base
from src.models.queries import search_quotes
from src.utils.excel_export import export_customer_statement, export_finance_to_excel, export_quotes_to_excel


class WorkbookAmounts(_Base):
    def book(self, path):
        book = load_workbook(path)
        self.addCleanup(book.close)
        return book

    def quote(self, cents, quantity=1):
        batch = self.stock.receive_batch(product_id=self.product, purchase_price_cents=10000,
            quantity=quantity, date=self.day, supplier_id=self.parties.create(name="上游"))
        return self.order.create_quote(batch_id=batch, customer_id=self.customer,
            quote_price_cents=cents, quote_quantity=quantity, quote_date=self.day)

    def export(self, rows):
        return self.book(export_quotes_to_excel(rows, self.root / "quotes.xlsx")).active

    def test_customer_copy_has_only_sales_and_no_embedded_internal_fields(self):
        from zipfile import ZipFile
        from src.models.queries import get_customer_statement

        q = self.quote(350001, 3)
        self.stock.ship_quote(q, shipped_date=self.day)
        self.payments.receive_customer_payment(self.customer, 700002, self.day, account_id=self.account)
        self.returns.return_sale(q, quantity=1, return_date=self.day, reason="退一台", restock=True)
        row, = get_customer_statement(self.customer, db_path=self.db)
        row.update(remark="PRIVATE_NOTE", batch_remark="PRIVATE_BATCH", supplier_name="PRIVATE_SUPPLIER",
                   note="PRIVATE_MODEL", series="=1+1", cpu="配置", sn_list="PRIVATE_SN")
        records = [dict(row, status=status, series="PRIVATE_DRAFT") for status in ("待确认", "已报价", "已取消")]
        path = self.root / "client.xlsx"
        export_customer_statement([*records, row], "客户甲 #1", "往来", "范围", path)
        with ZipFile(path) as archive:
            xml = b"".join(archive.read(name) for name in archive.namelist()).decode("utf-8")
            self.assertNotIn("PRIVATE_", xml)
        book = self.book(path)
        self.assertEqual(book.sheetnames, ["客户对账单"])
        sheet = book.active
        self.assertEqual(sheet.max_row, 6)
        self.assertEqual(sheet["C5"].data_type, "s")
        self.assertEqual(sheet["C5"].value, "=1+1")
        self.assertEqual(list(sheet.values)[4][4:], (3, 1, 2, 3500.01, 7000.02, 7000.02, 0))
        self.assertEqual(list(sheet.values)[5][8:], (7000.02, 7000.02, 0))
        for key in ("H5", "I5", "J5", "K5", "I6", "K6"):
            self.assertEqual(sheet[key].number_format, "#,##0")
        self.assertEqual(sheet["G5"].number_format, "General")
        for text in ("进价", "成本", "毛利", "备注", "供应商"):
            self.assertNotIn(text, str(list(sheet.values)))

    def test_customer_copy_large_amounts_and_unverified_source(self):
        cents = 9007199254740993
        row = dict(id=1, status="已出库", series="机型", cpu="", quote_date=self.day, quote_quantity=1,
                   returned_quantity=0, net_total_cents=cents, quote_price_cents=cents,
                   received_amount_cents=0, actual_sales_cents=cents)
        path = self.root / "large.xlsx"
        with self.assertRaises(ValueError):
            export_customer_statement([dict(row, actual_sales_cents=None)], "客户", "", "", path)
        self.assertFalse(path.exists())
        export_customer_statement([row], "客户", "", "", path)
        sheet = self.book(path).active
        self.assertEqual((sheet["I5"].value, sheet["K6"].value), ("90071992547409.93",) * 2)

    def test_pending_only_for_an_unsettled_sale(self):
        quote = self.quote(30001, 2)
        def snapshot():
            return search_quotes(db_path=self.db)[0]

        draft = snapshot()
        self.stock.ship_quote(quote, shipped_date=self.day)
        shipped = snapshot()
        self.payments.receive_customer_payment(self.customer, 30001, self.day, account_id=self.account)
        partial = snapshot()
        self.returns.return_sale(quote, quantity=1, return_date=self.day, restock=True,
                                 reason="退一台", cash_refund_cents=0, operation_id="return-one")
        settled = snapshot()
        rows = [draft, dict(draft, status="已报价"), dict(draft, status="已取消"), shipped, partial, settled,
                dict(settled, status="已全退", net_total_cents=0, received_amount_cents=0),
                dict(shipped, net_total_cents=0, actual_sales_cents=0),
                dict(shipped, actual_sales_cents=None)]
        ws = self.export(rows)
        self.assertEqual([ws[f"P{i}"].value for i in range(2, 11)],
                         ["不适用"] * 3 + [600.02, 300.01, "已结清", "不适用", "不适用", "待核对"])
        self.assertEqual(ws["P6"].data_type, "n")
        for key in ("I2", "K2", "L5", "M5", "O6", "P6", "L11"):
            self.assertEqual(ws[key].number_format, "#,##0", key)
        self.assertEqual(ws["P2"].number_format, "General")

    def test_large_sale_and_receivable_match_in_both_exports(self):
        quote = self.quote(9007199254740993)
        self.stock.ship_quote(quote, shipped_date=self.day)
        rows = search_quotes(db_path=self.db)
        ws = self.export(rows)
        for key in ("K2", "L2", "P2", "L3"):
            self.assertEqual(ws[key].value, "90071992547409.93", key)
        self.assertIn('"90,071,992,547,410"', ws["K2"].number_format)
        self.assertEqual(ws["M2"].value, "90071992547309.93")
        self.assertEqual(ws["M3"].value, ws["M2"].value)
        self.assertEqual(ws["I2"].value, 100)
        book = self.book(export_finance_to_excel(self.root / "finance.xlsx", date_from=self.day,
                                                   date_to=self.day, db_path=self.db))
        self.assertEqual(book["经营总览"]["B3"].value, ws["P2"].value)
        self.assertEqual(book["客户往来"]["C2"].value, ws["P2"].value)
        self.assertEqual(book["利润明细"]["D2"].value, ws["M2"].value)
        from src.ui.dialogs import export_statement_to_excel
        with patch("src.ui.dialogs.os.path.expanduser", return_value=str(self.root)):
            statement = self.book(export_statement_to_excel(rows, "客户 #1")).active
        self.assertEqual(statement["E2"].number_format, "#,##0")
        for key in ("F2", "G2", "K2", "G3", "K3"):
            self.assertEqual(statement[key].number_format, ws["K2"].number_format)
            self.assertEqual(statement[key].value, ws["K2"].value, key)

    def test_negative_estimate_and_total_keep_cents(self):
        row = dict(status="已报价", quote_price_cents=100, purchase_price_cents=9007199254740993,
                   quote_quantity=1, net_total_cents=100)
        ws = self.export([row])
        self.assertEqual(ws["I2"].value, "90071992547409.93")
        self.assertEqual(ws["M2"].value, "-90071992547408.93")
        self.assertEqual(ws["M4"].value, ws["M2"].value)

    def test_payment_during_finance_export_is_visible_only_on_next_snapshot(self):
        from src.models import finance_queries
        self.stock.ship_quote(self.quote(30001), shipped_date=self.day)
        original = finance_queries.get_finance_dashboard

        def receive_after_totals(*args, **kwargs):
            result = original(*args, **kwargs)
            self.payments.receive_customer_payment(self.customer, 20101, self.day, account_id=self.account)
            return result

        def export(name):
            return self.book(export_finance_to_excel(self.root / name, date_from=self.day,
                                                       date_to=self.day, db_path=self.db))

        with patch.object(finance_queries, "get_finance_dashboard", side_effect=receive_after_totals) as first:
            before = export("before.xlsx")
            first.assert_called_once()
        after = export("after.xlsx")
        for book, balance, due, receipts in ((before, 100000, 300.01, 0), (after, 100201.01, 99, 1)):
            self.assertEqual(book["经营总览"]["B2"].value, balance)
            self.assertEqual(book["资金账户"]["B2"].value, balance)
            self.assertEqual(book["经营总览"]["B3"].value, due)
            self.assertEqual(book["客户往来"]["C2"].value, due)
            for name, key in (("经营总览", "B3"), ("资金账户", "B2"), ("客户往来", "C2"), ("利润明细", "D2")):
                self.assertEqual(book[name][key].number_format, "#,##0")
            for sheet in ("账户流水", "审计摘要"):
                self.assertEqual(sum(row[2] == "customer_receipt" for row in book[sheet].values), receipts)

    def test_statement_never_exports_a_previous_customer_or_expired_amount(self):
        from PyQt6.QtCore import QDate, QSettings
        from PyQt6.QtWidgets import QApplication, QMessageBox
        from src.services.party_service import CustomerService
        from src.ui.dialogs import StatementDialog

        self.app = QApplication.instance() or QApplication([])
        self.stock.ship_quote(self.quote(30001), shipped_date=self.day)
        other = CustomerService(self.db).create(name="客户乙")
        self.enterContext(patch("src.models.connection.get_database_path", return_value=self.db))
        settings = QSettings(str(self.root / "tables.ini"), QSettings.Format.IniFormat)
        self.enterContext(patch("src.ui.tables.QSettings", return_value=settings))
        self.enterContext(patch.object(QMessageBox, "warning"))
        self.enterContext(patch.object(QMessageBox, "information"))
        save = self.enterContext(patch("src.ui.dialogs.export_statement_to_excel"))
        dlg = StatementDialog()
        self.addCleanup(dlg.close)
        dlg.show()
        self.app.processEvents()
        select = dlg.customer_combo
        select.setCurrentIndex(select.findData(self.customer))
        dlg.date_from.setDate(QDate(2026, 12, 1))
        dlg.date_to.setDate(QDate(2026, 12, 31))
        dlg.query_btn.click()
        self.assertEqual(dlg.statement_table.rowCount(), 1)
        self.assertTrue(dlg.export_btn.isEnabled())
        self.assertTrue(dlg.customer_export_btn.isEnabled())
        select.setCurrentIndex(select.findData(other))
        self.assertEqual(dlg.statement_table.rowCount(), 0)
        self.assertFalse(dlg.export_btn.isEnabled())
        self.assertFalse(dlg.customer_export_btn.isEnabled())
        self.assertNotIn("¥300", dlg.summary_label.text())
        select.setCurrentIndex(select.findData(self.customer))
        dlg._export_excel()
        save.assert_not_called()
        dlg.query_btn.click()
        dlg.date_from.setDate(QDate(2026, 12, 2))
        self.assertFalse(dlg.export_btn.isEnabled())
        dlg.query_btn.click()
        select.setEditText("客户未确定")
        self.assertFalse(dlg.export_btn.isEnabled())
        dlg.query_btn.click()
        self.assertFalse(dlg.export_btn.isEnabled())
        select.setCurrentIndex(select.findData(other))
        dlg.query_btn.click()
        dlg.export_btn.click()
        save.assert_called_once()
        self.assertEqual(save.call_args.args[:2], ([], f"客户乙 #{other}"))
        select.setCurrentIndex(select.findData(self.customer))
        dlg.query_btn.click()
        self.payments.receive_customer_payment(self.customer, 20101, self.day, account_id=self.account)
        dlg.export_btn.click()
        self.assertEqual(save.call_count, 1)
        self.assertFalse(dlg.export_btn.isEnabled())
        dlg.query_btn.click()
        dlg.export_btn.click()
        self.assertEqual(save.call_args.args[0][0]["received_amount_cents"], 20101)
