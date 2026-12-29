"""Data center and restore safety. All databases live in disposable directories."""
from contextlib import closing
import gc
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QDialog, QMessageBox, QPushButton

from src.models.connection import (
    DatabaseRestoreError, DatabaseWriteBlocked, connect, create_backup, file_sha256,
    restrict_database_writes,
)
from src.models.database_overview import read_overview
from src.models.migrations import migrate_database
from src.models.queries import export_backup_data
from src.services import database_service as service
from src.services.data_safety import (
    backup_history, check_backup_file, export_database_copy, other_sources,
)
from src.services.finance_service import FinanceService
from src.services.party_service import CustomerService, SupplierService
from src.services.payment_service import PaymentService
from src.ui.background_tasks import has_background_tasks
from src.ui.data_center import DataCenter, RestoreComparison
from src.ui.startup_recovery import (
    StartupRecoveryWindow, repair_preview, restore_backup_interactively,
)
from src.utils.json_export import export_all_to_json


class DataCenterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        folder = tempfile.TemporaryDirectory(dir=".")
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.db = self.root / "current" / "diaohuo.db"
        self.old = self.root / "old" / "diaohuo.db"
        self.old.parent.mkdir()
        env = patch.dict(os.environ, DIAOHUO_DATA_DIR=str(self.db.parent))
        env.start()
        self.addCleanup(env.stop)
        migrate_database(self.db)
        self.account, = FinanceService(self.db).initialize_finance(
            "2026-12-10", [dict(name="样本账户", opening_balance_cents=100)])
        export_database_copy(self.db, self.old)
        self.customer = CustomerService(self.db).create(name="样本客户")

    def receive(self, day="2026-12-11"):
        PaymentService(self.db).receive_customer_payment(
            self.customer, 12345, day, account_id=self.account)

    def test_selected_legacy_never_changes_source_or_loses_wal(self):
        with closing(connect(self.db)) as active:
            active.execute("PRAGMA wal_autocheckpoint=0")
            self.receive()
            self.assertGreater(Path(str(self.db) + "-wal").stat().st_size, 0)
            panel = DataCenter(None, self.db, readonly=True)
            self.addCleanup(panel.close)
            panel.manual.append(("旧版", self.old))
            with patch("src.ui.data_center.candidate_paths", return_value=[]):
                panel._detect()
            panel.sources.selectRow(1)
            self.assertEqual(panel.sources.item(1, 2).text(), "2026-12-10")
            self.assertIn(str(self.db), panel.identity.text())
            self.assertEqual(panel.recent.item(0, 1).text(), "2026-12-11")
            self.assertEqual(panel.tabs.count(), 2)
            self.assertFalse(hasattr(panel, "timeline"))
            buttons = {b.text(): b for b in panel.findChildren(QPushButton)}
            buttons["复制脱敏环境摘要"].click()
            self.assertNotIn(str(self.root), self.app.clipboard().text())
            target = self.root / "export.db"
            with restrict_database_writes(self.db), patch(
                    "src.ui.data_center.QFileDialog.getSaveFileName", return_value=(str(target), "")), \
                    patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes), \
                    patch.object(QMessageBox, "exec"), patch("src.ui.data_center._open_folder"):
                buttons["导出当前数据库副本…"].click()
                self.assertEqual(export_backup_data(target), export_backup_data(self.db))
                self.assertEqual(read_overview(self.old).payments, 0)
                with self.assertRaises(DatabaseWriteBlocked):
                    connect(self.db)

    def test_missing_partial_future_and_duplicate_candidates(self):
        missing = self.root / "missing.db"
        partial = self.root / "partial.db"
        future = self.root / "future.db"
        with closing(sqlite3.connect(partial)) as conn:
            conn.execute("CREATE TABLE quotes(id INTEGER)")
        with closing(sqlite3.connect(future)) as conn:
            conn.execute("PRAGMA user_version=99")
        paths = [self.db, self.old, self.old, missing, partial, future]
        found = other_sources(self.db, [("候选", p) for p in paths])
        self.assertEqual(len(found), 3)
        self.assertFalse(missing.exists())
        self.assertIn("缺少", found[1][1].error)
        self.assertEqual(found[1][1].quotes, 0)
        self.assertIsNone(found[1][1].payments)
        self.assertIn("版本过高", found[2][1].error)
        with patch.object(Path, "stat", side_effect=PermissionError):
            self.assertIn("无权", read_overview(partial).error)

    def test_export_never_overwrites_or_publishes_unverified_copy(self):
        for path in (self.db, self.old):
            before = file_sha256(path)
            with self.assertRaises(FileExistsError):
                export_database_copy(self.db, path)
            self.assertEqual(file_sha256(path), before)
        target = self.root / "other.db"
        with patch("src.services.data_safety.database_version_and_integrity", return_value=(9, "bad")), \
                self.assertRaises(ValueError):
            export_database_copy(self.db, target)
        self.assertFalse(target.exists())

    def test_history_and_backup_failure_retry_and_rotation(self):
        status = service.BackupStatus()
        safe = create_backup(self.db, prefix="pre_restore", retain=False)
        success = status.run(self.db)
        with patch.object(service, "create_backup", side_effect=OSError("磁盘已满")), self.assertRaises(OSError):
            status.run(self.db)
        self.assertIn("磁盘已满", status.error)
        self.assertEqual(status.last_success, success)
        for _ in range(30):
            status.run(self.db)
        self.assertFalse(status.error)
        self.assertTrue(safe.path.exists())
        self.assertFalse(success.path.exists())
        self.assertEqual(len(backup_history(self.db)), 31)
        # Reclaim dialogs left in reference cycles by earlier tests on the GUI
        # thread, before the history worker can trigger cyclic collection.
        gc.collect()
        center = DataCenter(None, self.db, status=status)
        self.addCleanup(center.close)
        center.tabs.setCurrentWidget(center.timeline)
        for _ in range(400):
            if not has_background_tasks(center):
                break
            QTest.qWait(20)
        self.assertFalse(has_background_tasks(center))
        self.assertEqual(center.history.rowCount(), 31)
        center.history.selectRow(0)
        center._check_file()
        self.assertIn("文件检查通过", center.history.item(0, 5).text())
        with self.assertRaisesRegex(ValueError, "摘要不一致"):
            check_backup_file(safe.path, "invalid")

    def test_preview_warns_and_cancel_never_applies(self):
        self.receive()
        before = export_backup_data(self.db)
        with service.prepare_database_restore(self.old, self.db) as prepared:
            dialog = RestoreComparison(None, prepared)
            self.addCleanup(dialog.close)
            self.assertIn("日期更早", dialog.warning.text())
            self.assertIn("收付款记录减少 1", dialog.warning.text())
            self.assertEqual(dialog.table.item(2, 1).text(), "1")
            self.assertEqual(dialog.table.item(2, 2).text(), "0")
            with patch("src.ui.data_center.read_overview", wraps=read_overview) as query:
                recovery = RestoreComparison(None, prepared, recovery=True)
                self.assertIn("无法安全比较", recovery.warning.text())
                query.assert_called_once_with(prepared.staged)
        with patch.object(RestoreComparison, "exec", return_value=0):
            self.assertFalse(restore_backup_interactively(None, self.old, self.db))
        self.assertEqual(export_backup_data(self.db), before)
        self.assertFalse((self.db.parent / "backup").exists())

    def test_confirmation_binds_source_staging_target_and_path(self):
        for change in ("source", "staged", "target", "path"):
            with self.subTest(change=change), service.prepare_database_restore(self.old, self.db) as prepared:
                target = self.db
                if change == "path":
                    target = self.root / "another.db"
                else:
                    CustomerService(getattr(prepared, change)).create(name=change)
                before = export_backup_data(self.db)
                with self.assertRaisesRegex(DatabaseRestoreError, "变化"):
                    service.apply_database_restore(prepared, target)
                self.assertEqual(export_backup_data(self.db), before)
                self.assertFalse((self.root / "another.db").exists())

    def test_regular_backup_failure_at_startup_checks_previous_and_retry_clears_warning(self):
        from src.main import MainWindow
        prior = create_backup(self.db)
        with patch.object(service, "create_backup", side_effect=PermissionError("目录不可写")):
            main = MainWindow()
        self.addCleanup(main.close)
        self.assertIn("备份失败", main.data_button.text())
        self.assertEqual(main.regular_backup.prior_verified, prior)
        with patch.object(QMessageBox, "information"):
            main.on_create_database_backup()
        self.assertNotIn("备份失败", main.data_button.text())
        self.assertTrue(main.regular_backup.last_success.path.exists())

    def test_same_counts_different_content_and_tampered_session_backup(self):
        CustomerService(self.old).create(name="另一客户")
        with service.prepare_database_restore(self.old, self.db) as prepared:
            dialog = RestoreComparison(None, prepared)
            self.addCleanup(dialog.close)
            self.assertEqual(dialog.table.item(3, 1).text(), dialog.table.item(3, 2).text())
            self.assertEqual(dialog.warning.text(), "")
            from PyQt6.QtWidgets import QLabel
            self.assertTrue(any("未逐笔比较" in label.text() for label in dialog.findChildren(QLabel)))
        digest = file_sha256(self.old)
        CustomerService(self.old).create(name="确认前修改")
        with self.assertRaisesRegex(DatabaseRestoreError, "摘要不一致"):
            with service.prepare_database_restore(self.old, self.db, expected_digest=digest):
                self.fail("不应展示被修改的备份")

    def test_confirmed_restore_blocks_normal_writes_and_rechecks_before_restart(self):
        self.receive()
        before = export_backup_data(self.db)
        parent = QDialog()
        def confirm():
            with self.assertRaises(DatabaseWriteBlocked):
                connect(self.db)
            return QDialog.DialogCode.Accepted
        with patch.object(RestoreComparison, "exec", side_effect=confirm), \
                patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
            self.assertTrue(restore_backup_interactively(parent, self.old, self.db))
        self.assertTrue(parent.restart_requested)
        self.assertEqual(export_backup_data(self.db), export_backup_data(self.old))
        self.assertEqual(service.inspect_database_startup(self.db).mode, service.StartupMode.NORMAL)
        backup, = (self.db.parent / "backup").glob("pre_restore_*.db")
        self.assertEqual(export_backup_data(backup), before)

    def test_new_wal_commit_invalidates_json_confirmation(self):
        output = self.root / "backup.json"
        export_all_to_json(output, self.old)
        with closing(connect(self.db)) as active:
            active.execute("PRAGMA wal_autocheckpoint=0")
            with service.prepare_database_restore(output, self.db, backup_format="json") as prepared:
                self.receive()
                with self.assertRaisesRegex(DatabaseRestoreError, "变化"):
                    service.apply_database_restore(prepared, self.db)
            self.assertEqual(read_overview(self.db).payments, 1)

    def test_invalid_safety_copy_blocks_replacement_and_rollback_errors_are_fatal(self):
        before = export_backup_data(self.db)
        with service.prepare_database_restore(self.old, self.db) as prepared:
            with patch.object(service, "check_backup_file", side_effect=ValueError("校验失败")), \
                    self.assertRaisesRegex(DatabaseRestoreError, "校验失败"):
                service.apply_database_restore(prepared, self.db)
            self.assertEqual(export_backup_data(self.db), before)
            with patch.object(service, "copy_database", side_effect=OSError("模拟写入失败")), \
                    self.assertRaises(service.RestoreRollbackError) as caught:
                service.apply_database_restore(prepared, self.db)
            self.assertTrue(caught.exception.safety_backup.path.is_file())

    def test_repair_explanation_and_version_gate(self):
        supplier = SupplierService(self.db).create(name="样本上游")
        text = repair_preview(self.db, {supplier: -123456})
        self.assertIn("样本上游", text)
        self.assertIn("预付或待退 ¥1,235（123,456 分）", text)
        self.assertIn("已结清 ¥0", repair_preview(self.db, {supplier: 0}))
        with closing(sqlite3.connect(self.old)) as conn:
            conn.execute("PRAGMA user_version=99")
        window = StartupRecoveryWindow(service.inspect_database_startup(self.old))
        self.addCleanup(window.close)
        self.assertTrue(window.repair_button.isHidden())
        self.assertTrue(window.restore_button.isHidden())
        self.assertTrue(window.details.isHidden())
        self.assertIn("新版", window.heading.text())

    def test_restart_releases_lock_before_attempt_and_reports_failure(self):
        from src import main
        order = []
        def launch():
            order.append("launch")
            raise OSError("启动失败")
        with patch.object(main, "QApplication") as app, patch.object(main.sys, "excepthook"), \
                patch.object(main.sys, "platform", "win32"), patch.object(main.diagnostics, "start"), \
                patch.object(main, "acquire", return_value=lambda: order.append("release")), \
                patch.object(main, "_open_workspace", return_value=0), \
                patch.object(main, "_restart", side_effect=launch), patch.object(QMessageBox, "warning") as report:
            app.return_value.restart_requested = True
            self.assertEqual(main.main(), 1)
        self.assertEqual(order, ["release", "launch"])
        self.assertIn("手动", report.call_args.args[2])
