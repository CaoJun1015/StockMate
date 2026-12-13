"""Run with project Python. Only a new temporary database and Qt offscreen."""
import gc
import json
import os
import statistics
import sys
import tempfile
import time
from datetime import date
from pathlib import Path

def benchmark():
    from PyQt6.QtCore import QSettings
    from PyQt6.QtWidgets import QApplication
    from src.models.connection import get_database_path
    from src.models.migrations import migrate_database
    from src.services.finance_service import FinanceService
    from src.services.inventory_service import InventoryService
    from src.services.order_service import OrderService
    from src.services.party_service import CustomerService
    from src.services.product_service import ProductService
    from src.services.reconciliation_service import ReconciliationService
    from src.main import MainWindow
    from src.ui.dialogs import ShipmentDialog
    from src.models.queries import list_batches
    from src.version import APP_VERSION

    root = Path(os.environ["DIAOHUO_DATA_DIR"])
    QSettings.setDefaultFormat(QSettings.Format.IniFormat)
    QSettings.setPath(QSettings.Format.IniFormat, QSettings.Scope.UserScope, str(root))
    app = QApplication([])
    db = get_database_path()
    assert db.resolve().parent == root.resolve() and not db.exists()
    migrate_database(db)
    day = date.today().isoformat()
    cash, = FinanceService(db).initialize_finance(day, [dict(name="现金", opening_balance_cents=99999999)])
    customer = CustomerService(db).create(name="测试客户")
    product = ProductService(db)
    for i in range(200):
        product.create(series=f"Model-{i:03d}")
    pid = product.create(series="ThinkPad")
    stock = InventoryService(db)
    orders = OrderService(db)
    def receive(sn=""):
        return stock.receive_batch(product_id=pid, purchase_price_cents=10001, quantity=100, date=day,
                                   settlement_mode="paid", account_id=cash, sn_list=sn)
    codes = ",".join(f"TEST{i:06d}" for i in range(100))
    receive(codes)
    batch = receive()
    def quote():
        return orders.create_quote(batch_id=batch, customer_id=customer, quote_price_cents=12002,
                                   quote_quantity=1, quote_date=day)
    for _ in range(100):
        quote()
    w = MainWindow(startup_message="隔离性能测试")
    w.show()
    app.processEvents()
    w.search_edit.setText("ThinkPad")
    w.product_tab.refresh_product_list("ThinkPad")
    w.product_tab.product_table.selectRow(0)
    scans = ShipmentDialog(w, quote={"quote_quantity":100}, batches=list_batches(pid), db_path=db)
    import sqlite3
    from PyQt6.QtCore import QEvent
    from src import diagnostics
    result = {"version":APP_VERSION}
    reads = refreshes = 0
    original_connect = sqlite3.connect
    original_emit = diagnostics.emit
    def trace(stmt):
        nonlocal reads
        if stmt.lstrip().upper().startswith(("SELECT", "WITH")):
            reads += 1
    def connect(*args, **kwargs):
        conn = original_connect(*args, **kwargs)
        conn.set_trace_callback(trace)
        return conn
    def emit(event, *args, **kwargs):
        nonlocal refreshes
        if event == "refresh.completed" and kwargs.get("error_code") != "REFRESH_DEFERRED":
            refreshes += 1
        return original_emit(event, *args, **kwargs)
    sqlite3.connect = connect
    diagnostics.emit = emit
    def measure(name, action, setup=lambda:None, count=30):
        samples = []
        for i in range(count+2):
            setup()
            app.processEvents()
            prior_reads, prior_refreshes = reads, refreshes
            start = time.perf_counter()
            action()
            app.processEvents()
            if i >= 2:
                samples.append(round((time.perf_counter()-start)*1000,2))
        result[name] = [round(statistics.median(samples),2),sorted(samples)[-2], reads - prior_reads, refreshes - prior_refreshes]
    def type_search():
        from PyQt6.QtTest import QTest
        w.search_edit.setText("Think" if w.search_edit.text() == "ThinkPad" else "ThinkPad")
        timer = getattr(w.product_tab, "_search_timer", None)
        while timer and timer.isActive():
            QTest.qWait(1)
    measure("search", type_search)
    measure("batch",w.quote_panel.refresh)
    measure("panel",w.product_tab.on_product_selected)
    measure("finance",lambda:w.tabs.setCurrentIndex(4),lambda:w.tabs.setCurrentIndex(0))
    w.tabs.setCurrentIndex(0)
    measure("quote",lambda:(quote(),w.quote_panel.refresh()))
    measure("receipt",lambda:(receive(),w.refresh_after_write()))
    shipments = [quote() for _ in range(32)]
    w.tabs.setCurrentIndex(3)
    measure("ship",lambda:(stock.ship_quote(shipments.pop(),shipped_date=day),w.refresh_after_write()))
    w.tabs.setCurrentIndex(0)
    def clear():
        for _, spin, field in scans.allocation_rows:
            field.clear()
            spin.setValue(0)
    def open_scan():
        dialog = ShipmentDialog(w, quote={"quote_quantity":100}, batches=list_batches(pid), db_path=db)
        dialog.deleteLater()
        app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    measure("scan_open",open_scan)
    def scan():
        scans._consume_scans(codes)
        assert sum(spin.value() for _, spin, _ in scans.allocation_rows) == 100
    measure("scan100",scan,clear)
    app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    gc.collect()
    before = len(app.allWidgets())
    measure("refresh100",w.refresh_after_write,count=100)
    app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    gc.collect()
    result["widgets"] = [before,len(app.allWidgets())]
    sqlite3.connect = original_connect
    diagnostics.emit = original_emit
    assert ReconciliationService(db).run().is_clean
    print(json.dumps(result))
    w.hide()

if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as folder:
        for key in ("LOCALAPPDATA","DIAOHUO_DATA_DIR","TEMP","TMP"):
            os.environ[key] = folder
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        benchmark()
