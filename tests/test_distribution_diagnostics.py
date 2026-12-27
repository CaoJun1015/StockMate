import json
import sqlite3
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from src.diagnostics import Recorder
from src.models.schema import SCHEMA_VERSION
from src.models.migrations import migrate_database, NewerDatabaseError


class DiagnosticsTests(unittest.TestCase):
    def test_private_error_export_without_database(self):
        """异常文本、路径和任意字段不能进入日志或 ZIP。"""
        with tempfile.TemporaryDirectory(dir=".") as folder:
            root = Path(folder)
            recorder = Recorder(root)
            try:
                recorder.record("error", "failed", exc=ValueError("私人姓名13700000000"))
                target = root / "report.zip"
                recorder.export(target)
                with zipfile.ZipFile(target) as bundle:
                    self.assertIsNone(bundle.testzip())
                    self.assertEqual(len(json.loads(bundle.read("errors.json"))), 1)
                    for name in bundle.namelist():
                        self.assertNotIn("私人姓名".encode(), bundle.read(name))
                before = target.read_bytes()
                with patch("src.diagnostics.os.replace", side_effect=PermissionError):
                    with self.assertRaises(PermissionError):
                        recorder.export(target)
                self.assertEqual(target.read_bytes(), before)
            finally:
                recorder.close()

    def test_newer_database_untouched(self):
        """更高版本在任何可能修改 journal_mode 的连接前拒绝。"""
        with tempfile.TemporaryDirectory(dir=".") as folder:
            db = Path(folder) / "future.db"
            conn = sqlite3.connect(db)
            conn.execute("PRAGMA user_version=99")
            conn.close()
            before = db.read_bytes()
            with self.assertRaisesRegex(NewerDatabaseError, "99"):
                migrate_database(db)
            self.assertEqual(db.read_bytes(), before)


class RuntimeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import os
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        from src import diagnostics
        folder = tempfile.TemporaryDirectory(dir=".")
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.db = self.root / "isolated/diaohuo.db"
        env = patch.dict("os.environ", {"DIAOHUO_DATA_DIR": str(self.db.parent)})
        env.start()
        self.addCleanup(env.stop)
        self.session = Recorder(self.root / "logs")
        self.addCleanup(self.session.close)
        active = patch.object(diagnostics, "session", self.session)
        active.start()
        self.addCleanup(active.stop)

    def test_failed_receipt_retains_diagnostics(self):
        """D05/D06/D24: the supplier and all business facts roll back together."""
        from src.services.inventory_service import InventoryService
        from src.services.product_service import ProductService
        from src.services.finance_service import FinanceService
        from src.ui.diagnostic_dialog import tracked
        migrate_database(self.db)
        FinanceService(self.db).initialize_finance("2026-12-03", [dict(name="模拟", opening_balance_cents=100)])
        product = ProductService(self.db).create(series="模拟")
        @tracked("receipt")
        def receive(widget):
            InventoryService(self.db).receive_batch(product_id=product, purchase_price_cents=50,
                quantity=1, date="2026-12-03", supplier_name="不要导出我的名字")
        with patch("src.services.inventory_service.insert_batch", side_effect=ValueError("不要导出我的名字")), \
             patch("src.ui.diagnostic_dialog.error_dialog"):
            receive(None)
        conn = sqlite3.connect(self.db)
        try:
            self.assertEqual(conn.execute("select count(*) from suppliers").fetchone()[0], 0)
        finally:
            conn.close()
        events = list(self.session.recent)
        created = next(r for r in events if r["event"] == "supplier.resolved")
        related = [r for r in events if r["action_id"] == created["action_id"]]
        self.assertIn("rolled_back", [r["result"] for r in related])
        self.assertEqual(related[-1]["result"], "failed")
        self.assertNotIn("不要导出我的名字", str(related))

    def test_commit_then_refresh_failure(self):
        """D07: the same action retains a real commit even when Qt refresh raises."""
        from src.models.connection import transaction
        from src.ui.diagnostic_dialog import tracked
        @tracked("shipment")
        def submit(widget):
            with transaction(self.db) as conn:
                conn.execute("CREATE TABLE fixture(id INTEGER)")
            raise RuntimeError("injected refresh")
        with patch("src.ui.diagnostic_dialog.error_dialog") as error:
            submit(None)
        self.assertIn("已保存", error.call_args.args[2])
        events = list(self.session.recent)
        self.assertEqual(events[-1]["result"], "partial_success")
        self.assertIn("committed", [r["result"] for r in events])

    def _release_window(self, window):
        # Match the application event loop. close() alone can leave Qt children
        # held by Python table callbacks until after QApplication is destroyed.
        from PyQt6.QtCore import QEvent
        window.close()
        window.deleteLater()
        self.app.sendPostedEvents(window, QEvent.Type.DeferredDelete)

    def test_original_party_restore_buttons(self):
        from PyQt6.QtWidgets import QPushButton, QMessageBox
        from src.main import MainWindow
        from src.services.party_service import CustomerService, SupplierService
        migrate_database(self.db)
        window = MainWindow()
        self.addCleanup(self._release_window, window)
        for tab, service in ((window.customer_tab, CustomerService(self.db)),
                             (window.supplier_tab, SupplierService(self.db))):
            number = service.create(name="原档案")
            service.delete(number)
            button, = [b for b in tab.findChildren(QPushButton) if b.text() == "恢复原档案…"]
            def pick(parent, title, label, options, *args):
                return options[0], True
            with patch("src.ui.party_restore.QInputDialog.getItem", side_effect=pick), \
                 patch("src.ui.party_restore.QInputDialog.getText", return_value=("核验完成", True)), \
                 patch("src.ui.party_restore.QMessageBox.exec", side_effect=[
                     QMessageBox.StandardButton.No, QMessageBox.StandardButton.Yes]):
                button.click()
                self.assertEqual(service.archived()[0]["id"], number)
                button.click()
                self.assertFalse(service.archived())

    def test_real_window_rejection_and_shipment(self):
        """D01/D02: use the actual window handlers and services with disposable stock."""
        from datetime import date
        from src.main import MainWindow
        from src.services.finance_service import FinanceService
        from src.services.inventory_service import InventoryService
        from src.services.party_service import CustomerService
        from src.services.product_service import ProductService
        from src.services.order_service import OrderService
        from src.services.reconciliation_service import ReconciliationService
        today = date.today().isoformat()
        migrate_database(self.db)
        FinanceService(self.db).initialize_finance(today, [dict(name="模拟", opening_balance_cents=10000)])
        product = ProductService(self.db).create(series="模拟")
        batch = InventoryService(self.db).receive_batch(product_id=product, purchase_price_cents=100,
            quantity=2, date=today, supplier_name="模拟上游")
        customer = CustomerService(self.db).create(name="模拟客户")
        OrderService(self.db).create_quote(batch_id=batch, customer_id=customer, quote_price_cents=250,
                                          quote_quantity=1, quote_date=today)
        window = MainWindow()
        self.addCleanup(self._release_window, window)
        tab = window.record_tab
        with patch("src.ui.record_tab.QMessageBox.warning"):
            tab.record_table.setCurrentCell(-1, -1)
            tab.on_ship_quote()
        self.assertEqual(self.session.recent[-1]["result"], "rejected")
        tab.record_table.setCurrentCell(0, 0)
        with patch("src.ui.record_tab.ShipmentDialog") as form, patch("src.ui.workflow.saved_choice", return_value=None):
            form.return_value.exec.return_value = True
            form.return_value.get_data.return_value = {"shipped_date":today}
            tab.on_ship_quote()
        events = list(self.session.recent)
        end = next(r for r in reversed(events) if r["event"] == "action.completed")
        self.assertEqual(end["result"], "success")
        same = [r for r in events if r["action_id"] == end["action_id"]]
        self.assertIn("committed", [r["result"] for r in same])
        self.assertTrue({"QuotePanel", "RecordTab", "FinanceTab"}.issubset(
            {r.get("page") for r in same if r["event"] == "refresh.completed"}))
        self.assertTrue(ReconciliationService(self.db).run().is_clean)

    def test_qthread_failure_propagates_identity(self):
        """D13: a real QThread emits a redacted, correlated exception."""
        from PyQt6.QtCore import QObject, QEventLoop, QTimer
        from src.ui.background_tasks import start_background_task
        from src import diagnostics
        owner = QObject()
        loop = QEventLoop()
        errors = []
        token = diagnostics.action.set(("background", "e"*32))
        try:
            def work():
                raise ValueError("私密SN")
            self.assertTrue(start_background_task(owner, "test", work, lambda _:None, errors.append))
            owner._background_tasks["test"][0].finished.connect(loop.quit)
            QTimer.singleShot(5000, loop.quit)
            loop.exec()
        finally:
            diagnostics.action.reset(token)
        self.assertTrue(errors)
        row = next(r for r in self.session.recent if r["error_code"] == "BACKGROUND_TASK_FAILED")
        self.assertEqual(row["action_id"], "e"*32)
        self.assertNotIn("私密SN", str(row))

    def test_failed_switch_restores_target(self):
        """P02: inject a post-copy failure and verify original target and safety backup."""
        from src.services import database_service as service
        from src.services.product_service import ProductService
        from src.models.connection import DatabaseRestoreError
        source = self.root / "source.db"
        for path, label in ((source, "源"), (self.db, "目标")):
            migrate_database(path)
            ProductService(path).create(series=label)
        with service.prepare_database_restore(source, self.db) as ready:
            verify = service._require_clean_database
            def fail_after_copy(path):
                if path == self.db:
                    raise RuntimeError("复核注入")
                return verify(path)
            with patch.object(service, "_require_clean_database", side_effect=fail_after_copy), \
                 self.assertRaises(DatabaseRestoreError) as caught:
                service.apply_database_restore(ready, self.db)
        self.assertTrue(caught.exception.safety_backup.path.is_file())
        for path, label in ((source, "源"), (self.db, "目标")):
            conn = sqlite3.connect(path)
            try:
                self.assertEqual(conn.execute("select series from products").fetchone()[0], label)
            finally:
                conn.close()

    def test_distinct_process_lock(self):
        """P03: the second process refuses and the lock can be reacquired after release."""
        import subprocess
        import sys
        from src.instance_lock import acquire
        release = acquire()
        try:
            subprocess.run([sys.executable, "-B", "-c",
                "from src.instance_lock import acquire,InstanceBusy\ntry: acquire()\nexcept InstanceBusy: pass\nelse: raise AssertionError()"],
                timeout=10, check=True)
        finally:
            release()
        acquire()()

    def test_multisource_cancel_does_not_create_or_select(self):
        """P02/D11: frozen ignores env for writing and discovers it for selection."""
        from src.ui import startup_source
        import sys
        old = self.db
        migrate_database(old)
        local = self.root / "local"
        with patch.object(sys, "frozen", True, create=True), patch.dict("os.environ", {"LOCALAPPDATA": str(local)}):
            target = startup_source.get_database_path()
            self.assertEqual(target, local / "StockMate/diaohuo.db")
            self.assertIn(old, startup_source.candidates(target))
            with patch.object(startup_source.QInputDialog, "getItem", return_value=("",False)):
                self.assertFalse(startup_source.select_source())
            self.assertFalse(target.exists())

    def test_active_retention_and_damaged_input(self):
        """D16/D17/D20/D23: protect active segments; reject junk and unrelated files."""
        import os, time
        path = Path(self.session.handler.baseFilename)
        os.utime(path, (time.time()-16*86400,)*2)
        second = Recorder(self.session.directory)
        try:
            self.assertTrue(path.exists())
            junk = path.with_name("diagnostic_"+"c"*32+"_0.jsonl")
            junk.write_bytes(b"not-json\n")
            (path.parent/"business.db").write_bytes(b"private")
            target = self.root/"snapshot.zip"
            second.export(target)
            with zipfile.ZipFile(target) as archive:
                self.assertFalse(any(name.endswith(".db") for name in archive.namelist()))
                self.assertEqual(json.loads(archive.read("manifest.json"))["omissions"]["invalid_event"], 1)
        finally:
            second.close()



    def test_validation_cancel_state_and_readonly_queries(self):
        """D03/D04/D08/D10: guard, cancel and query have no transaction."""
        from src.main import MainWindow
        from src.ui.dialogs import SNLifecycleDialog
        window = MainWindow()
        self.addCleanup(self._release_window, window)
        tab = window.record_tab
        self.assertFalse(tab.receive_btn.isEnabled())
        self.assertTrue(any(r.get("control")=="receipt_payment" and not r["enabled"] for r in self.session.recent))
        from unittest.mock import MagicMock
        with patch.object(tab, "record_table") as table, patch("src.ui.record_tab.get_quote_detail") as detail, \
             patch("src.ui.record_tab.QMessageBox.warning"):
            table.currentRow.return_value = 0
            table.item.return_value.text.return_value = "11"
            detail.return_value = {"status": "已取消"}
            tab.on_ship_quote()
            self.assertEqual(self.session.recent[-2]["error_code"], "INVALID_ORDER_STATE")
            detail.return_value = {"id": 11, "status": "已报价", "customer_id": None}
            from PyQt6.QtWidgets import QMessageBox
            with patch("src.ui.record_tab.QMessageBox.question", return_value=QMessageBox.StandardButton.Yes), \
                 patch.object(tab, "_edit_quote") as edit, patch("src.ui.record_tab.ShipmentDialog") as blocked:
                tab.on_ship_quote()
                edit.assert_called_once_with(11)
                blocked.assert_not_called()
            detail.return_value = {"status": "已报价", "customer_id": 1}
            with patch("src.ui.record_tab.get_batch_detail", return_value={"product_id":1}), \
                 patch("src.ui.record_tab.list_batches", return_value=[{}]), \
                 patch("src.ui.record_tab.ShipmentDialog") as form:
                form.return_value.exec.return_value = False
                tab.on_ship_quote()
            self.assertEqual(self.session.recent[-1]["result"], "cancelled")
        dialog = SNLifecycleDialog(window, db_path=self.db)
        dialog.sn_edit.setText("PRIVATE-SN-0000")
        dialog._query()
        self.assertEqual(self.session.recent[-1]["event"], "query.completed")
        self.assertNotIn("PRIVATE-SN", str(list(self.session.recent)))

    def test_disk_full_and_queue_priority(self):
        """D14/D15: simulated ENOSPC leaves an exportable bounded memory trail."""
        import time
        from src.diagnostics import PriorityQueue
        with patch.object(self.session.handler, "emit", side_effect=OSError(28, "disk full")):
            self.session.record("error", "failed", exc=ValueError())
            for _ in range(100):
                if self.session.restricted:
                    break
                time.sleep(.01)
        self.assertTrue(self.session.restricted)
        target = self.root / "limited.zip"
        self.session.export(target)
        with zipfile.ZipFile(target) as archive:
            self.assertTrue(json.loads(archive.read("manifest.json"))["omissions"]["storage_limited"])
        pending = PriorityQueue(2)
        pending.offer({"event":"refresh.started"})
        pending.offer({"event":"action.completed"})
        self.assertEqual(pending.offer({"event":"error"}),1)
        self.assertEqual(pending.offer({"event":"error"}),1)
        self.assertEqual([pending.get_nowait()["event"] for _ in range(2)], ["action.completed","error"])

    def test_terminated_session_and_rotation(self):
        """D16/D21: forced exit leaves a discoverable inactive session, not a rollback."""
        import subprocess, sys
        script = ("import os,sys,time\nfrom pathlib import Path\nfrom src.diagnostics import Recorder\n"
                  "r=Recorder(Path(sys.argv[1]))\nr.record('transaction.started','started')\n"
                  "r.pending.join()\nos._exit(0)")
        subprocess.run([sys.executable,"-B","-c",script,str(self.session.directory)], check=True, timeout=20)
        second = Recorder(self.session.directory)
        try:
            self.assertTrue(second.previous_incomplete)
            second.handler.maxBytes = 2048
            for _ in range(18):
                second.record("refresh.started","started")
            second.pending.join()
            self.assertTrue(Path(str(second.handler.baseFilename)+".1").exists())
            target = self.root / "restart.zip"
            second.export(target)
            with zipfile.ZipFile(target) as archive:
                self.assertIn("incomplete", json.loads(archive.read("sessions.json")).values())
                self.assertNotIn(b"rolled_back", archive.read("actions_summary.json"))
        finally:
            second.close()

    def test_snapshot_concurrent_and_pressure(self):
        """D15/D17: schedule 10k UI-thread events in batches and measure heartbeat gaps."""
        import statistics, threading, time
        from PyQt6.QtCore import QEventLoop, QTimer
        loop = QEventLoop()
        latency, gaps = [], []
        last = time.perf_counter()
        heartbeat = QTimer()
        heartbeat.setInterval(5)
        def tick():
            nonlocal last
            now = time.perf_counter()
            gaps.append((now-last)*1000)
            last = now
        heartbeat.timeout.connect(tick)
        heartbeat.start()
        target = self.root/"concurrent.zip"
        def batch():
            for _ in range(50):
                start = time.perf_counter()
                self.session.record("refresh.started","started")
                latency.append((time.perf_counter()-start)*1000)
            if len(latency)<10000:
                QTimer.singleShot(0,batch)
            else:
                loop.quit()
        QTimer.singleShot(0,batch)
        worker = threading.Thread(target=self.session.export,args=(target,))
        worker.start()
        loop.exec()
        worker.join(10)
        heartbeat.stop()
        p95 = statistics.quantiles(latency,n=100)[94]
        print(f"enqueue p95={p95:.3f}ms heartbeat max={max(gaps):.3f}ms count={len(latency)}")
        self.assertLess(p95,5)
        self.assertLess(max(gaps),100)
        self.assertLessEqual(len(self.session.recent),500)
        with zipfile.ZipFile(target) as archive:
            cutoff = json.loads(archive.read("manifest.json"))["cutoff_seq"]
            rows = [json.loads(line) for line in archive.read("logs/"+self.session.id+".jsonl").splitlines()]
            self.assertEqual(len({r["event_id"] for r in rows}),len(rows))
            self.assertLessEqual(max(r["seq"] for r in rows),cutoff)



    def test_legacy_schema_migration_and_explicit_switch(self):
        """P01/P02: a genuine historical v6 fixture stays v6 throughout the switch."""
        import ast, subprocess, sys
        from src.ui import startup_source
        from src.models.migrations import DatabaseMigrationError
        from src.models.connection import database_version_and_integrity, file_sha256
        from PyQt6.QtWidgets import QMessageBox
        source = self.root / "portable/data/diaohuo.db"
        source.parent.mkdir(parents=True)
        document = ast.parse(subprocess.check_output(["git","show","2a61a50:src/models/schema.py"]).decode())
        sql = next(ast.literal_eval(node.value) for node in document.body if isinstance(node,ast.Assign)
                   and node.targets[0].id == "CURRENT_SCHEMA_SQL")
        conn = sqlite3.connect(source)
        try:
            conn.executescript(sql)
            conn.execute("PRAGMA user_version=6")
            conn.execute("insert into products(series) values('模拟旧机型')")
            conn.commit()
        finally:
            conn.close()
        before = file_sha256(source)
        from src.models.connection import copy_database
        failed = self.root/"failed.db"
        copy_database(source, failed)
        with patch("src.models.migrations._migrate_v6_to_v7", side_effect=ValueError("注入")), \
             self.assertRaises(DatabaseMigrationError) as error:
            migrate_database(failed)
        self.assertEqual(database_version_and_integrity(failed),(6,"ok"))
        self.assertEqual(error.exception.rollback_status, "活动迁移事务已回滚")
        self.assertTrue(error.exception.backup.path.is_file())
        local = self.root/"profile"
        with patch.object(sys,"frozen",True,create=True), patch.dict("os.environ",{"LOCALAPPDATA":str(local)}), \
             patch.object(startup_source,"get_app_path",return_value=source.parents[1]):
            target = startup_source.get_database_path()
            migrate_database(target)
            found = startup_source.candidates(target)
            self.assertEqual(len(found),2)
            with patch.object(startup_source.QInputDialog,"getItem",return_value=(found[source],True)), \
                 patch.object(startup_source.QMessageBox,"question",return_value=QMessageBox.StandardButton.Yes):
                self.assertTrue(startup_source.select_source())
        self.assertEqual(database_version_and_integrity(target),(SCHEMA_VERSION,"ok"))
        self.assertEqual(file_sha256(source),before)
        self.assertTrue(list((target.parent/"backup").glob("pre_restore*.db")))
        conn = sqlite3.connect(target)
        try:
            self.assertEqual(conn.execute("select series from products").fetchone()[0], "模拟旧机型")
        finally:
            conn.close()

    def test_lock_failure_before_source_or_database(self):
        """P03: actual main orchestration stops before it can select or initialize a DB."""
        from src import main
        with patch.object(main, "QApplication"), patch.object(main, "acquire",side_effect=PermissionError), \
             patch.object(main, "error_dialog"), patch.object(main, "select_source") as select, \
             patch.object(main, "MainWindow") as window, patch.object(main.sys,"excepthook"):
            self.assertEqual(main.main(),1)
            select.assert_not_called()
            window.assert_not_called()

    def test_protect_non_zip_destination(self):
        """A user-entered business database filename must never be replaced by a ZIP."""
        target = self.root / "example.db"
        target.write_bytes(b"fixture")
        with self.assertRaises(ValueError):
            self.session.export(target)
        self.assertEqual(target.read_bytes(), b"fixture")


    def test_unhandled_qt_error_private_and_export_focus(self):
        """D13/D19: dispatch an uncaught Qt slot and export the selected error."""
        import sys
        from PyQt6.QtCore import QEventLoop, QTimer
        from src.ui.utils import _global_excepthook
        loop = QEventLoop()
        private = "姓名-示例 电话13800000000 SN-ZZZ 金额123456.78 用户名私密"
        def fail():
            raise ValueError(private)
        with patch.object(sys,"excepthook",_global_excepthook), patch("src.ui.diagnostic_dialog.error_dialog"):
            QTimer.singleShot(0,fail)
            QTimer.singleShot(50,loop.quit)
            loop.exec()
        row = next(r for r in reversed(self.session.recent) if r["event"]=="error")
        path = self.root/"focused.zip"
        self.session.export(path,focus_error=row["event_id"])
        with zipfile.ZipFile(path) as archive:
            self.assertEqual(json.loads(archive.read("manifest.json"))["focus_error"],row["event_id"])
            for name in archive.namelist():
                self.assertNotIn(private.encode(),archive.read(name))
        self.assertTrue((self.db.parent/"logs/crash.log").exists())
        self.assertNotIn(private.encode(),Path(self.session.handler.baseFilename).read_bytes())

    def test_business_results_with_and_without_recorder(self):
        """D24: compare cents, movements, audit and reconciliation in independent databases."""
        from src import diagnostics
        from src.services.finance_service import FinanceService
        from src.services.inventory_service import InventoryService
        from src.services.product_service import ProductService
        from src.services.reconciliation_service import ReconciliationService
        samples = []
        for index, recorder in enumerate((None,self.session)):
            db = self.root/f"comparison-{index}.db"
            with patch.object(diagnostics,"session",recorder):
                migrate_database(db)
                FinanceService(db).initialize_finance("2026-12-03",[dict(name="模拟资金",opening_balance_cents=20000)])
                item = ProductService(db).create(series="模拟品")
                InventoryService(db).receive_batch(product_id=item,purchase_price_cents=1234,quantity=3,
                    date="2026-12-03",supplier_name="模拟上游")
                self.assertTrue(ReconciliationService(db).run().is_clean)
                conn = sqlite3.connect(db)
                try:
                    samples.append([conn.execute(sql).fetchall() for sql in (
                        "select balance_cents from suppliers","select remaining from batches",
                        "select quantity_delta from inventory_movements",
                        "select debit_cents,credit_cents from ledger_lines order by id",
                        "select count(*) from audit_events","select count(*) from operation_logs")])
                finally:
                    conn.close()
        self.assertEqual(samples[0],samples[1])

    def test_program_rollback_on_verified_snapshot(self):
        """P05: run the preserved supplier-fix revision on a verified disposable v7 copy."""
        import io, subprocess, sys, os
        from src.models.connection import copy_database, file_sha256
        old_code = self.root/"old-code"
        old_code.mkdir()
        prior = subprocess.check_output(["git","archive","--format=zip","d82c029","src"])
        with zipfile.ZipFile(io.BytesIO(prior)) as archive:
            archive.extractall(old_code)
        fixture = self.root/"old-profile/diaohuo.db"
        fixture.parent.mkdir()
        env = {**os.environ,"DIAOHUO_DATA_DIR":str(fixture.parent),"PYTHONPATH":str(old_code)}
        seed = """
from src.models.connection import get_database_path
from src.models.migrations import migrate_database
from src.services.finance_service import FinanceService
from src.services.inventory_service import InventoryService
from src.services.product_service import ProductService
db = get_database_path()
migrate_database(db)
FinanceService(db).initialize_finance("2026-12-03", [dict(name="cash", opening_balance_cents=5000)])
product = ProductService(db).create(series="test")
InventoryService(db).receive_batch(product_id=product, purchase_price_cents=100, quantity=2,
    date="2026-12-03", supplier_name="supplier")
"""
        subprocess.run([sys.executable,"-B","-c",seed],cwd=old_code,env=env,check=True,timeout=25)
        def facts():
            conn = sqlite3.connect(fixture)
            try:
                return [conn.execute(sql).fetchall() for sql in (
                    "select id,debit_cents,credit_cents from ledger_lines order by id",
                    "select id,quantity_delta from inventory_movements order by id",
                    "select count(*) from audit_events","select remaining from batches")]
            finally:
                conn.close()
        before = facts()
        from src.models.migrations import DatabaseMigrationError
        with patch("src.models.migrations._verify_database", side_effect=ValueError("injected")):
            with self.assertRaises(DatabaseMigrationError) as failed:
                migrate_database(fixture)
        self.assertTrue(failed.exception.backup.path.exists())
        with sqlite3.connect(fixture) as check:
            self.assertEqual(check.execute("PRAGMA user_version").fetchone()[0], 7)
            self.assertIsNone(check.execute(
                "SELECT name FROM sqlite_master WHERE name='business_requests'").fetchone())
        check.close()
        self.assertEqual(before, facts())
        saved = migrate_database(fixture)
        self.assertEqual(file_sha256(saved.path), saved.sha256)
        self.assertEqual(before, facts())
        reject = subprocess.run([sys.executable,"-B","-c",
            "from src.models.migrations import migrate_database; "
            "from src.models.connection import get_database_path; migrate_database(get_database_path())"],
            cwd=old_code,env=env,capture_output=True,timeout=25)
        self.assertNotEqual(reject.returncode, 0)
        self.assertEqual(before, facts())
        copy_database(saved.path, fixture)
        script = ("from src.services.database_service import initialize_database,reconcile_database\n"
                  "from src.version import APP_VERSION\nfrom src.models.schema import SCHEMA_VERSION\n"
                  "assert APP_VERSION=='1.17.1' and SCHEMA_VERSION==7\n"
                  "assert initialize_database()[0] and reconcile_database().is_clean")
        subprocess.run([sys.executable,"-B","-c",script],cwd=old_code,env=env,check=True,timeout=25)
        self.assertEqual(before,facts())

    def test_real_sqlite_readonly_locked_and_unknown_commit(self):
        """D12: SQLite error codes and an ambiguous commit use independent evidence."""
        from src import diagnostics
        from src.models.connection import transaction
        import uuid
        migrate_database(self.db)
        from src.models.write_guard import register_writer
        ro = sqlite3.connect(self.db.as_uri()+"?mode=ro",uri=True)
        register_writer(ro)  # exercise SQLITE_READONLY independently of the writer gate
        try:
            with self.assertRaises(sqlite3.OperationalError) as readonly:
                ro.execute("insert into products(series) values('模拟')")
            diagnostics.handled(readonly.exception)
            self.assertEqual(self.session.recent[-1]["error_code"],"DB_READONLY")
        finally:
            ro.close()
        holder = sqlite3.connect(self.db)
        other = sqlite3.connect(self.db,timeout=.01)
        try:
            holder.execute("begin immediate")
            with self.assertRaises(sqlite3.OperationalError) as busy:
                other.execute("begin immediate")
            diagnostics.handled(busy.exception)
            self.assertEqual(self.session.recent[-1]["error_code"],"DB_LOCKED")
        finally:
            holder.close()
            other.close()
        class Ambiguous(sqlite3.Connection):
            def commit(self):
                super().commit()
                raise sqlite3.OperationalError("模拟提交回执丢失")
        token = diagnostics.action.set(("receipt",uuid.uuid4().hex))
        state = diagnostics.transaction_state.set(None)
        try:
            conn = sqlite3.connect(self.db,factory=Ambiguous)
            register_writer(conn)
            with patch("src.models.connection.connect",return_value=conn), self.assertRaises(sqlite3.Error):
                with transaction(self.db) as db:
                    db.execute("insert into products(series) values('模拟')")
            self.assertEqual(self.session.recent[-1]["result"],"unknown")
        finally:
            diagnostics.action.reset(token)
            diagnostics.transaction_state.reset(state)

    def test_fallback_and_path_token_change(self):
        """D11/D14: persistent tokens distinguish paths, the secret stays outside ZIP."""
        from src import diagnostics
        diagnostics.describe_database(self.db,"env_override",None,7)
        first = self.session.database["db_token"]
        diagnostics.describe_database(self.root/"other.db","source",None,7)
        self.assertNotEqual(first,self.session.database["db_token"])
        self.assertTrue(any(r["error_code"]=="DB_PATH_CHANGED" for r in self.session.recent))
        folder = self.root/"not-a-directory"
        folder.touch()
        with patch.dict("os.environ",{"LOCALAPPDATA":str(folder)}), patch("tempfile.gettempdir",return_value=str(self.root)):
            fallback = Recorder()
            try:
                self.assertEqual(fallback.directory,self.root/"StockMate/diagnostics")
                self.assertTrue(fallback.restricted)
            finally:
                fallback.close()
        with patch.dict("os.environ",{"LOCALAPPDATA":str(folder)}), patch("tempfile.gettempdir",return_value=str(folder)):
            memory = Recorder()
            try:
                self.assertIsNone(memory.directory)
                memory.export(self.root/"memory.zip")
            finally:
                memory.close()

    def test_delayed_writer_releases_handle_after_close_timeout(self):
        """D14/D15: a slow disk cannot strand the lease after UI shutdown returns."""
        import threading, time
        waiting, release = threading.Event(), threading.Event()
        def slow_write(record):
            waiting.set()
            release.wait(5)
        handler = self.session.handler
        with patch.object(handler,"emit",side_effect=slow_write):
            self.session.record("error","failed")
            self.assertTrue(waiting.wait(2))
            start = time.monotonic()
            try:
                self.session.close()
                self.assertLess(time.monotonic()-start,2.5)
            finally:
                release.set()
            self.session.worker.join(2)
            self.assertFalse(self.session.worker.is_alive())
            self.assertIsNone(handler.stream)
            self.assertFalse((self.session.directory/f"session_{self.session.id}.lock").exists())
