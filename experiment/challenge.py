"""Known fault variants. Alter collaborators inside one worker only, then restore."""
from unittest.mock import patch
from src.services.inventory_service import SupplierService
from src.services.order_service import OrderService
from src.services.return_service import ReturnService
from src.services.payment_service import PaymentReceipt
from properties import history, transitions, sequence
from refund import sample, check
from io import StringIO
from src.models import finance_queries
from src.services.reconciliation_service import ReconciliationService
from src.services.exceptions import ValidationError
from properties import quote
from PyQt6.QtWidgets import QApplication
from contextlib import nullcontext


def lifecycle():
    with sample() as t:
        history(t, 7, "SN000007")


def steps():
    with sample() as t:
        transitions(t)


def replay():
    class NoTrace:
        def record(self, *args):
            pass
    with sample() as t:
        sequence(t, 7, [("receive", 6)], NoTrace())


def source():
    check(StringIO(), (1,2,1,2), True)


def profit():
    for price, cost, restock in ((7,3,False), (9,5,True), (4,8,False)):
        with sample() as t:
            q = t.sale(price, cost=cost)
            initial = finance_queries.get_customer_actual_performance(t.customer, t.db)
            t.assertEqual(initial["total_profit_cents"], price-cost)
            t.returns.return_sale(q, quantity=1, restock=restock, return_date=t.day, reason="return")
            result = finance_queries.get_customer_actual_performance(t.customer, t.db)
            t.assertEqual(result["total_profit_cents"], 0 if restock else -cost)
            t.clean()


def sn_reuse():
    for sn in ("SN0001","AA0013"):
        with sample() as t:
            batch = t.batch(3,2)
            q, other = quote(t,batch,7), quote(t,batch,7)
            t.stock.ship_quote(q, shipped_date=t.day, sn_list=sn)
            before = t.state()
            with t.assertRaises(ValidationError):
                t.stock.ship_quote(other, shipped_date=t.day, sn_list=sn)
            t.assertEqual(t.state(), before)
            t.returns.return_sale(q, quantity=1, restock=True, return_date=t.day, reason="return")
            t.stock.ship_quote(other, shipped_date=t.day, sn_list=sn)
            t.clean()


def missing_refund_detection():
    for amount in (1, 2, 8):
        with sample() as t:
            q = t.sale(amount, cost=1)
            t.pay.receive_customer_payment(t.customer, amount, t.day, account_id=t.cash)
            with patch.object(ReturnService, "_allocate_refund_sources"):
                t.returns.return_sale(q, quantity=1, restock=True, return_date=t.day,
                                      reason="fault", cash_refund_cents=amount, refund_account_id=t.cash)
            report = ReconciliationService(t.db).run()
            t.assertIn("REFUND_SOURCE", {x.code for x in report.issues})


def sorted_rows():
    from src.ui.customer_tab import CustomerTab
    from src.services.party_service import CustomerService
    from PyQt6.QtCore import Qt
    with sample() as t, patch("src.models.connection.get_database_path", return_value=t.db):
        for limit in (3, 6):
            for i in range(limit):
                CustomerService(t.db).create(name=f"C{limit}-{i}", phone=f"{limit}{i}")
            window = CustomerTab(None)
            table = window.customer_table
            table.setSortingEnabled(True)
            table.sortItems(1, Qt.SortOrder.DescendingOrder)
            window.refresh_customer_list()
            records = {str(row["id"]):row for row in t.state()["customers"]}
            for i in range(table.rowCount()):
                for col in range(6):
                    t.assertIsNotNone(table.item(i, col), f"sort mismatch: missing cell {i},{col}")
                expected = records[table.item(i,0).text()]
                t.assertEqual((table.item(i,1).text(),table.item(i,4).text()),
                              (expected["name"],expected["phone"] or ""), "sort mismatch")
            window.deleteLater()


def run():
    app = QApplication.instance() or QApplication([])
    for fn in (lifecycle, steps, replay, source, profit, sn_reuse, missing_refund_detection, sorted_rows):
        fn()
    original = OrderService.transition

    def bypass(self, quote, target, reason=""):
        if target != "已出库":
            return original(self, quote, target, reason)

    real_profit = finance_queries.get_customer_actual_performance
    def lose_cost(*args):
        data = real_profit(*args)
        if not data["total_quantity"]:
            data["total_profit_cents"] = 0
        return data

    from src.services import reconciliation_service as rs
    real_collect = rs.collect_reconciliation_snapshots
    def ignore_refund(*args, **kwargs):
        stock, finance = real_collect(*args, **kwargs)
        return stock, dict(finance, refund_sources=[])

    from src.ui import customer_tab
    table_module = "party_tables" if hasattr(customer_tab, "fill_contacts") else "customer_tab"
    variants = [
        ("H03", lifecycle, patch.object(SupplierService, "resolve_for_receipt",
            side_effect=lambda conn, name, supplier, selected: supplier), "1 == 1"),
        ("H05", lifecycle, patch("src.services.inventory_service.payment_refunded_cents",
            return_value=0), "7 != 0"),
        ("H06", lifecycle, patch("src.services.return_service.sync_quote_payment_state"),
            "'已收款' != '已全退'"),
        ("H07", lifecycle, patch("src.services.payment_service.sync_quote_payment_state",
            wraps=skip_void_sync()), "'已收款' != '已出库'"),
        ("H08", sorted_rows, patch(f"src.ui.{table_module}.refreshing_table",
            side_effect=lambda *args, **kwargs: nullcontext()), "sort mismatch"),
        ("H09", sn_reuse, patch("src.services.inventory_service.shipped_sn_keys",
            return_value=set()), "ValidationError not raised"),
        ("H10", steps, patch.object(OrderService, "transition", bypass), "InvalidTransitionError not raised"),
        ("H11", profit, patch.object(finance_queries, "get_customer_actual_performance", lose_cost), "0 != -3"),
        ("H12", missing_refund_detection, patch.object(rs, "collect_reconciliation_snapshots",
            ignore_refund), "'REFUND_SOURCE' not found"),
        ("H13", replay, patch("src.services.payment_service.PaymentReceipt",
            side_effect=[PaymentReceipt(1,7,0),PaymentReceipt(1,0,7)]), "allocated_cents=7"),
        ("H14", source, patch.object(ReturnService, "_allocate_refund_sources"), "0 != 1"),
    ]
    for name, test, fault, wanted in variants:
        with fault:
            try:
                test()
            except AssertionError as exc:
                if wanted not in str(exc):
                    raise
                print(name, str(exc).splitlines()[0])
            else:
                raise AssertionError("Survived: "+name)


def skip_void_sync():
    from src.services.payment_service import sync_quote_payment_state
    def sync(conn, quote):
        if not conn.execute("SELECT 1 FROM payments WHERE reversal_of_id IS NOT NULL").fetchone():
            sync_quote_payment_state(conn, quote)
    return sync
