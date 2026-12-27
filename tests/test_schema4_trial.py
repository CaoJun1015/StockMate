import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from PyQt6.QtWidgets import QMessageBox

from schema4_fixture import create_schema4_fixture

from src.models.connection import connect, DatabaseRestoreError, database_version_and_integrity, file_sha256
from src.models.schema import SCHEMA_VERSION
from src.services.database_service import initialize_database, prepare_database_restore, create_trial_database
from src.ui import startup_source


class Schema4TrialTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory(dir=Path.cwd())
        cls.addClassCleanup(folder.cleanup)
        cls.fixture = Path(folder.name) / "legacy/diaohuo.db"
        create_schema4_fixture(cls.fixture)

    def setUp(self):
        folder = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.source = self.root / "旧版备份.db"
        self.source.write_bytes(self.fixture.read_bytes())
        self.target = self.root / "profile/StockMate/diaohuo.db"
        frozen = patch.object(sys, "frozen", True, create=True)
        env = patch.dict(os.environ, LOCALAPPDATA=str(self.target.parents[1]),
                         DIAOHUO_DATA_DIR=str(self.source.parent))
        for setting in (env, frozen):
            setting.start()
            self.addCleanup(setting.stop)

    def choose(self, answer):
        with patch.object(startup_source.QFileDialog, "getOpenFileName", return_value=(str(self.source), "")), \
             patch.object(QMessageBox, "question", return_value=answer):
            return startup_source.select_trial_backup()

    def set_up_late_legacy_file(self):
        directory = self.root / "program"
        app_path = patch.object(startup_source, "get_app_path", return_value=directory)
        app_path.start()
        self.addCleanup(app_path.stop)
        self.assertFalse(self.target.exists())
        new = "首次使用，创建空库"
        with patch.object(startup_source.QInputDialog, "getItem", return_value=(new, True)) as pick:
            self.assertTrue(startup_source.select_source())
            self.assertIn(new, pick.call_args.args[3])
        self.assertTrue(initialize_database(self.target)[0])
        self.target.with_name("source-confirmed-v1").touch()
        old = directory / "data/diaohuo.db"
        old.parent.mkdir(parents=True)
        old.write_bytes(self.source.read_bytes())
        return old

    def assert_migrated_copy(self, source):
        self.assertEqual(database_version_and_integrity(self.target), (SCHEMA_VERSION, "ok"))
        with closing(sqlite3.connect(source)) as old, closing(sqlite3.connect(self.target)) as new:
            for table in ("products", "batches", "quotes", "shipment_snapshots", "sales_returns",
                          "ledger_entries", "ledger_lines"):
                sql = f"SELECT * FROM {table} ORDER BY id"
                self.assertEqual(new.execute(sql).fetchall(), old.execute(sql).fetchall(), table)

    def test_confirmed_empty_profile_finds_late_schema4_file(self):
        old = self.set_up_late_legacy_file()
        before = file_sha256(old)
        found = startup_source.candidates(self.target)
        self.assertIn("机型 1 / 批次 1 / 报价 1", found[old])
        self.assertIn("机型 0 / 批次 0 / 报价 0", found[self.target])
        empty_hash = file_sha256(self.target)
        with patch.object(startup_source.QInputDialog, "getItem", return_value=("", False)) as pick:
            self.assertFalse(startup_source.select_source())
            self.assertIn(found[old], pick.call_args.args[3])
            self.assertIn(found[self.target], pick.call_args.args[3])
        with patch.object(startup_source.QInputDialog, "getItem", return_value=(found[old], True)), \
             patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.No):
            self.assertFalse(startup_source.select_source())
        self.assertEqual(file_sha256(self.target), empty_hash)
        self.assertEqual(file_sha256(old), before)
        with closing(sqlite3.connect(self.target)) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM quotes").fetchone()[0], 0)
        with patch.object(startup_source.QInputDialog, "getItem", return_value=(found[old], True)), \
             patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
            self.assertTrue(startup_source.select_source())
        self.assertTrue(initialize_database(self.target)[0])
        self.assert_migrated_copy(old)
        self.assertEqual(file_sha256(old), before)
        self.assertEqual(database_version_and_integrity(old), (4, "ok"))

    def test_empty_profile_remembers_choice_until_legacy_file_changes(self):
        old = self.set_up_late_legacy_file()
        before = file_sha256(old)
        empty_hash = file_sha256(self.target)
        standard = startup_source.candidates(self.target)[self.target]
        with patch.object(startup_source.QInputDialog, "getItem", return_value=(standard, True)) as pick:
            self.assertTrue(startup_source.select_source())
            self.assertTrue(startup_source.select_source())
            self.assertEqual(pick.call_count, 1)
            self.assertEqual(file_sha256(self.target), empty_hash)
            self.assertEqual(file_sha256(old), before)
            with closing(sqlite3.connect(old)) as conn:
                conn.execute("INSERT INTO products(series) VALUES ('另一机型')")
                conn.commit()
            self.assertTrue(startup_source.select_source())
            self.assertEqual(pick.call_count, 2)

    def test_confirmed_database_with_customer_keeps_its_source(self):
        self.set_up_late_legacy_file()
        with closing(connect(self.target)) as conn:
            conn.execute("INSERT INTO customers(name) VALUES ('模拟客户')")
            conn.commit()
        with patch.object(startup_source.QInputDialog, "getItem") as pick:
            self.assertTrue(startup_source.select_source())
            pick.assert_not_called()

    def test_schema4_copy_at_standard_path_retains_business_rows(self):
        before = file_sha256(self.source)
        self.target.parent.mkdir(parents=True)
        self.target.write_bytes(self.source.read_bytes())
        self.target.with_name("source-confirmed-v1").touch()
        with patch.object(startup_source.QInputDialog, "getItem") as pick:
            self.assertTrue(startup_source.select_source())
            pick.assert_not_called()
        self.assertTrue(initialize_database(self.target)[0])
        self.assertEqual(database_version_and_integrity(self.target), (SCHEMA_VERSION, "ok"))
        self.assertIn("机型 1 / 批次 1 / 报价 1", startup_source.database_source_summary(self.target))
        self.assert_migrated_copy(self.source)
        self.assertEqual(file_sha256(self.source), before)

    def test_manual_backup_from_other_directory(self):
        self.set_up_late_legacy_file()
        backup = self.root / "other directory" / "chosen.db"
        backup.parent.mkdir()
        startup_source.copy_database(self.source, backup)
        before = file_sha256(backup)
        with patch.object(startup_source.QInputDialog, "getItem", return_value=("手动定位旧库…", True)), \
             patch.object(startup_source.QFileDialog, "getOpenFileName", return_value=(str(backup), "")), \
             patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes) as confirm:
            self.assertTrue(startup_source.select_source())
            self.assertIn(str(backup), confirm.call_args.args[2])
        self.assert_migrated_copy(backup)
        self.assertEqual(file_sha256(backup), before)

    def test_trial_preserves_backup_and_business_evidence(self):
        before = file_sha256(self.source)
        self.assertTrue(self.choose(QMessageBox.StandardButton.Yes))
        self.assertTrue(initialize_database(self.target)[0])
        with closing(sqlite3.connect(self.target)) as trial, closing(sqlite3.connect(self.source)) as old:
            for table in ("quotes", "batches", "shipment_snapshots", "ledger_entries", "ledger_lines",
                          "sales_returns", "audit_events", "operation_logs"):
                query = f"SELECT * FROM {table} ORDER BY id"
                self.assertEqual(trial.execute(query).fetchall(), old.execute(query).fetchall(), table)
            self.assertEqual(trial.execute("SELECT quantity_delta, unit_cost_cents FROM inventory_movements "
                                           "ORDER BY id").fetchall(), [(3, 1234), (-2, 1234), (1, 1234)])
            with self.assertRaisesRegex(sqlite3.OperationalError, "stockmate_writer_v10"):
                trial.execute("INSERT INTO products(series) VALUES ('旧连接拒写')")
            with closing(connect(self.target)) as writer, writer:
                writer.execute("INSERT INTO products(series) VALUES ('仅试用')")
            self.assertEqual(trial.execute("SELECT COUNT(*) FROM products").fetchone()[0], 2)
            self.assertEqual(old.execute("SELECT COUNT(*) FROM products").fetchone()[0], 1)
        self.assertEqual(database_version_and_integrity(self.target), (SCHEMA_VERSION, "ok"))
        self.assertEqual(database_version_and_integrity(self.source), (4, "ok"))
        self.assertEqual(file_sha256(self.source), before)

    def test_trial_window_released_before_qt_shutdown(self):
        # Exercise actual Qt and interpreter teardown, even when the suite
        # already owns a QApplication. Keep a reference like table callbacks do.
        script = """
import sys
from unittest.mock import patch
from PyQt6 import sip
from PyQt6.QtCore import QTimer
from PyQt6.QtWidgets import QApplication, QFileDialog, QMessageBox
from src.main import MainWindow, _open_workspace

app = QApplication([])
windows = []
def close_trial():
    candidates = [w for w in app.topLevelWidgets() if isinstance(w, MainWindow)]
    if not candidates:
        # The startup progress dialog can run the event loop before admission.
        QTimer.singleShot(20, close_trial)
        return
    window, = candidates
    windows.append(window)
    assert '旧库副本试用' in window.windowTitle()
    with patch.object(window.quote_panel, 'allow_discard', return_value=False):
        assert not window.close()
    window.restart_requested = True
    assert window.close()

QTimer.singleShot(0, close_trial)
with patch.object(QFileDialog, 'getOpenFileName', return_value=(sys.argv[1], '')), \\
     patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.Yes):
    assert _open_workspace(app) == 0
assert app.restart_requested and sip.isdeleted(windows[0])
"""
        before = file_sha256(self.source)
        env = dict(os.environ, QT_QPA_PLATFORM="offscreen", DIAOHUO_DATA_DIR=str(self.target.parent))
        subprocess.run([sys.executable, "-B", "-X", "faulthandler", "-c", script,
                        str(self.source), "--create-trial"], env=env, timeout=30, check=True)
        self.assertEqual(database_version_and_integrity(self.target), (SCHEMA_VERSION, "ok"))
        self.assertEqual(file_sha256(self.source), before)

    def test_failed_migration_backup_reports_cause_and_blocks_trial(self):
        before = file_sha256(self.source)
        for cause, message in ((PermissionError("备份目录不可写"), "备份目录不可写"),
                               (None, "未生成迁移前安全备份")):
            with self.subTest(message=message), \
                    patch("src.models.migrations.create_backup", side_effect=cause, return_value=None), \
                    patch("src.models.migrations._migrate_v4_to_v5") as upgrade, \
                    self.assertRaisesRegex(DatabaseRestoreError, message):
                self.choose(QMessageBox.StandardButton.Yes)
            upgrade.assert_not_called()
            self.assertFalse(self.target.exists())
            self.assertEqual(file_sha256(self.source), before)

    def test_cancel_and_reconciliation_failure(self):
        self.assertFalse(self.choose(QMessageBox.StandardButton.No))
        self.assertFalse(self.target.exists())
        with closing(sqlite3.connect(self.source)) as old:
            old.execute("UPDATE quotes SET received_amount_cents=1")
            old.commit()
        before = file_sha256(self.source)
        with self.assertRaisesRegex(DatabaseRestoreError, "QUOTE_ALLOCATION"):
            self.choose(QMessageBox.StandardButton.Yes)
        self.assertFalse(self.target.exists())
        self.assertEqual(file_sha256(self.source), before)

    def test_existing_profile_refused_before_file_picker(self):
        self.target.parent.mkdir(parents=True)
        for path in (self.target, self.target.parent / "source-confirmed-v1",
                     self.target.with_suffix(".db-wal"), self.target.parent / "backup"):
            with self.subTest(path=path), patch.object(startup_source.QFileDialog, "getOpenFileName") as pick:
                path.write_bytes(b"existing")
                with self.assertRaisesRegex(DatabaseRestoreError, "已有"):
                    startup_source.select_trial_backup()
                pick.assert_not_called()
                self.assertEqual(path.read_bytes(), b"existing")
                path.unlink()

    def test_trial_shortcut_cancel_exits_before_business_initialization(self):
        from src import diagnostics, main
        with patch.object(sys, "argv", ["StockMate.exe", "--create-trial"]), \
             patch.object(sys, "excepthook"), patch.object(main, "QApplication"), \
             patch.object(main, "acquire"), patch("atexit.register"), patch.object(diagnostics, "start"), \
             patch.object(startup_source.QFileDialog, "getOpenFileName", return_value=("", "")), \
             patch.object(main, "select_source") as normal, patch.object(main, "MainWindow") as window:
            self.assertEqual(main.main(), 0)
        normal.assert_not_called()
        window.assert_not_called()
        self.assertFalse(self.target.exists())

    def test_newly_appeared_target_survives_publish(self):
        with prepare_database_restore(self.source, self.target, expected_schema=4) as prepared:
            publish = "os.rename" if os.name == "nt" else "os.link"
            real_publish = os.rename if os.name == "nt" else os.link

            def concurrent_create(source, destination):
                self.target.write_bytes(b"other database")
                return real_publish(source, destination)

            with patch(publish, side_effect=concurrent_create), self.assertRaises(FileExistsError):
                create_trial_database(prepared, self.target)
        self.assertEqual(self.target.read_bytes(), b"other database")

    def test_historical_cost_discrepancy_blocks_trial(self):
        with closing(sqlite3.connect(self.source)) as old:
            old.execute("UPDATE batches SET purchase_price_cents=2000")
            old.commit()
        before = file_sha256(self.source)
        with self.assertRaisesRegex(DatabaseRestoreError, "INVENTORY_SUBLEDGER"):
            self.choose(QMessageBox.StandardButton.Yes)
        self.assertFalse(self.target.exists())
        self.assertEqual(file_sha256(self.source), before)

    def test_wrong_version_and_invalid_file_refused(self):
        from src.models.migrations import migrate_database
        migrate_database(self.source)
        with self.assertRaisesRegex(DatabaseRestoreError, "schema 4"):
            self.choose(QMessageBox.StandardButton.Yes)
        self.source.write_bytes(b"invalid backup")
        with self.assertRaises(DatabaseRestoreError):
            self.choose(QMessageBox.StandardButton.Yes)
        self.assertFalse(self.target.exists())

    def test_copy_includes_committed_wal(self):
        with closing(sqlite3.connect(self.source)) as old:
            old.execute("PRAGMA journal_mode=WAL")
            old.execute("PRAGMA wal_autocheckpoint=0")
            old.execute("INSERT INTO products(series) VALUES ('wal-only')")
            old.commit()
            self.assertGreater(self.source.with_suffix(".db-wal").stat().st_size, 0)
            before = file_sha256(self.source)
            self.assertTrue(self.choose(QMessageBox.StandardButton.Yes))
            self.assertEqual(file_sha256(self.source), before)
            self.assertEqual(old.execute("PRAGMA user_version").fetchone()[0], 4)
        with closing(sqlite3.connect(self.target)) as trial:
            self.assertEqual(trial.execute("SELECT count(*) FROM products WHERE series='wal-only'").fetchone()[0], 1)
