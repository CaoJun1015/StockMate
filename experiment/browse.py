"""Differential coverage for the first UI, query and reminder refactor batches."""
from itertools import product
import json
import random
from types import SimpleNamespace
from unittest.mock import patch, Mock

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QApplication, QPushButton
from src.models import queries, finance_queries
from src.services.party_service import CustomerService, SupplierService
from src.ui.tables import Browse
from src.ui.customer_tab import CustomerTab
from src.ui.supplier_tab import SupplierTab
from src.utils.follow_up import format_reminder_text
from refund import sample


def check_close(t, output):
    for module, query in [(queries, queries.list_customers), (queries, queries.list_suppliers),
                          (finance_queries, finance_queries.get_finance_setup_state)]:
        class Failure(Exception):
            pass
        for fail in (False, True):
            conn = Mock(wraps=module.connect(t.db, read_only=True))
            if fail:
                conn.execute.side_effect = Failure
            with patch.object(module, "connect", return_value=conn) as get:
                if fail:
                    with t.assertRaises(Failure):
                        query(db_path=t.db)
                else:
                    query(db_path=t.db)
                get.assert_called_once_with(t.db, read_only=True)
                conn.close.assert_called_once_with()
            output([query.__name__, fail, "closed"])


def parties(t, kind, attached, output):
    customer = kind == "customer"
    tab = (CustomerTab if customer else SupplierTab)(None)
    refresh = getattr(tab, "refresh_"+kind+"_list")
    table = getattr(tab, kind+"_table")
    details = getattr(tab, kind+"_history_table")
    search = getattr(tab, kind+"_search")
    label = getattr(tab, kind+"_stats_label")
    query = queries.list_customers if customer else queries.list_suppliers
    lookup = queries.get_customer if customer else queries.get_supplier
    if attached:
        Browse(table, kind+"-probe", locked=(0,))
    buttons = tab.findChildren(QPushButton)
    output([kind, attached, search.placeholderText(), tab._search_timer.interval(),
            [[x.objectName(),x.text()] for x in buttons],
            [w.horizontalHeaderItem(i).text() for w in (table,details) for i in range(w.columnCount())]])
    t.assertEqual(len(buttons), 2)
    t.assertTrue(table.isColumnHidden(0))
    for key in ("", "alpha", " 甲 ", "no-result", "独", "123", "已删除", "O'Reilly", "1", ""):
        search.setText(key)
        tab._search_timer.stop()
        refresh()
        expected = query(key.strip(), db_path=t.db)
        t.assertEqual(len(expected), table.rowCount())
        if key in ("已删除", "no-result"):
            t.assertEqual(len(expected), 0)
        for value in expected:
            t.assertEqual(lookup(value["id"], db_path=t.db), value)
        t.assertIsNone(lookup(-99, db_path=t.db))
        for order in (Qt.SortOrder.AscendingOrder, Qt.SortOrder.DescendingOrder):
            if not attached:
                table.setSortingEnabled(True)
                table.sortItems(1, order)
            if table.rowCount():
                table.setCurrentCell(table.rowCount()-1, 1)
                selected = table.item(table.currentRow(),0).text()
                table.cellClicked.emit(table.currentRow(),1)
            refresh()
            actual = [[table.item(r,c).text() for c in range(6)] for r in range(table.rowCount())]
            columns = ("id","name","wechat","qq","phone","note")
            t.assertEqual(sorted(actual), sorted([[str(x[c] or "") for c in columns] for x in expected]))
            if actual:
                t.assertEqual(table.item(table.currentRow(),0).text(), selected)
            output([kind, attached, key, order.value, actual, table.currentRow(), label.text(), details.rowCount()])
    tab.deleteLater()


def run(work, number):
    app = QApplication.instance() or QApplication([])
    rng = random.Random(number)
    with (work/"trace.jsonl").open("w", encoding="utf8") as out:
        def output(event):
            print(json.dumps(event, ensure_ascii=False, sort_keys=True), file=out)
        with sample() as t, patch("src.models.connection.get_database_path",return_value=None) as db:
            db.return_value = t.db
            t.sale(10, cost=2)
            for service in (CustomerService(t.db), SupplierService(t.db)):
                for i, name in enumerate(["甲","甲","Alpha","独","O'Reilly","已删除"]):
                    ident = service.create(name=name, wechat=f"wx{i}", phone=f"123{i}",
                                           qq=str(rng.randrange(100)), note=f"note{i}")
                service.delete(ident)
            before = t.state()
            for kind, attached in product(["customer","supplier"], [False,True]):
                parties(t, kind, attached, output)
            check_close(t, output)
            t.assertEqual(before, t.state())
            t.clean()
            app.processEvents()
        for counts in product([0,1,5,6], repeat=3):
            data = {"total": sum(counts)}
            for k, count in zip(["pending_confirm", "quoted_no_ship", "shipped_no_pay"], counts):
                data[k] = [dict(customer_name=f"C{j}", days_ago=j+4, quote_price_cents=rng.randrange(1,10000),
                                quote_quantity=j+2, series="样机") for j in range(count)]
            output([counts, format_reminder_text(data)])
