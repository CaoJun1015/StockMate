"""Read-only checks against the schema shipped by this build, never the candidate."""
from contextlib import closing
from functools import lru_cache
import re
import sqlite3

from src.models.backup_contract import business_columns
from src.models.schema import CURRENT_SCHEMA_SQL


# ALTER TABLE in the pre-ledger upgrade could not add NOT NULL to these
# existing columns. Values are still checked independently by reconciliation.
_LEGACY_NULLABLE = {
    ("customers", "balance_cents"), ("suppliers", "balance_cents"),
    ("batches", "purchase_price_cents"), ("quotes", "quote_price_cents"),
    ("quotes", "received_amount_cents"), ("payments", "amount_cents"),
}
_LEGACY_LINKS = {("batches", "supplier_id"), ("payments", "reversal_of_id"),
                 ("payments", "supersedes_id")}


def _tokens(sql):
    # SQLite exposes no PRAGMA for CHECK bodies or partial-index predicates.
    # Ignore comments and layout, but preserve quoted strings and parentheses.
    for token in re.findall(
        r"""'(?:''|[^'])*'|"(?:""|[^"])*"|`[^`]*`|\[[^\]]*\]|--[^\n]*|/\*.*?\*/|\w+|\S""",
        sql, re.S,
    ):
        if not token.startswith(("--", "/*")):
            yield token if token.startswith("'") else token.lower()


def _checks(sql):
    tokens = iter(_tokens(sql))
    for token in tokens:
        if token == "check" and next(tokens, None) == "(":
            depth, body = 1, []
            for part in tokens:
                depth += (part == "(") - (part == ")")
                if not depth:
                    break
                body.append(part)
            yield tuple(body)


def _unique_keys(conn, table):
    for _, name, unique, _, partial in conn.execute(f'PRAGMA index_list("{table}")'):
        if not unique:
            continue
        columns = conn.execute(
            "SELECT name,coll FROM pragma_index_xinfo(?) WHERE key=1 ORDER BY seqno", (name,)
        ).fetchall()
        predicate = ()
        if partial:
            sql, = conn.execute("SELECT sql FROM sqlite_master WHERE type='index' AND name=?", (name,)).fetchone()
            tokens = list(_tokens(sql))
            predicate = tuple(tokens[tokens.index("where") + 1:])
        yield tuple(tuple(row) for row in columns), predicate


def _links(conn, table):
    return {tuple(row[1:]) for row in conn.execute(f'PRAGMA foreign_key_list("{table}")')}


@lru_cache(maxsize=1)
def _constraints():
    with closing(sqlite3.connect(":memory:")) as reference:
        reference.executescript(CURRENT_SCHEMA_SQL)
        return {
            table: (_links(reference, table), set(_unique_keys(reference, table)), set(_checks(sql)))
            for table, sql in reference.execute("SELECT name,sql FROM sqlite_master WHERE type='table'")
            if table in business_columns()
        }


def structure_error(conn):
    tables = dict(conn.execute("SELECT name,sql FROM sqlite_master WHERE type='table'"))
    for table, fields in business_columns().items():
        columns = {row[1]: row for row in conn.execute(f'PRAGMA table_info("{table}")')}
        missing = fields.keys() - columns.keys()
        if missing:
            return f"业务表 {table} 缺少字段 {', '.join(sorted(missing))}"
        for field, (kind, required) in fields.items():
            _, _, actual, nonnull, _, pk = columns[field]
            if actual.upper() != kind:
                return f"{table}.{field} 类型不符，应为 {kind}"
            if pk != int(field == "id"):
                return f"{table}.{field} 主键定义不符"
            if required and not (nonnull or pk) and (table, field) not in _LEGACY_NULLABLE:
                return f"{table}.{field} 缺少非空约束"

        links, keys, checks = _constraints()[table]
        actual_links = _links(conn, table)
        for link in links - actual_links:
            field = link[2]
            if ((table, field) in _LEGACY_LINKS and not any(v[2] == field for v in actual_links)
                    and conn.execute("SELECT 1 FROM schema_migrations WHERE version=2").fetchone()):
                continue
            return f"{table}.{field} 外键定义不符"
        if not keys.issubset(_unique_keys(conn, table)):
            return f"{table} 缺少必要的唯一约束或唯一索引条件不符"
        if checks and not checks.issubset(_checks(tables[table])):
            return f"{table} 的 CHECK 约束缺失或已变化"
    return None
