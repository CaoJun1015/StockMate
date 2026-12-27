"""Full-record contracts for ledger-era backups, independent of import projections."""
import sqlite3
from contextlib import closing
from decimal import Decimal
from functools import lru_cache
from itertools import zip_longest

from src.models.schema import CURRENT_SCHEMA_SQL


@lru_cache(maxsize=1)
def business_columns():
    # Resolve the shipped DDL, never a potentially damaged input database.
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.executescript(CURRENT_SCHEMA_SQL)
        return {
            name: {r[1]: (r[2], bool(r[3] or r[5]))
                   for r in conn.execute(f'PRAGMA table_info("{name}")')}
            for name, in conn.execute("SELECT name FROM sqlite_master WHERE type='table' "
                                      "AND name NOT IN ('sqlite_sequence','schema_migrations')")
        }


# First schema that exported each additional table. Schema 4 introduced
# full ledger backups. Schema 0–3 have a different (sometimes joined) layout.
_ADDED = {
    "shipment_allocations": 5, "inventory_movements": 5, "sales_return_allocations": 6,
    "payment_refund_allocations": 7, "operation_logs": 7, "price_snapshots": 7,
    "price_snapshot_items": 7, "business_requests": 8, "sn_attribution_reviews": 9,
}


def validate_records(payload, version=10):
    contract = {table: fields for table, fields in business_columns().items()
                if _ADDED.get(table, 4) <= version}
    if payload.keys() != contract.keys():
        raise ValueError("备份表缺失或未知：" + "、".join(sorted(payload.keys() ^ contract.keys())))
    for table, fields in contract.items():
        for index, row in enumerate(payload[table], 1):
            where = f"{table} 第 {index} 行 #{row.get('id')}"
            if row.keys() != fields.keys():
                raise ValueError(where + " 缺失或未知字段：" + "、".join(sorted(row.keys() ^ fields.keys())))
            for key, (kind, required) in fields.items():
                value = row[key]
                if value is None:
                    if required:
                        raise ValueError(f"{where} 的 {key} 不允许为空")
                    continue
                if kind == "INTEGER":
                    valid = type(value) is int and -2**63 <= value < 2**63
                elif kind == "REAL":
                    valid = type(value) in (Decimal, int, float) and 0 <= value <= 1
                    if valid and isinstance(value, Decimal):
                        valid = Decimal(str(float(value))) == value
                else:
                    valid = type(value) is str
                if not valid:
                    raise ValueError(f"{where} 的 {key} 类型或范围不符，应为 {kind}")


def verify_import(conn, payload):
    for table in payload:
        fields = business_columns()[table]
        expected = sorted(payload[table], key=lambda row: row["id"])
        columns = ",".join(f'src."{field}"' for field in fields)
        with closing(conn.execute(f'SELECT {columns} FROM "{table}" AS src ORDER BY src.id')) as rows:
            for left, right in zip_longest(expected, rows):
                if left is None or right is None or left["id"] != right["id"]:
                    raise ValueError(f"{table} 恢复前后记录 ID 不一致")
                for (key, (kind, _)), actual in zip(fields.items(), right, strict=True):
                    value = left[key]
                    if kind == "REAL" and value is not None:
                        value = float(value)
                    if type(value) is not type(actual) or value != actual:
                        raise ValueError(f"{table}#{left['id']} 的 {key} 恢复前后不一致")
