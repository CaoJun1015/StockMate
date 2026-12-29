"""1.19.0 acceptance with synthetic business data only."""
import os
import tempfile
from pathlib import Path
from unittest.mock import patch
os.environ.setdefault("QT_QPA_PLATFORM","offscreen")

from PyQt6.QtCore import QDate, Qt, QSettings
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QMessageBox, QTableWidget, QTableWidgetItem
from openpyxl import load_workbook

from test_maintenance_185 import Sample
import test_daily_payments as daily
from src.models.search_queries import Hit, find_hits, lifecycle, read_detail
from src.models.queries import quote_page, list_products, list_customers, list_suppliers
from src.services.party_service import CustomerService, SupplierService
from src.services.product_service import ProductService
from src.services.daily_service import load_range
from src.ui.tables import Browse, key_at, position, preset
from src.ui.search import SearchWindow, action_list
from src.ui.workflow import after_receipt, dispatch, resume
from src.ui.finance_dialogs import BatchDialog
from src.ui.daily_flow import DailyFlow, export_day
from src.ui.quote_panel import QuotePanel


class Workflow(Sample):
    def setUp(self):
        super().setUp()
        config = self.enterContext(tempfile.TemporaryDirectory())
        self.settings = QSettings(str(Path(config)/"ui.ini"),QSettings.Format.IniFormat)
        self.addCleanup(self.settings.sync)
        self.enterContext(patch("src.ui.tables.QSettings",return_value=self.settings))

    def window(self):
        from src.main import MainWindow
        with patch("src.main.get_database_path",return_value=self.db):
            w = MainWindow(startup_message="隔离测试")
        self.addCleanup(w.deleteLater)
        return w

    def serial(self, sn="SN0001", product=None):
        args = self.purchase(10000,sn_list=sn)
        args.update(product_id=product or self.product,supplier_id=self.supplier)
        return self.stock.receive_batch(**args)

    def ship(self, batch, code="SN0001"):
        q = self.orders.create_quote(**self.new_quote(batch))
        self.stock.ship_quote(q,shipped_date=self.day,sn_list=code)
        return q

    def test_identity_phone_and_initials(self):
        other = CustomerService(self.db).create(name="客户甲",phone="13812340000")
        second = SupplierService(self.db).create(name="上游甲")
        self.sale(20000)
        self.assertEqual({h.number for h in find_hits(self.db,"khj") if h.kind=="客户"},{self.customer,other})
        self.assertEqual({h.number for h in find_hits(self.db,"上游甲") if h.kind=="供应商"},{self.supplier,second})
        self.assertEqual(find_hits(self.db,"1381234")[0].number,other)
        self.assertEqual(read_detail(self.db,"客户",other)["links"],[])
        self.assertEqual(read_detail(self.db,"供应商",second)["links"],[])
        self.assertEqual(read_detail(self.db,"客户",self.customer)["balance"]["open_cents"],20000)
        for func,token in [(list_products,"yj"),(list_customers,"khj"),(list_suppliers,"syj")]:
            self.assertTrue(func(token,self.db))

    def test_deleted(self):
        service = CustomerService(self.db)
        number = service.create(name="旧客户")
        service.delete(number)
        hit = find_hits(self.db,"旧客户")[0]
        self.assertTrue(hit.deleted)
        self.assertFalse(action_list(hit.kind, read_detail(self.db, hit.kind, number)))

    def test_quote_actions_keep_text_and_excel_without_image_generation(self):
        window = self.window()
        self.assertFalse(hasattr(window, "broadcast_btn"))
        self.assertFalse(hasattr(window.quote_panel, "quote_img_btn"))
        self.assertTrue(window.export_btn.isEnabled())
        number = self.orders.create_quote(**self.new_quote(self.batch()))
        data = read_detail(self.db, "报价", number)
        self.assertEqual(action_list("报价", data), ["复制报价", "办理出库"])
        dialog = SearchWindow(window, self.db, detail_only=True)
        with patch.object(QApplication, "clipboard") as clipboard:
            dispatch(window, dialog, Hit("报价", number, ""), "复制报价")
            self.assertIn("报价: ¥200", clipboard.return_value.setText.call_args.args[0].splitlines())
        self.assertEqual(len(self.state()["quotes"]), 1)

    def test_same_serial_different_models(self):
        other = ProductService(self.db).create(series="同码")
        self.ship(self.serial())
        self.serial(product=other)
        self.assertEqual(len(lifecycle("SN0001",self.db)["choices"]),2)
        self.assertEqual(lifecycle("SN0001",self.db,product_id=self.product)["status"],"已出库")
        self.assertEqual(lifecycle("SN0001",self.db,product_id=other)["status"],"在库")
        self.assertEqual(lifecycle("SN000",self.db)["events"],[])
        self.assertEqual(lifecycle("sn0001",self.db)["events"],[])
        self.assertEqual(len([h for h in find_hits(self.db,"SN0001") if h.kind=="SN"]),2)

    def test_resale_and_no_restock(self):
        batch = self.serial()
        q = self.ship(batch)
        self.returns.return_sale(q,quantity=1,restock=True,reason="退",return_date=self.day)
        self.assertEqual(lifecycle("SN0001",self.db)["status"],"已回库")
        second = self.ship(batch)
        path = lifecycle("SN0001",self.db)
        self.assertEqual([x["kind"] for x in path["events"]],["入库","出库","销售退货","实际回库","再次销售"])
        self.assertEqual(path["status"],"再次销售")
        self.returns.return_sale(second,quantity=1,restock=False,reason="报损",return_date=self.day)
        self.assertEqual(lifecycle("SN0001",self.db)["status"],"退货未回库")
        self.clean()

    def test_unverified_origin(self):
        self.ship(self.batch())
        self.assertEqual(lifecycle("SN0001",self.db)["status"],"未核实")

    def test_restricted_search(self):
        self.sale(12345)
        previous = self.state()
        hits = find_hits(self.db,"客户甲",readonly=True)
        self.assertTrue(hits)
        self.assertEqual({h.kind for h in hits},{"历史报价"})
        w = SearchWindow(None,self.db,readonly=True,dispatch=self.fail)
        w.display(hits[0])
        self.assertFalse(w.actions)
        self.assertIn("报价编号",w.text.toPlainText())
        self.assertNotIn("未结",w.text.toPlainText())
        self.assertEqual(self.state(),previous)

    def test_search_and_business_return(self):
        batch = self.batch()
        self.orders.create_quote(**self.new_quote(batch))
        w = self.window()
        w.search_edit.setText("yj")
        w.product_tab.refresh_product_list()
        w.product_tab.product_table.selectRow(0)
        w.quote_panel.batch_table.selectRow(0)
        before = position(w.product_tab.product_table)
        s = SearchWindow(w,self.db,dispatch=w.dispatch_business)
        s.items = find_hits(self.db,"#1")
        s.render()
        for hit in s.items:
            s.display(hit)
            self.assertNotIn("错误编号",s.text.toPlainText())
        s.display(Hit("批次",batch,""))
        dispatch(w,s,s.current,"新建报价")
        self.assertIsNotNone(w.return_state)
        self.assertEqual(key_at(w.quote_panel.batch_table),batch)
        with patch.object(w,"open_search") as back:
            resume(w)
            back.assert_called_once()
        self.assertEqual(w.search_edit.text(),"yj")
        self.assertEqual(position(w.product_tab.product_table),before)
        self.assertEqual(key_at(w.quote_panel.batch_table),batch)

    def test_cancel_payment_keeps_batch(self):
        w = self.window()
        def enter(dlg):
            self.assertEqual(dlg.get_data()["supplier_id"],self.supplier)
            dlg.price_spin.setText("55.01")
            dlg.sn_edit.setText("SN0001")
            dlg.date_edit.setDate(QDate.fromString(self.day,"yyyy-MM-dd"))
            dlg._accept()
            return dlg.result()
        with patch.object(BatchDialog,"exec",enter), patch("src.ui.workflow.saved_choice",return_value="登记付款"), \
                patch("src.ui.payment_flow.PaymentDialog.exec",return_value=0) as pay:
            w.quote_panel.receive_for(self.product,self.supplier)
            pay.assert_called_once()
        self.assertEqual(len(self.state()["batches"]),1)
        self.assertEqual(self.state()["payments"],[])
        self.assertEqual(read_detail(self.db,"批次",1)["due"],5501)
        self.clean()

    def test_settled_receipt_no_double_payment(self):
        panel = QuotePanel()
        for paid in (True,False):
            if not paid:
                self.pay.record_supplier_payment(self.supplier,10000,self.start,account_id=self.cash)
            bid = self.batch(paid=paid)
            with patch("src.ui.workflow.saved_choice",return_value=None) as choice:
                after_receipt(panel,(bid,paid))
                self.assertNotIn("登记付款",choice.call_args.args[-1])
        self.clean()

    def test_quote_page_full_sort(self):
        batch = self.batch()
        for price in (12000,900,1010):
            self.orders.create_quote(**dict(self.new_quote(batch),quote_price_cents=price))
        for page,price in enumerate((900,1010,12000)):
            rows,total = quote_page("khj","","",None,limit=1,offset=page,include_summary=True,
                                    db_path=self.db,sort=(11,False))
            self.assertEqual(rows[0]["quote_price_cents"],price)
            self.assertEqual(total["count"],3)

    def test_date_range_and_export(self):
        daily.DailyPayments.daily_sample(self)
        report = load_range(self.db,self.day,"2026-12-12",by_recorded=True)
        self.assertEqual(len(report.records),13)
        w = DailyFlow(db_path=self.db)
        w.day.setDate(QDate(2026,12,11))
        w.end.setDate(QDate(2026,12,12))
        w.page_size = 2
        w.table.browse.clicked(0)
        w.table.selectRow(1)
        before = w.selected()["id"]
        w.locate()
        self.assertEqual(w.selected()["id"],before)
        self.assertEqual(w.report.day,self.day)
        w.go_back()
        self.assertEqual(w.selected()["id"],before)
        w.keyword.setText("khj")
        self.assertTrue(w.report.records)
        path = self.root/"interval.xlsx"
        export_day(w.report,path)
        book = load_workbook(path)
        self.assertIn("2026-12-12",book.worksheets[0]["B1"].value)
        self.assertEqual(book.worksheets[1].max_row,len(w.report.records)+1)
        with self.assertRaises(ValueError):
            load_range(self.db,self.day,self.start)
        self.assertFalse(load_range(self.db,self.start,self.day,readonly=True).can_summarize)
        self.assertEqual(preset("本周")[0].dayOfWeek(),1)
        self.assertEqual(preset("本月")[0].day(),1)

    def test_table_preferences_and_reset(self):
        def make():
            t = QTableWidget(2,3)
            t.setHorizontalHeaderLabels(["名称","数量","金额"])
            for j in range(2):
                t.setItem(j,1,QTableWidgetItem(str((12,2)[j])))
                t.setItem(j,2,QTableWidgetItem("¥1,000"))
            Browse(t,"temporary")
            return t
        table = make()
        table.setColumnWidth(1,180)
        table.horizontalHeader().moveSection(1,0)
        table.browse.show(2,False)
        table.browse.clicked(1)
        other = make()
        self.assertEqual(other.columnWidth(1),180)
        self.assertTrue(other.isColumnHidden(2))
        self.assertEqual(other.horizontalHeader().logicalIndex(0),1)
        self.assertEqual(other.item(0,1).text(),"2")
        other.browse.reset()
        self.assertFalse(other.isColumnHidden(2))
        self.assertEqual(other.horizontalHeader().logicalIndex(0),0)

    def test_dialog_unsaved_cancel(self):
        dialog = BatchDialog(db_path=self.db)
        dialog.show()
        dialog.price_spin.setText("65")
        with patch.object(QMessageBox,"question",return_value=QMessageBox.StandardButton.No) as ask:
            QTest.keyClick(dialog,Qt.Key.Key_Escape)
            ask.assert_called_once()
            self.assertTrue(dialog.isVisible())
        dialog.done(0)

    def test_search_async_keyboard(self):
        w = self.window()
        w.show()
        self.app.processEvents()
        table = w.product_tab.product_table
        table.setCurrentCell(0,1)
        table.setFocus()
        with patch.object(w,"open_search") as search:
            QTest.keyClick(table,Qt.Key.Key_K,Qt.KeyboardModifier.ControlModifier)
            search.assert_called_once()
        QTest.keyClick(table,Qt.Key.Key_C,Qt.KeyboardModifier.ControlModifier)
        self.assertEqual(QApplication.clipboard().text(),"样机")
        QTest.keyClick(table,Qt.Key.Key_F,Qt.KeyboardModifier.ControlModifier)
        self.assertTrue(w.search_edit.hasFocus())
        s = SearchWindow(w,self.db)
        s.edit.setText("上游甲")
        s.timer.stop()
        s.query()
        s.edit.setText("客户甲")
        for i in range(200):
            QTest.qWait(10)
            if s.items and not w._background_tasks:
                break
        self.assertTrue(s.items)
        self.assertEqual(s.items[0].kind,"客户")
        self.assertNotIn("客户甲",str([self.settings.value(k) for k in self.settings.allKeys()]))
        w.close()

    def test_partial_return_unknown_device(self):
        batch = self.stock.receive_batch(**dict(self.purchase(10000),quantity=2,sn_list="SN1001,SN1002"))
        quote = self.orders.create_quote(**dict(self.new_quote(batch),quote_quantity=2))
        self.stock.ship_quote(quote,shipped_date=self.day,sn_list="SN1001,SN1002")
        self.returns.return_sale(quote,quantity=1,restock=False,reason="退",return_date=self.day)
        self.assertEqual(lifecycle("SN1001",self.db)["status"],"未核实")
        self.assertEqual(lifecycle("SN1002",self.db)["status"],"未核实")
        self.clean()

    def test_saved_quote_ship_then_cancel_receipt(self):
        batch = self.batch()
        w = self.window()
        w.product_tab.product_table.selectRow(0)
        panel = w.quote_panel
        panel.batch_table.selectRow(0)
        panel.quote_price_spin.setText("991.01")
        panel.customer_combo.setCurrentIndex(panel.customer_combo.findData(self.customer))
        panel.save_btn.click()
        panel.on_quote_and_copy()
        self.assertEqual(len(self.state()["quotes"]),1)
        self.assertEqual(self.state()["batches"][0]["remaining"],1)
        with patch("src.ui.record_tab.ShipmentDialog") as form, \
                patch("src.ui.workflow.saved_choice",return_value="登记收款"), \
                patch("src.ui.payment_flow.PaymentDialog.exec",return_value=0) as pay:
            form.return_value.exec.return_value = True
            form.return_value.get_data.return_value={"shipped_date":QDate.currentDate().toString("yyyy-MM-dd")}
            panel.ship_saved()
            pay.assert_called_once()
        self.assertTrue(panel.ship_btn.isHidden())
        self.assertEqual(len(self.state()["shipment_snapshots"]),1)
        self.assertEqual(self.state()["payments"],[])
        self.assertEqual(self.state()["batches"][0]["remaining"],0)
        self.clean()

    def test_repeated_receipt_form_is_new(self):
        w = self.window()
        calls = []
        def fill(dlg):
            self.assertEqual(dlg.get_data()["supplier_id"],self.supplier)
            self.assertFalse(dlg.sn_edit.text())
            self.assertFalse(dlg.remark_edit.text())
            self.assertEqual(dlg.quantity_spin.value(),1)
            self.assertEqual(dlg.price_spin.value(),0)
            dlg.price_spin.setText("31.25")
            dlg.sn_edit.setText(f"SN123{len(calls)}")
            dlg.date_edit.setDate(QDate.fromString(self.day,"yyyy-MM-dd"))
            dlg._accept()
            calls.append(dlg.saved_batch)
            return dlg.result()
        with patch.object(BatchDialog,"exec",fill), patch("src.ui.workflow.saved_choice",side_effect=["继续入库",None]):
            w.quote_panel.receive_for(self.product,self.supplier)
        self.assertEqual(len(set(calls)),2)
        self.assertEqual(len(self.state()["business_requests"]),2)
        self.clean()

    def test_f5_and_ctrl_n_by_focus(self):
        self.batch()
        w = self.window()
        w.show()
        self.app.processEvents()
        t = w.product_tab.product_table
        t.setCurrentCell(0,1)
        t.setFocus()
        before = position(t)
        QTest.keyClick(t,Qt.Key.Key_F5)
        self.assertEqual(before,position(t))
        with patch.object(w.product_tab,"on_add_product") as add:
            QTest.keyClick(t,Qt.Key.Key_N,Qt.KeyboardModifier.ControlModifier)
            add.assert_called_once()
        panel = w.quote_panel
        panel.batch_table.setFocus()
        with patch.object(panel,"on_add_batch") as add:
            QTest.keyClick(panel.batch_table,Qt.Key.Key_N,Qt.KeyboardModifier.ControlModifier)
            add.assert_called_once()
        panel.quote_price_spin.setFocus()
        panel.quote_price_spin.setText("501.22")
        panel.quote_price_spin.selectAll()
        QTest.keyClick(panel.quote_price_spin,Qt.Key.Key_C,Qt.KeyboardModifier.ControlModifier)
        self.assertEqual(QApplication.clipboard().text(),"501.22")
        with patch.object(QMessageBox,"question",return_value=QMessageBox.StandardButton.No):
            QTest.keyClick(panel.quote_price_spin,Qt.Key.Key_N,Qt.KeyboardModifier.ControlModifier)
            self.assertEqual(panel.quote_price_spin.text(),"501.22")
        panel.reset_form()
        w.close()

    def test_report_backup_roundtrip(self):
        from src.services.database_service import restore_database
        from src.services.reconciliation_service import ReconciliationService
        from src.models.queries import export_backup_data
        from src.utils.json_export import export_all_to_json
        bid = self.serial()
        q = self.ship(bid)
        self.returns.return_sale(q,quantity=1,restock=True,reason="退",return_date=self.day)
        self.ship(bid)
        self.receipt(20001)
        snapshot = self.state()
        self.assertEqual(len(snapshot),26)
        path = self.root/"recovery.json"
        export_all_to_json(path,self.db)
        for source,fmt in ((path,"json"),(self.db,"sqlite")):
            target = self.root/fmt/"restored.db"
            restore_database(source,target,backup_format=fmt)
            self.assertEqual(export_backup_data(target),snapshot)
            self.assertTrue(ReconciliationService(target).run().is_clean)
            self.assertEqual(lifecycle("SN0001",target)["status"],"再次销售")

    def test_search_page_priority_and_more(self):
        from src.services.search_service import result_page
        items = [Hit("客户",n,"模拟") for n in range(1,43)]
        rows, counts = result_page(items,"#42",20,(1,False))
        self.assertEqual(counts,{"客户":42})
        self.assertEqual(len(rows),20)
        self.assertEqual(rows[0].number,42)

    def test_range_across_finance_start(self):
        report = load_range(self.db,"2026-10-01",self.day)
        self.assertIn(self.start,report.note)
        self.assertTrue(report.can_summarize)
        self.assertFalse(load_range(self.db,"2026-10-01","2026-10-31").can_summarize)

    def test_reopen_table_corrupt_settings(self):
        t = QTableWidget(2,2)
        t.setHorizontalHeaderLabels(["名称","数量"])
        for i,name in enumerate(["¥5","甲"]):
            t.setItem(i,0,QTableWidgetItem(name))
            t.setItem(i,1,QTableWidgetItem(str(20-i)))
        self.settings.setValue("tables/v1/sample","corrupt")
        b = Browse(t,"sample")
        self.assertEqual(t.item(0,0).text(),"¥5")
        b.clicked(1)
        self.assertEqual(t.item(0,0).text(),"甲")
        b.reset()
        self.assertEqual(t.item(0,0).text(),"¥5")


    def test_search_preferences_survive_new_window(self):
        parent = self.window()
        for readonly in (False,True):
            first = SearchWindow(parent,self.db,readonly=readonly)
            first.results.setColumnWidth(2,199)
            first.results.browse.clicked(1)
            other = SearchWindow(parent,self.db,readonly=readonly)
            self.assertEqual(other.results.columnWidth(2),199)
            self.assertEqual(other.order_by,[1,False])
            self.assertFalse(other.edit.text())

    def test_failed_search_and_close_during_read(self):
        w = self.window()
        s = SearchWindow(w,self.db)
        with patch("src.ui.search.search",side_effect=OSError("synthetic failure")):
            s.edit.setText("模拟")
            s.timer.stop()
            s.query()
            for _ in range(200):
                QTest.qWait(10)
                if not w._background_tasks:
                    break
        self.assertFalse(w._background_tasks)
        self.assertIn("查询失败",s.feedback.text())
        s.edit.setText("客户甲")
        s.timer.stop()
        s.query()
        s.reject()
        for _ in range(200):
            QTest.qWait(10)
            if not w._background_tasks:
                break
        self.assertFalse(w._background_tasks)
        self.assertFalse(s.items)

    def test_page_moves_after_insert(self):
        batch = self.batch()
        for _ in range(4):
            self.orders.create_quote(**self.new_quote(batch))
        w = self.window()
        tab = w.record_tab
        tab.date_from.setDate(QDate(2026,1,1))
        tab.date_to.setDate(QDate(2026,12,31))
        tab._page_size = 1
        tab.refresh_records(page=1)
        tab.record_table.setCurrentCell(0,1)
        selected = key_at(tab.record_table)
        self.orders.create_quote(**self.new_quote(batch))
        tab.refresh_records()
        self.assertEqual(tab._page,2)
        self.assertEqual(key_at(tab.record_table),selected)

