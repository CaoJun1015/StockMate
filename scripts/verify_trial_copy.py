"""Check an installed trial against the historical synthetic source, read-only."""
from contextlib import closing
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.models.connection import connect, database_version_and_integrity
from src.models.schema import SCHEMA_VERSION
from src.services.database_service import reconcile_database


def verify(source, target):
    assert database_version_and_integrity(source) == (4, "ok")
    assert database_version_and_integrity(target) == (SCHEMA_VERSION, "ok")
    assert reconcile_database(target).is_clean
    with closing(connect(source, read_only=True)) as old, closing(connect(target, read_only=True)) as new:
        for table in ("products", "batches", "quotes", "shipment_snapshots", "sales_returns",
                      "ledger_entries", "ledger_lines", "audit_events", "operation_logs"):
            sql = f"SELECT * FROM {table} ORDER BY id"
            original = old.execute(sql).fetchall()
            assert original and original == new.execute(sql).fetchall(), table
            print(f"{table}: {len(original)} rows preserved")


if __name__ == "__main__":
    verify(Path(sys.argv[1]), Path(sys.argv[2]))
