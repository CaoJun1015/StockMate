"""Schema 10 compatibility interlock. Not an access-control boundary for file owners."""
from functools import lru_cache

from src.models.backup_contract import business_columns


def register_writer(conn, *, allowed=None):
    # Older StockMate connections do not supply this function. SQLite rejects
    # their DML at prepare time, even when the statement would affect no rows.
    # A handle opened before a review must not keep its former permission.
    conn.create_function("stockmate_writer_v10", 0, lambda: 10 if allowed is None or allowed() else 0)


@lru_cache(maxsize=1)
def guards():
    result = {}
    for table in business_columns():
        for operation in ("INSERT", "UPDATE", "DELETE"):
            name = f"stockmate_v10_{table}_{operation.lower()}"
            result[name] = (
                f'CREATE TRIGGER "{name}" BEFORE {operation} ON "{table}" '
                "BEGIN SELECT CASE WHEN stockmate_writer_v10() IS NOT 10 "
                "THEN RAISE(ABORT,'StockMate schema 10 writer required') END; END"
            )
    return result


def install_guards(conn):
    # Migrations call this only after all legacy data changes. Never use
    # IF NOT EXISTS: a conflicting object must abort the upgrade.
    for sql in guards().values():
        conn.execute(sql)


def check_guards(conn, *, exact=False):
    actual = dict(conn.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger'"))
    expected = guards()
    return (not exact or len(expected) == len(actual)) and all(
        actual.get(name) == sql for name, sql in expected.items()
    )
