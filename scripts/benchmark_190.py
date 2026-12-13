"""Local sample only. Run with the project Python, never a frozen build."""
import os
from pathlib import Path
import statistics
import sys
import tempfile
import time


def run(root):
    from PyQt6.QtCore import QSettings, QDate
    from PyQt6.QtGui import QFontDatabase
    from PyQt6.QtWidgets import QApplication
    from PyQt6.QtTest import QTest
    from src.main import MainWindow
    from src.models.connection import get_database_path
    from src.models.migrations import migrate_database
    from src.models.queries import quote_page
    from src.models.search_queries import find_hits
    from src.services.finance_service import FinanceService
    from src.services.inventory_service import InventoryService
    from src.services.party_service import CustomerService
    from src.services.product_service import ProductService
    from src.services.order_service import OrderService
    from src.services.return_service import ReturnService
    from src.services.reconciliation_service import ReconciliationService
    from src.ui.search import SearchWindow
    from src.ui.daily_flow import DailyFlow
    from src.ui.style import APP_STYLE
    from src.version import APP_VERSION

    QSettings.setDefaultFormat(QSettings.Format.IniFormat)
    QSettings.setPath(QSettings.Format.IniFormat, QSettings.Scope.UserScope, str(root))
    app = QApplication([])
    for font in ("msyh.ttc", "msyhbd.ttc"):
        QFontDatabase.addApplicationFont("C:/Windows/Fonts/" + font)
    app.setStyleSheet(APP_STYLE)
    db = get_database_path()
    assert db.resolve().parent == root and not db.exists()
    migrate_database(db)
    day = "2026-12-11"
    cash, = FinanceService(db).initialize_finance(day, [dict(name="现金",opening_balance_cents=99999999)])
    customer = CustomerService(db).create(name="星辰科技",phone="13800000001")
    products = ProductService(db)
    for i in range(200):
        products.create(series=f"Model-{i:03d}")
    pid = products.create(series="ThinkPad T14",cpu="i7",ram="32 GB",storage="1 TB")
    stock, orders = InventoryService(db), OrderService(db)
    def receipt(codes):
        return stock.receive_batch(product_id=pid,purchase_price_cents=10001,quantity=100,
                                  date=day,settlement_mode="paid",account_id=cash,sn_list=codes)
    codes = ",".join(f"TEST{i:06d}" for i in range(100))
    first, second = receipt(codes), receipt("")
    def quote(batch):
        return orders.create_quote(batch_id=batch,customer_id=customer,quote_price_cents=12002,
                                   quote_quantity=1,quote_date=day)
    for _ in range(100):
        quote(second)
    w = MainWindow(startup_message="隔离样本")
    w.resize(1366,768)
    w.show()
    app.processEvents()
    s = SearchWindow(w,db,dispatch=w.dispatch_business)
    s.show()
    print("version",APP_VERSION,"window",w.width(),w.height())
    def measure(name, fn):
        values = []
        for i in range(22):
            start = time.perf_counter()
            fn()
            app.processEvents()
            if i>=2:
                values.append((time.perf_counter()-start)*1000)
        print(name, round(statistics.median(values),2),round(sorted(values)[18],2),flush=True)

    def render():
        s.items = find_hits(db,"ThinkPad")
        s.render()
        assert s.results.rowCount() and s.current

    measure("model",lambda: w.product_tab.refresh_product_list("ThinkPad"))
    if hasattr(w,"global_btn"):
        measure("search+render",render)
        measure("serial",lambda:find_hits(db,"TEST000001"))
        measure("sort",lambda:quote_page("",day,day,None,limit=25,offset=50,include_summary=True,sort=(11,True),db_path=db))
    measure("refresh",w.refresh_after_write)
    if "--screens" in sys.argv:
        out = Path("docs/验收截图_1.19.0")
        out.mkdir(exist_ok=True)
        def grab(window, name):
            window.show()
            app.processEvents()
            QTest.qWait(40)
            assert window.grab().save(str(out / (name+".png")))
        s.hide()
        w.search_edit.setText("ThinkPad")
        w.product_tab.refresh_product_list()
        w.product_tab.product_table.selectRow(0)
        panel = w.quote_panel
        panel.batch_table.selectRow(0)
        panel.customer_combo.setCurrentIndex(panel.customer_combo.findData(customer))
        panel.quote_price_spin.setText("299.01")
        panel._save_and_output(None)
        grab(w,"quote")
        q = quote(first)
        stock.ship_quote(q, shipped_date=day,sn_list="TEST000001")
        ReturnService(db).return_sale(q,quantity=1,restock=True,reason="合成退货",return_date=day)
        stock.ship_quote(quote(first),shipped_date=day,sn_list="TEST000001")
        CustomerService(db).create(name="星辰科技",phone="13800000002")
        for word,name in (("星辰科技","search"),("TEST000001","serial")):
            s.edit.setText(word)
            s.timer.stop()
            s.items = find_hits(db,word)
            s.render()
            if name=="search":
                s.results.setCurrentCell(1,0)
            grab(s,name)
        daily = DailyFlow(w,db)
        daily.day.setDate(QDate(2026,12,7))
        daily.end.setDate(QDate(2026,12,13))
        daily.resize(1250,660)
        grab(daily,"daily")
        daily.hide()
    if "--large" in sys.argv:
        for i in range(1800):
            products.create(series=f"样本机型 {i:04d}")
        for _ in range(400):
            quote(second)
        measure("large-keyword",lambda:find_hits(db,"ybjx"))
        measure("large-sort",lambda:quote_page("",day,day,None,limit=50,offset=300,include_summary=True,sort=(11,False),db_path=db))
        def typed():
            s.edit.setText("ybjx" if s.edit.text()!="ybjx" else "样本机型")
            start=time.perf_counter()
            while s.timer.isActive() or s.running or w._background_tasks:
                QTest.qWait(5)
                assert time.perf_counter()-start < 15
            assert len(s.items)==1800
        measure("large-input-through-results",typed)
    assert ReconciliationService(db).run().is_clean
    s.hide()
    w.hide()


if __name__ == "__main__":
    if getattr(sys,"frozen",False):
        raise RuntimeError("源码隔离测试专用")
    sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
    with tempfile.TemporaryDirectory() as tmp:
        for key in ("DIAOHUO_DATA_DIR","LOCALAPPDATA","TEMP","TMP"):
            os.environ[key]=tmp
        os.environ["QT_QPA_PLATFORM"]="offscreen"
        run(Path(tmp).resolve())
