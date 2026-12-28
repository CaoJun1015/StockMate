"""The internal statement uses posted returns and costs, including multi-batch orders."""
from unittest.mock import patch

from openpyxl import load_workbook

from src.models.queries import get_customer_statement, list_shipment_allocations
from src.ui.dialogs import export_statement_to_excel
from test_pending_regressions import _Base


class StatementCosts(_Base):
    def sale(self, restock=True):
        supplier = self.parties.create(name="上游")
        a, b = [self.stock.receive_batch(product_id=self.product, supplier_id=supplier,
                purchase_price_cents=price, quantity=qty, date=self.day)
                for price, qty in [(300000, 2), (310000, 1)]]
        quote = self.order.create_quote(batch_id=b, customer_id=self.customer,
            quote_price_cents=350000, quote_quantity=3, quote_date=self.day)
        self.stock.ship_quote(quote, shipped_date=self.day, allocations=[
            dict(batch_id=a, quantity=2), dict(batch_id=b, quantity=1)])
        allocation = next(row for row in list_shipment_allocations(quote, self.db) if row["batch_id"] == b)
        self.returns.return_sale(quote, quantity=1, return_date=self.day, restock=restock,
            reason="退回高价批次", restock_allocations=[dict(shipment_allocation_id=allocation["id"], quantity=1)])
        row, = get_customer_statement(self.customer, self.day, self.day, self.db)
        return row

    def sheet(self, rows):
        with patch("src.ui.dialogs.os.path.expanduser", return_value=str(self.root)):
            path = export_statement_to_excel(rows, "客户")
        self.assertIn("内部", str(path))
        book = load_workbook(path)
        self.addCleanup(book.close)
        self.assertIn("内部", book.active.title)
        return book.active

    def test_return_uses_actual_lines_and_excludes_estimates_and_cancellations(self):
        order = self.sale()
        draft = dict(order, status="已报价", returned_quantity=0, actual_cost_cents=None,
                     actual_sales_cents=None, net_total_cents=1050000)
        sheet = self.sheet([order, draft, dict(draft, status="已取消")])
        self.assertEqual([sheet[k].value for k in ("D2", "M2", "N2", "E2")], [3, 1, 2, 3100])
        for row in (2, 5):
            self.assertEqual([sheet[f"{col}{row}"].value for col in "GOHP"], [7000, 6000, 1000, "实际"])
        self.assertEqual(sheet["P3"].value, "预计")
        self.assertEqual(sheet["P4"].value, "不适用")
        self.assertEqual(sheet["K5"].value, 7000)

    def test_return_without_restock_keeps_consumed_cost(self):
        row = self.sale(restock=False)
        sheet = self.sheet([row])
        self.assertEqual([sheet[k].value for k in ("O2", "O3", "H2", "H3")],
                         [9100, 9100, -2100, -2100])

    def test_unknown_cost_marks_totals_and_never_uses_the_batch_estimate(self):
        row = self.sale()
        sheet = self.sheet([row, dict(row, actual_cost_cents=None)])
        for key in ("H3", "H4", "O3", "O4", "P3", "P4"):
            self.assertEqual(sheet[key].value, "待核对", key)
        self.assertEqual(sheet["G4"].value, 14000)
        self.assertEqual(sheet["H2"].value, 1000)
