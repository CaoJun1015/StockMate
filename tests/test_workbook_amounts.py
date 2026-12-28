"""Round-trip the workbooks, including amounts outside numeric cell precision."""
from openpyxl import load_workbook

from test_pending_regressions import _Base
from src.models.queries import search_quotes
from src.utils.excel_export import export_finance_to_excel, export_quotes_to_excel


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

    def test_large_sale_and_receivable_match_in_both_exports(self):
        quote = self.quote(9007199254740993)
        self.stock.ship_quote(quote, shipped_date=self.day)
        ws = self.export(search_quotes(db_path=self.db))
        for key in ("K2", "L2", "P2", "L3"):
            self.assertEqual(ws[key].value, "90071992547409.93", key)
        self.assertEqual(ws["M2"].value, "90071992547309.93")
        self.assertEqual(ws["M3"].value, ws["M2"].value)
        self.assertEqual(ws["I2"].value, 100)
        book = self.book(export_finance_to_excel(self.root / "finance.xlsx", date_from=self.day,
                                                   date_to=self.day, db_path=self.db))
        self.assertEqual(book["经营总览"]["B3"].value, ws["P2"].value)
        self.assertEqual(book["客户往来"]["C2"].value, ws["P2"].value)
        self.assertEqual(book["利润明细"]["D2"].value, ws["M2"].value)

    def test_negative_estimate_and_total_keep_cents(self):
        row = dict(status="已报价", quote_price_cents=100, purchase_price_cents=9007199254740993,
                   quote_quantity=1, net_total_cents=100)
        ws = self.export([row])
        self.assertEqual(ws["I2"].value, "90071992547409.93")
        self.assertEqual(ws["M2"].value, "-90071992547408.93")
        self.assertEqual(ws["M4"].value, ws["M2"].value)
