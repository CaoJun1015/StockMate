"""Independent result and read-only checks for the four contact queries."""
from contextlib import closing
import json
import random
import sqlite3
from unittest.mock import patch

from src.models import connection, queries
from src.utils.matching import rank


def run(work, seed):
    assert __debug__
    rng = random.Random(seed)
    path = work/"往来 #1%.db"
    records = {}
    with closing(sqlite3.connect(path)) as db:
        for kind in ("customer", "supplier"):
            tax = ",default_tax_rate" if kind == "customer" else ""
            db.execute(f"CREATE TABLE {kind}s(id INTEGER PRIMARY KEY,name,wechat,qq,phone,note{tax},deleted_at)")
            records[kind] = []
            for i, name in enumerate(["张三", "Alice", "同名", "同名", "赵四", "已停用", "A_%'", "alice"], 1):
                row = dict(id=i, name=name, wechat=kind+str(i), qq=None, phone=str(rng.randrange(10000,99999)),
                           note=None if i%2 else "测试 Notes")
                if tax:
                    row["default_tax_rate"] = [None, .08, .13][i%3]
                db.execute(f"INSERT INTO {kind}s VALUES ("+",".join("?" for _ in range(len(row)+1))+")",
                           [*row.values(), "2026-10-01" if i == 6 else None])
                if i != 6:
                    records[kind].append(row)
        db.commit()

    initial = path.read_bytes()
    seen = []

    def readonly(db_path, *, read_only):
        assert read_only and db_path == path
        conn = connection.connect(db_path, read_only=True)
        seen.append(conn)
        return conn

    def check(kind, label, arg, fn, expected):
        seen.clear()
        try:
            result = fn(arg, db_path=path)
        except (sqlite3.OperationalError, sqlite3.ProgrammingError) as exc:
            result = [type(exc).__name__, str(exc)]
        assert len(seen) == 1
        try:
            seen[0].execute("SELECT 1")
        except sqlite3.ProgrammingError as exc:
            assert "closed" in str(exc)
        else:
            raise AssertionError("Leaked connection")
        if isinstance(expected, type):
            assert result[0] == expected.__name__
        else:
            assert result == expected, (kind,label,arg,result,expected)
            rows = result if isinstance(result, list) else [result] if result else []
            assert all(list(r) == list(records[kind][0]) for r in rows)
        print(json.dumps([kind,label,arg,result], ensure_ascii=False), file=out)

    with (work/"trace.jsonl").open("w", encoding="utf8") as out, patch.object(queries, "connect", readonly):
        for kind, listing, lookup in (("customer",queries.list_customers,queries.get_customer),
                                      ("supplier",queries.list_suppliers,queries.get_supplier)):
            rows = records[kind]
            for query in ("", None, "   ", "张三", "zs", "ALICE", "同名", "已停用", "测试 Notes",
                          "2", "A_%'", "' OR 1=1", "customer", "supplier", *(r["phone"] for r in rows)):
                matches = [r for r in rows if not query or rank(query, *(r[k] for k in
                           ("name","wechat","qq","phone","note","id"))) is not None]
                check(kind, "list", query, listing, sorted(matches,key=lambda r:r["name"]))
            for key in (None, -1, 0, *range(1,10), "1", "1 OR 1=1"):
                check(kind, "get", key, lookup, next((r for r in rows if str(r["id"]) == str(key)), None))
            check(kind, "binding", [], lookup, sqlite3.ProgrammingError)
            with patch.object(queries, "register_match", return_value=None):
                check(kind, "no matcher", "x", listing, sqlite3.OperationalError)
    assert path.read_bytes() == initial
