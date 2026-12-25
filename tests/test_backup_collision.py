"""Backup publication must not depend on the resolution of the system clock."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest import TestCase
from unittest.mock import patch

from src.models.connection import create_backup, file_sha256
from src.models.database_overview import read_overview
from src.models.migrations import migrate_database
from src.services.data_safety import backup_metadata, check_backup_file, previous_regular_backup
from src.services.party_service import CustomerService


class BackupCollisionTests(TestCase):
    def setUp(self):
        folder = TemporaryDirectory(dir=".")
        self.addCleanup(folder.cleanup)
        self.db = Path(folder.name).resolve() / "diaohuo.db"
        migrate_database(self.db)
        clock = patch("src.models.connection.datetime", wraps=datetime)
        clock.start().now.return_value = datetime(2026, 12, 16, 12, 0, 0, 999999)
        self.addCleanup(clock.stop)

    def test_distinct_snapshots_and_safety_backups(self):
        prefixes = ("diaohuo_backup", "pre_restore", "pre_migration_v1.17", "pre_historical_repair")
        before = [create_backup(self.db, prefix=p) for p in prefixes]
        CustomerService(self.db).create(name="样本客户")
        for prefix, first in zip(prefixes, before):
            with self.subTest(prefix=prefix):
                second = create_backup(self.db, prefix=prefix)
                self.assertNotEqual(first.path, second.path)
                self.assertEqual(read_overview(first.path).customers, 0)
                self.assertEqual(read_overview(second.path).customers, 1)
                for info in (first, second):
                    self.assertTrue(backup_metadata(info.path)[2])
                    self.assertEqual(check_backup_file(info.path, info.sha256), info.sha256)

    def test_rotation_after_names_expire(self):
        safe = create_backup(self.db, prefix="pre_restore", retain=False)
        manual = safe.path.parent / "diaohuo_backup_manual.db"
        manual.write_bytes(b"keep")
        backups = [create_backup(self.db) for _ in range(35)]
        self.assertEqual(len({b.path for b in backups}), 35)
        expected = {b.path for b in backups[-30:]} | {safe.path, manual}
        self.assertEqual(set(safe.path.parent.glob("*.db")), expected)
        self.assertEqual(manual.read_bytes(), b"keep")
        self.assertEqual(previous_regular_backup(self.db), backups[-1])
        self.assertEqual(file_sha256(safe.path), safe.sha256)

    def test_stale_directory_scan_and_orphan_wal(self):
        first = create_backup(self.db)
        orphan = first.path.with_name("diaohuo_backup_20261216_120001_000000.db-wal")
        orphan.write_bytes(b"reserved")
        CustomerService(self.db).create(name="新客户")
        # Simulate another writer publishing the first copy just after our scan.
        with patch("src.models.connection._dated_backups", return_value=()):
            second = create_backup(self.db, retain=False)
        self.assertEqual(second.path.name, "diaohuo_backup_20261216_120001_000001.db")
        self.assertEqual(orphan.read_bytes(), b"reserved")
        self.assertEqual(file_sha256(first.path), first.sha256)
        self.assertEqual(read_overview(second.path).customers, 1)

    def test_concurrent_publication(self):
        ready = Barrier(4, timeout=15)

        def backup(_):
            ready.wait()
            return create_backup(self.db)

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(backup, range(4)))
        self.assertEqual(len({b.path for b in results}), 4)
        for info in results:
            self.assertEqual(check_backup_file(info.path, info.sha256), info.sha256)

    def test_hash_failure_never_publishes_or_rotates(self):
        first = create_backup(self.db)
        CustomerService(self.db).create(name="新客户")
        with patch("src.models.connection.MAX_BACKUPS", 1), \
                patch("src.models.connection.file_sha256", side_effect=OSError("hash failed")), \
                self.assertRaisesRegex(OSError, "hash failed"):
            create_backup(self.db)
        self.assertEqual(list(first.path.parent.iterdir()), [first.path])
        self.assertEqual(file_sha256(first.path), first.sha256)
