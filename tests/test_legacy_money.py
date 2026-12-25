"""Replay the actual schema 2 table definitions with legacy nullable cents columns."""
import ast
from contextlib import closing
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from src.models import migrations
from src.models.connection import database_version_and_integrity, file_sha256
from src.models.schema import SCHEMA_VERSION


class LegacyMoneyTests(TestCase):
    @classmethod
    def setUpClass(cls):
        source = subprocess.check_output(["git", "show", "5911631:src/models/schema.py"])
        constants = {n.targets[0].id: ast.literal_eval(n.value) for n in ast.parse(source).body
                     if isinstance(n, ast.Assign)}
        assert constants["SCHEMA_VERSION"] == 2
        # The old ALTER TABLE route created nullable columns on existing tables.
        schema = constants["CURRENT_SCHEMA_SQL"]
        for column in ("purchase_price_cents", "quote_price_cents", "received_amount_cents",
                       "amount_cents", "balance_cents"):
            schema = re.sub(rf"\b{column} INTEGER NOT NULL(?: DEFAULT 0)?,", f"{column} INTEGER,",
                            schema, count=2 if column == "balance_cents" else 1)
        cls.sql = schema

    def seed(self, balances):
        folder = self.enterContext(TemporaryDirectory(dir="."))
        db = Path(folder).resolve() / "legacy.db"
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.executescript(self.sql)
            conn.execute("PRAGMA user_version=2")
            conn.executemany("INSERT INTO customers(name,balance,balance_cents) VALUES ('测试',?,?)",
                             balances)
        return db

    def snapshot(self, db):
        with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
            self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])
            return list(conn.iterdump())

    def check_backup(self, backup, before):
        self.assertEqual(database_version_and_integrity(backup.path), (2, "ok"))
        self.assertEqual(file_sha256(backup.path), backup.sha256)
        self.assertEqual(self.snapshot(backup.path), before)

    def test_exact_replay_and_retry(self):
        for rows, expected in [
            ([(0.01, None)], [1]), ([(0.0, None)], [0]), ([(0.01, 1)], [1]), ([(None, 0)], [0]),
            ([(0.01, None), (-0.01, None)], [1, -1]),
            ([(0.01, 1), (-0.009999999998, None), (12.34, None)], [1, -1, 1234]),
        ]:
            with self.subTest(rows=rows):
                db = self.seed(rows)
                before = self.snapshot(db)
                self.check_backup(migrations.migrate_database(db), before)
                self.assertEqual(database_version_and_integrity(db), (SCHEMA_VERSION, "ok"))
                with closing(sqlite3.connect(db)) as conn:
                    self.assertEqual(conn.execute("SELECT balance_cents,typeof(balance_cents) "
                                                 "FROM customers ORDER BY id").fetchall(),
                                     [(value, "integer") for value in expected])
                after = self.snapshot(db)
                self.assertIsNone(migrations.migrate_database(db))
                self.assertEqual(self.snapshot(db), after)

    def test_all_money_columns_and_quote_amounts(self):
        db = self.seed([(0, 0)])
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("INSERT INTO suppliers(name,balance) VALUES ('样本',-0.75)")
            conn.execute("INSERT INTO products(series) VALUES ('样本')")
            conn.execute("INSERT INTO batches(product_id,purchase_price,quantity,remaining,date) "
                         "VALUES (1,12.34,1,1,'2026-01-01')")
            conn.execute("INSERT INTO quotes(batch_id,customer_id,quote_price,received_amount,quote_date) "
                         "VALUES (1,1,50.13,0.42,'2026-01-01')")
            conn.execute("INSERT INTO payments(quote_id,customer_id,type,amount,pay_date) "
                         "VALUES (1,1,'receivable',0.42,'2026-01-01')")
            conn.execute("INSERT INTO payment_allocations(payment_id,quote_id,amount_cents) VALUES (1,1,42)")
        before = self.snapshot(db)
        self.check_backup(migrations.migrate_database(db), before)
        with closing(sqlite3.connect(db)) as conn:
            self.assertEqual(conn.execute(
                "SELECT purchase_price_cents,quote_price_cents,received_amount_cents,p.amount_cents,"
                "s.balance_cents,a.amount_cents FROM batches,quotes,payments p,suppliers s,payment_allocations a"
            ).fetchall(), [(1234, 5013, 42, 42, -75, 42)])

    def assert_rollback(self, db):
        before = self.snapshot(db)
        with self.assertRaises(migrations.DatabaseMigrationError) as failure:
            migrations.migrate_database(db)
        self.assertEqual(failure.exception.rollback_status, "活动迁移事务已回滚")
        self.assertEqual(database_version_and_integrity(db), (2, "ok"))
        self.assertEqual(self.snapshot(db), before)
        self.check_backup(failure.exception.backup, before)

    def test_invalid_or_unproven_values_roll_back(self):
        for row in [(0.01, 2), (0.011, None), (None, None), (None, 1), ("无效", None), (0.01, 1.5)]:
            with self.subTest(row=row):
                self.assert_rollback(self.seed([(0.30, 30), row]))

    def test_incomplete_schema_cannot_overwrite_conflicting_cents(self):
        db = self.seed([(0.01, 2), (0.02, 1)])
        with closing(sqlite3.connect(db)) as conn:
            conn.execute("ALTER TABLE customers DROP COLUMN default_tax_rate")
        self.assert_rollback(db)

    def test_migration_process_exit_preserves_source_and_allows_retry(self):
        # Leave a real open SQLite transaction behind in a disposable child process.
        script = """
import os
import sys
from src.models import migrations

step, path = sys.argv[1:]
original = getattr(migrations, step)
def interrupt(conn):
    original(conn)
    if conn.in_transaction:
        os._exit(86)
setattr(migrations, step, interrupt)
migrations.migrate_database(path)
"""
        for step in ("_migrate_v2_to_v3", "_migrate_v6_to_v7"):
            with self.subTest(step=step):
                values = list(range(-1000, 1001))
                db = self.seed([(n / 100, None if n % 3 else n) for n in values])
                before = self.snapshot(db)
                child = subprocess.run([sys.executable, "-B", "-c", script, step, str(db)], timeout=45)
                self.assertEqual(child.returncode, 86)
                # Open normally first to allow SQLite journal recovery.
                with closing(sqlite3.connect(db)) as conn:
                    self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone(), ("ok",))
                self.assertEqual(database_version_and_integrity(db), (2, "ok"))
                self.assertEqual(self.snapshot(db), before)
                first, = (db.parent / "backup").glob("pre_migration*.db")
                self.assertEqual(self.snapshot(first), before)
                digest = file_sha256(first)
                retry = migrations.migrate_database(db)
                self.check_backup(retry, before)
                self.assertNotEqual(retry.path, first)
                self.assertEqual(file_sha256(first), digest)
                self.assertEqual(database_version_and_integrity(db), (SCHEMA_VERSION, "ok"))
                with closing(sqlite3.connect(db)) as conn:
                    rows = conn.execute("SELECT balance_cents FROM customers ORDER BY id")
                    self.assertEqual([row[0] for row in rows], values)
                self.assertIsNone(migrations.migrate_database(db))

    def test_equal_and_opposite_changes_after_conversion_are_rejected(self):
        db = self.seed([(0.01, None), (-0.01, None)])
        original = migrations._migrate_v2_to_v3

        def corrupt(conn):
            original(conn)
            conn.execute("UPDATE customers SET balance_cents=-balance_cents")

        with patch.object(migrations, "_migrate_v2_to_v3", corrupt):
            self.assert_rollback(db)
