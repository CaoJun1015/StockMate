"""Long-lived desktop windows and local clock presentation."""
import os
from datetime import datetime, timezone
from unittest.mock import patch

from PyQt6.QtCore import QEvent, QEventLoop, QSettings, QTimer
from PyQt6.QtWidgets import QApplication, QWidget

from src.models.connection import copy_database, transaction
from src.models.queries import get_operation_logs
from src.ui.background_tasks import _CallbackProxy, has_background_tasks, start_background_task
from src.ui.dialogs import OperationLogDialog
from test_pending_regressions import _Base


class DesktopDetails(_Base):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_finished_background_callbacks_released_on_both_paths(self):
        owner = QWidget()
        self.addCleanup(owner.deleteLater)
        complete, failed = [], []

        def work():
            if i % 2:
                raise ValueError("模拟失败")
            return i

        for i in range(12):
            loop = QEventLoop()
            self.assertTrue(start_background_task(owner, "check", work, complete.append, failed.append))
            owner._background_tasks["check"][0].finished.connect(loop.quit)
            timer = QTimer(loop)
            timer.setSingleShot(True)
            timer.timeout.connect(loop.quit)
            timer.start(5000)
            loop.exec()
            timer.stop()
            self.app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            self.assertFalse(has_background_tasks(owner))
            self.assertEqual(len(complete) + len(failed), i + 1)
            self.assertFalse(owner.findChildren(_CallbackProxy))
        self.assertEqual(complete, list(range(0, 12, 2)))
        self.assertEqual(len(failed), 6)

    def test_log_displays_local_midnight_preserves_utc_and_unknown_times(self):
        path = self.root / "diaohuo.db"
        copy_database(self.db, path)
        self.enterContext(patch.dict(os.environ, {"DIAOHUO_DATA_DIR": str(self.root)}))
        settings = QSettings(str(self.root / "tables.ini"), QSettings.Format.IniFormat)
        self.enterContext(patch("src.ui.tables.QSettings", return_value=settings))
        midnight = datetime(2026, 12, 1).astimezone()
        utc = midnight.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        with transaction(path) as conn:
            conn.executemany("INSERT INTO operation_logs(operation,table_name,created_at) VALUES (?,'products',?)",
                             [("月初", utc), ("缺失", None), ("未知", "时间不明")])
        before = get_operation_logs(db_path=path)
        dialog = OperationLogDialog()
        self.addCleanup(dialog.deleteLater)
        table = dialog.table
        self.assertIn("本地", table.horizontalHeaderItem(0).text())
        times = {table.item(i, 1).text(): table.item(i, 0).text() for i in range(table.rowCount())}
        self.assertEqual(times["月初"], "2026-12-01 00:00:00")
        self.assertEqual(times["未知"], "时间待核对")
        self.assertEqual(times["缺失"], "时间待核对")
        self.assertTrue(any(utc in table.item(i, 0).toolTip() for i in range(table.rowCount())))
        self.assertEqual(before, get_operation_logs(db_path=path))
        self.assertEqual(next(x["created_at"] for x in before if x["operation"] == "月初"), utc)
