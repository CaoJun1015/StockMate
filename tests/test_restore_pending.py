"""Persistent protection for an unverified whole-database replacement."""
import json
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from src.models import connection as db
from src.models.queries import export_backup_data
from src.services import database_service as service
from src.services.data_safety import export_database_copy
from src.services.product_service import ProductService
from test_pending_regressions import _Base


class PendingRestoreTests(_Base):
    def setUp(self):
        super().setUp()
        self.target = self.root / "target.db"
        db.copy_database(self.db, self.target)
        ProductService(self.target).create(series="原店独有")
        self.before = export_backup_data(self.target)
        self.marker = db.pending_restore_path(self.target)
        self.enterContext(patch.object(service, "mkdtemp",
                                      side_effect=lambda **kw: tempfile.mkdtemp(dir=self.root, **kw)))

    def assert_stopped(self):
        assessment = service.inspect_database_startup(self.target)
        self.assertEqual(assessment.mode, service.StartupMode.RECOVERY)
        self.assertIsInstance(assessment.error, db.PendingRestore)
        with self.assertRaises(db.DatabaseWriteBlocked):
            db.connect(self.target)
        with self.assertRaises(db.DatabaseWriteBlocked):
            with db._allow_database_maintenance(self.target), db.transaction(self.target):
                self.fail("repair must not bypass pending restore")
        with self.assertRaises(db.DatabaseWriteBlocked):
            db.copy_database(self.db, self.target)
        with self.assertRaises(db.DatabaseWriteBlocked):
            service.restore_database(self.db, self.target)
        with self.assertRaises(db.DatabaseWriteBlocked):
            service.initialize_database(self.target)

    def test_truncated_marker_blocks_existing_connection_commit_and_new_writes(self):
        old = service.inspect_database_startup(self.target)
        with closing(db.connect(self.target)) as stale:
            with self.assertRaises(db.PendingRestore):
                with db.transaction(self.target) as conn:
                    conn.execute("UPDATE products SET note='未提交'")
                    self.marker.write_bytes(b"{")
            with self.assertRaises(sqlite3.IntegrityError):
                stale.execute("UPDATE products SET note='旧连接'")
        self.assert_stopped()
        with self.assertRaises(db.PendingRestore):
            service.finish_normal_startup(old)
        self.assertEqual(export_backup_data(self.target), self.before)
        ProductService(self.db).create(series="无关店正常")

    def test_missing_target_does_not_start_a_new_shop(self):
        self.target = self.root / "missing.db"
        db.pending_restore_path(self.target).touch()
        self.assert_stopped()
        with self.assertRaises(db.PendingRestore):
            service.require_unused_trial_target(self.target)
        with self.assertRaises(db.PendingRestore):
            export_database_copy(self.db, self.target)
        self.assertFalse(self.target.exists())

    def test_export_rechecks_before_rename_and_rotation_keeps_pending_file(self):
        empty = self.root / "other.db"

        def late_marker(path):
            db.pending_restore_path(empty).touch()
            return db.file_sha256(path)

        with patch("src.services.data_safety.file_sha256", late_marker), self.assertRaises(db.PendingRestore):
            export_database_copy(self.db, empty)
        self.assertFalse(empty.exists())
        keep = db.create_backup(self.db)
        db.pending_restore_path(keep.path).touch()
        with patch.object(db, "MAX_BACKUPS", 1):
            db.create_backup(self.db)
        self.assertEqual(db.file_sha256(keep.path), keep.sha256)

    def test_failure_to_flush_marker_preserves_original_and_forbids_replacement(self):
        with service.prepare_database_restore(self.db, self.target) as prepared:
            with patch.object(service.os, "fsync", side_effect=OSError("磁盘已满")), \
                    patch.object(service, "copy_database") as copy, \
                    self.assertRaises(service.RestoreRollbackError):
                service.apply_database_restore(prepared, self.target)
            copy.assert_not_called()
        self.assertTrue(prepared.staged.exists())
        self.assertEqual(export_backup_data(self.target), self.before)
        self.assert_stopped()

    def test_double_failure_keeps_evidence_even_with_healthy_replacement(self):
        clean, copy = service._require_clean_database, service.copy_database

        def fail_check(path):
            if path == self.target:
                raise ValueError("复核中断")
            return clean(path)

        def fail_rollback(source, destination):
            if destination == self.target:
                self.assertTrue(self.marker.exists())
                if source.name.startswith("pre_restore"):
                    raise OSError("回写失败")
            copy(source, destination)

        with patch.object(service, "_require_clean_database", fail_check), \
                patch.object(service, "copy_database", fail_rollback), \
                self.assertRaises(service.RestoreRollbackError) as error:
            service.restore_database(self.db, self.target)
        state = json.loads(self.marker.read_bytes())
        self.assertTrue(Path(state["staged"]).is_file())
        safety = error.exception.safety_backup
        self.assertEqual(state["safety_backup"]["sha256"], db.file_sha256(safety.path))
        self.assertEqual(export_backup_data(safety.path), self.before)
        self.assertEqual(export_backup_data(self.target), export_backup_data(self.db))
        self.assertTrue(service.reconcile_database(self.target).is_clean)
        self.assert_stopped()

    def test_marker_tampering_never_clears_unknown_outcome(self):
        clean = service._require_clean_database

        def changed(path):
            if path == self.target:
                self.marker.write_bytes(b"other")
            return clean(path)

        with patch.object(service, "_require_clean_database", changed), \
                self.assertRaises(service.RestoreRollbackError):
            service.restore_database(self.db, self.target)
        self.assertEqual(self.marker.read_bytes(), b"other")
        self.assert_stopped()

    def test_only_verified_rollback_or_success_reopens_target(self):
        clean = service._require_clean_database

        def fail_check(path):
            if path == self.target:
                raise ValueError("复核中断")
            return clean(path)

        with patch.object(service, "_require_clean_database", fail_check), \
                self.assertRaisesRegex(service.DatabaseRestoreError, "已还原"):
            service.restore_database(self.db, self.target)
        self.assertFalse(self.marker.exists())
        self.assertEqual(export_backup_data(self.target), self.before)
        self.assertEqual(service.inspect_database_startup(self.target).mode, service.StartupMode.NORMAL)
        service.restore_database(self.db, self.target)
        self.assertFalse(self.marker.exists())
        self.assertEqual(export_backup_data(self.target), export_backup_data(self.db))
        self.assertEqual(service.inspect_database_startup(self.target).mode, service.StartupMode.NORMAL)
