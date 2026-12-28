"""Synthetic schema faults must fail before a restore confirmation is offered."""
from contextlib import closing
import sqlite3

from test_pending_regressions import _Base
from src.models.backup_contract import business_columns
from src.models.connection import DatabaseRestoreError
from src.models.queries import export_backup_data
from src.models.schema import CURRENT_SCHEMA_SQL, SCHEMA_VERSION
from src.models.schema_checks import structure_error
from src.models.write_guard import install_guards
from src.services.database_service import inspect_database_startup, prepare_database_restore, StartupMode


class SchemaContractTests(_Base):
    def candidate(self, name, old, new, extra=""):
        self.assertIn(old, CURRENT_SCHEMA_SQL)
        path = self.root / f"{name}.db"
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.executescript(CURRENT_SCHEMA_SQL.replace(old, new, 1))
            conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            conn.execute("INSERT INTO schema_migrations(version,name) VALUES(?, 'fixture')", (SCHEMA_VERSION,))
            install_guards(conn)
            if extra:
                conn.execute(extra)
        return path

    def test_bad_candidates_never_reach_confirmation(self):
        self.payments.receive_customer_payment(self.customer, 12345, self.day, account_id=self.account)
        before = export_backup_data(self.db)
        for case in [
            ("series", "series TEXT NOT NULL", "series INTEGER NOT NULL"),
            ("money", "amount_cents INTEGER NOT NULL,\n    entry_kind", "amount_cents TEXT NOT NULL,\n    entry_kind"),
            ("nullable", "ledger_entry_id INTEGER NOT NULL UNIQUE", "ledger_entry_id INTEGER UNIQUE"),
            ("pk", "id INTEGER PRIMARY KEY AUTOINCREMENT", "id INTEGER UNIQUE"),
            ("fk", "FOREIGN KEY (entry_id) REFERENCES ledger_entries(id),", ""),
            ("wrong_fk", "FOREIGN KEY (batch_id) REFERENCES batches(id)",
             "FOREIGN KEY (batch_id) REFERENCES products(id)"),
            ("unique", "idempotency_key TEXT NOT NULL UNIQUE", "idempotency_key TEXT NOT NULL"),
            ("partial", "WHERE reversal_of_id IS NOT NULL", "WHERE reversal_of_id<0"),
            ("check", "CHECK (quantity_delta != 0)", "/* CHECK (quantity_delta != 0) */"),
            ("guard", "", "", "DROP TRIGGER stockmate_v10_products_insert"),
            ("extra", "", "", "CREATE TRIGGER extra AFTER INSERT ON products "
                              "BEGIN UPDATE products SET series='错机型' WHERE id=new.id; END"),
        ]:
            with self.subTest(case=case[0]):
                source = self.candidate(*case)
                self.assertEqual(inspect_database_startup(source).mode, StartupMode.RECOVERY)
                with self.assertRaises(DatabaseRestoreError), prepare_database_restore(source, self.db):
                    self.fail("异常候选不应进入确认")
                self.assertEqual(export_backup_data(self.db), before)
        self.assertFalse(list(self.root.rglob("pre_restore_*.db")))

    def test_missing_id_in_every_business_table(self):
        for table in business_columns():
            with self.subTest(table=table), closing(sqlite3.connect(":memory:")) as conn:
                conn.executescript(CURRENT_SCHEMA_SQL)
                conn.execute(f'ALTER TABLE "{table}" RENAME COLUMN id TO unexpected')
                self.assertIsNotNone(structure_error(conn))

    def test_legacy_nullable_extra_columns_and_nonunique_query_index(self):
        source = self.candidate("legacy", "balance_cents INTEGER NOT NULL DEFAULT 0,",
                                "balance_cents INTEGER, extra TEXT,", "DROP INDEX idx_products_series")
        self.assertEqual(inspect_database_startup(source).mode, StartupMode.NORMAL)
        with prepare_database_restore(source, self.db) as plan:
            self.assertTrue(plan.report.is_clean)
