"""Transactional schema migrations for existing databases."""

from __future__ import annotations

import json
import math
from contextlib import closing
from src.models.amount_checks import verify_copied_facts
from src.models.backup_contract import business_columns
from src.models.write_guard import check_guards, install_guards
import sqlite3
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

from src.diagnostics import phase
from src.models.connection import BackupInfo, connect, create_backup, file_sha256
from src.models.schema import BUSINESS_REQUEST_SCHEMA, CURRENT_SCHEMA_SQL, SCHEMA_VERSION


class DatabaseMigrationError(RuntimeError):
    def __init__(self, message: str, backup: BackupInfo | None = None):
        super().__init__(message)
        self.backup = backup
        self.rollback_status = None


class NewerDatabaseError(DatabaseMigrationError):
    def __init__(self, path, actual):
        self.actual = actual
        super().__init__(f"数据库 {Path(path).resolve()} 的 schema 为 {actual}，程序支持 {SCHEMA_VERSION}。请安装支持此数据库版本的新版。")


def check_supported_schema(path):
    if Path(path).exists():
        conn = connect(path, read_only=True)
        try:
            actual = conn.execute("PRAGMA user_version").fetchone()[0]
            if actual > SCHEMA_VERSION:
                raise NewerDatabaseError(path, actual)
            return actual
        finally:
            conn.close()


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone() is not None


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')}


def _add_column(conn: sqlite3.Connection, table: str, definition: str) -> None:
    name = definition.split()[0]
    if name not in _columns(conn, table):
        conn.execute(f'ALTER TABLE "{table}" ADD COLUMN {definition}')


def _to_cents(value: object, table: str, record_id: int, column: str) -> int:
    if not isinstance(value, (int, float)) or not math.isfinite(value):
        raise DatabaseMigrationError(f"{table}#{record_id} 的 {column} 缺失或不合法，无法核定金额")
    decimal = Decimal(str(value))
    cents = decimal * 100
    rounded = cents.quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    # Legacy REAL values may contain tiny IEEE-754 noise (for example
    # -0.009999999998 instead of -0.01).  Reject real sub-cent data while
    # accepting differences smaller than one millionth of a cent.
    if abs(cents - rounded) > Decimal("0.000001"):
        raise DatabaseMigrationError(
            f"{table}#{record_id} 的 {column} 超过两位小数，拒绝静默舍入"
        )
    return int(rounded)


def _backfill_money(
    conn: sqlite3.Connection,
    table: str,
    source: str,
    target: str,
) -> None:
    for row in conn.execute(f'SELECT id, "{source}" FROM "{table}" WHERE "{target}" IS NULL'):
        conn.execute(
            f'UPDATE "{table}" SET "{target}"=? WHERE id=?',
            (_to_cents(row[1], table, row[0], source), row[0]),
        )


def _ensure_legacy_compatibility_columns(conn: sqlite3.Connection) -> None:
    """Bring databases from any pre-v1.13 application release to one baseline."""
    for definition in (
        "remark TEXT",
        "supplier_id INTEGER",
        "sn_list TEXT",
    ):
        _add_column(conn, "batches", definition)
    for definition in (
        "paid TEXT",
        "quote_quantity INTEGER NOT NULL DEFAULT 1",
        "status TEXT NOT NULL DEFAULT '待确认'",
        "received_amount REAL NOT NULL DEFAULT 0",
        "sn_list TEXT",
        "tax_rate REAL DEFAULT NULL",
        "purchase_tax_inclusive INTEGER NOT NULL DEFAULT 0",
        "quote_tax_inclusive INTEGER NOT NULL DEFAULT 0",
    ):
        _add_column(conn, "quotes", definition)
    for definition in (
        "balance REAL NOT NULL DEFAULT 0",
        "default_tax_rate REAL DEFAULT NULL",
    ):
        _add_column(conn, "customers", definition)
    _add_column(conn, "suppliers", "balance REAL NOT NULL DEFAULT 0")

    conn.execute("""
        CREATE TABLE IF NOT EXISTS operation_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            operation TEXT NOT NULL,
            table_name TEXT NOT NULL,
            record_id INTEGER,
            description TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS price_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            import_date TEXT NOT NULL,
            item_count INTEGER DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS price_snapshot_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            snapshot_id INTEGER NOT NULL,
            series TEXT,
            cpu TEXT,
            ram TEXT,
            storage TEXT,
            gpu TEXT,
            note TEXT,
            norm_key TEXT,
            FOREIGN KEY (snapshot_id) REFERENCES price_snapshots(id) ON DELETE CASCADE
        )
    """)


def _needs_v2_schema_repair(conn: sqlite3.Connection) -> bool:
    required = {
        "products": {"deleted_at", "deleted_reason"},
        "batches": {
            "remark", "supplier_id", "sn_list", "purchase_price_cents",
            "deleted_at", "deleted_reason",
        },
        "quotes": {
            "paid", "quote_quantity", "status", "received_amount", "sn_list",
            "tax_rate", "purchase_tax_inclusive", "quote_tax_inclusive",
            "quote_price_cents", "received_amount_cents", "deleted_at", "deleted_reason",
        },
        "customers": {
            "balance", "balance_cents", "default_tax_rate", "deleted_at", "deleted_reason",
        },
        "suppliers": {"balance", "balance_cents", "deleted_at", "deleted_reason"},
        "payments": {
            "amount_cents", "entry_kind", "reversal_of_id", "supersedes_id",
        },
    }
    missing_columns = any(
        not columns.issubset(_columns(conn, table)) for table, columns in required.items()
    )
    missing_tables = any(
        not _table_exists(conn, table)
        for table in ("payment_allocations", "audit_events", "schema_migrations")
    )
    return missing_columns or missing_tables


LEGACY_MONEY_COLUMNS = (
    ("batches", "purchase_price", "purchase_price_cents"),
    ("quotes", "quote_price", "quote_price_cents"),
    ("quotes", "received_amount", "received_amount_cents"),
    ("payments", "amount", "amount_cents"),
    ("customers", "balance", "balance_cents"),
    ("suppliers", "balance", "balance_cents"),
)


def _validate_v2_money(conn: sqlite3.Connection) -> None:
    """Refuse to discard a legacy REAL value that differs from its cents value."""
    problems: list[str] = []
    for table, source, target in LEGACY_MONEY_COLUMNS:
        if source not in _columns(conn, table) or target not in _columns(conn, table):
            problems.append(f"{table}.{source}/{target} 缺失")
            continue
        _backfill_money(conn, table, source, target)
        for row in conn.execute(f'SELECT id,"{source}","{target}" FROM "{table}"'):
            # Old nullable REAL columns could be empty alongside an explicit
            # integer zero. Preserve that zero, but never infer it from two NULLs.
            if row[source] is None and type(row[target]) is int and row[target] == 0:
                continue
            expected = _to_cents(row[source], table, row["id"], source)
            if type(row[target]) is not int or expected != row[target]:
                problems.append(
                    f"{table}#{row['id']} {source}={row[source]!r}，"
                    f"{target}={row[target]!r}"
                )
                if len(problems) >= 20:
                    break
        if len(problems) >= 20:
            break
    if problems:
        raise DatabaseMigrationError(
            "REAL/整数分金额不一致，拒绝删除旧字段：\n" + "\n".join(problems)
        )


def _migrate_v2_to_v3(conn: sqlite3.Connection) -> None:
    """Drop legacy REAL money columns; SQLite performs a transactional rebuild."""
    _validate_v2_money(conn)
    for table, source, _ in LEGACY_MONEY_COLUMNS:
        conn.execute(f'ALTER TABLE "{table}" DROP COLUMN "{source}"')

    for statement in (
        "CREATE INDEX IF NOT EXISTS idx_audit_time ON audit_events(created_at)",
        "CREATE INDEX IF NOT EXISTS idx_audit_action ON audit_events(action)",
    ):
        conn.execute(statement)


def _verify_v3_schema(conn: sqlite3.Connection) -> None:
    forbidden = [
        f"{table}.{column}"
        for table, column in (
            ("batches", "purchase_price"),
            ("quotes", "quote_price"),
            ("quotes", "received_amount"),
            ("payments", "amount"),
            ("customers", "balance"),
            ("suppliers", "balance"),
        )
        if column in _columns(conn, table)
    ]
    if forbidden:
        raise DatabaseMigrationError(
            "schema v3 仍包含旧金额字段: " + ", ".join(forbidden)
        )
    required = {
        "batches": {"purchase_price_cents"},
        "quotes": {"quote_price_cents", "received_amount_cents"},
        "payments": {"amount_cents", "entry_kind", "reversal_of_id", "supersedes_id"},
        "customers": {"balance_cents"},
        "suppliers": {"balance_cents"},
    }
    missing = [
        f"{table}.{column}"
        for table, columns in required.items()
        for column in columns
        if column not in _columns(conn, table)
    ]
    if missing:
        raise DatabaseMigrationError("schema v3 缺少字段: " + ", ".join(missing))


def _execute_current_schema(conn: sqlite3.Connection) -> None:
    """Execute the idempotent schema without sqlite3.executescript implicit commits."""
    for statement in CURRENT_SCHEMA_SQL.split(";"):
        statement = statement.strip()
        if statement:
            conn.execute(statement)


def _migrate_v3_to_v4(conn: sqlite3.Connection) -> None:
    """Add the operating ledger while leaving historical business rows untouched."""
    _execute_current_schema(conn)
    _add_column(
        conn,
        "payments",
        "account_id INTEGER REFERENCES ledger_accounts(id)",
    )


def _verify_v4_schema(conn: sqlite3.Connection) -> None:
    _verify_v3_schema(conn)
    required_tables = {
        "finance_settings",
        "ledger_accounts",
        "finance_categories",
        "ledger_entries",
        "ledger_lines",
        "shipment_snapshots",
        "supplier_payment_allocations",
        "sales_returns",
        "purchase_returns",
    }
    missing_tables = sorted(
        table for table in required_tables if not _table_exists(conn, table)
    )
    if missing_tables:
        raise DatabaseMigrationError(
            "schema v4 missing tables: " + ", ".join(missing_tables)
        )
    if "account_id" not in _columns(conn, "payments"):
        raise DatabaseMigrationError("schema v4 missing payments.account_id")
    system_codes = {
        row["code"]
        for row in conn.execute(
            "SELECT code FROM ledger_accounts WHERE is_system=1"
        )
    }
    required_codes = {
        "AR",
        "AP",
        "INVENTORY",
        "SALES",
        "COGS",
        "EXPENSE",
        "OTHER_INCOME",
        "OWNER_EQUITY",
    }
    if not required_codes.issubset(system_codes):
        raise DatabaseMigrationError("schema v4 system ledger accounts are incomplete")


def _migrate_v4_to_v5(conn: sqlite3.Connection) -> None:
    """Add the inventory subledger and reconstruct all explainable history."""
    # Make the legacy unit-cost cache nullable. Mixed-cost shipments use the
    # exact aggregate cost plus allocation rows instead of a rounded unit cost.
    if _table_exists(conn, "shipment_snapshots"):
        unit_column = next(
            row for row in conn.execute("PRAGMA table_info(shipment_snapshots)")
            if row[1] == "unit_cost_cents"
        )
        if unit_column[3]:
            conn.execute("""
                CREATE TABLE shipment_snapshots_v5 (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    quote_id INTEGER NOT NULL UNIQUE,
                    shipped_date TEXT NOT NULL,
                    quantity INTEGER NOT NULL CHECK (quantity > 0),
                    unit_sale_cents INTEGER NOT NULL,
                    unit_cost_cents INTEGER,
                    revenue_cents INTEGER NOT NULL,
                    cost_cents INTEGER NOT NULL,
                    ledger_entry_id INTEGER NOT NULL UNIQUE,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (quote_id) REFERENCES quotes(id),
                    FOREIGN KEY (ledger_entry_id) REFERENCES ledger_entries(id)
                )
            """)
            conn.execute("""
                INSERT INTO shipment_snapshots_v5
                SELECT id,quote_id,shipped_date,quantity,unit_sale_cents,
                       unit_cost_cents,revenue_cents,cost_cents,ledger_entry_id,created_at
                FROM shipment_snapshots
            """)
            conn.execute("DROP TABLE shipment_snapshots")
            conn.execute("ALTER TABLE shipment_snapshots_v5 RENAME TO shipment_snapshots")

    _execute_current_schema(conn)

    # Every batch starts with one immutable receipt movement.
    for batch in conn.execute("SELECT * FROM batches ORDER BY id").fetchall():
        ledger = conn.execute(
            """SELECT id FROM ledger_entries
               WHERE event_type='inventory_receipt' AND source_type='batch'
                 AND source_id=CAST(? AS TEXT) ORDER BY id LIMIT 1""",
            (batch["id"],),
        ).fetchone()
        conn.execute(
            """INSERT OR IGNORE INTO inventory_movements(
                movement_date,movement_type,product_id,batch_id,quantity_delta,
                unit_cost_cents,total_cost_cents,source_type,source_id,
                ledger_entry_id,sn_list,idempotency_key
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                batch["date"], "purchase_receipt", batch["product_id"], batch["id"],
                batch["quantity"], batch["purchase_price_cents"],
                batch["quantity"] * batch["purchase_price_cents"], "batch",
                str(batch["id"]), ledger["id"] if ledger else None,
                batch["sn_list"] or "", f"batch:{batch['id']}:receipt",
            ),
        )

    # v4 supports one snapshot per quote and historically one batch per quote.
    for snapshot in conn.execute(
        """SELECT ss.*,q.batch_id,q.sn_list,b.product_id
           FROM shipment_snapshots ss
           JOIN quotes q ON q.id=ss.quote_id
           JOIN batches b ON b.id=q.batch_id ORDER BY ss.id"""
    ).fetchall():
        if snapshot["unit_cost_cents"] is None or snapshot["unit_cost_cents"] * snapshot["quantity"] != snapshot["cost_cents"]:
            raise DatabaseMigrationError(f"出库快照 #{snapshot['id']} 的历史单位成本与总成本不一致")
        allocation = conn.execute(
            "SELECT id FROM shipment_allocations WHERE shipment_snapshot_id=? AND batch_id=?",
            (snapshot["id"], snapshot["batch_id"]),
        ).fetchone()
        if allocation is None:
            allocation_id = conn.execute(
                """INSERT INTO shipment_allocations(
                    shipment_snapshot_id,batch_id,quantity,unit_cost_cents,cost_cents,sn_list
                ) VALUES (?,?,?,?,?,?)""",
                (
                    snapshot["id"], snapshot["batch_id"], snapshot["quantity"],
                    snapshot["unit_cost_cents"], snapshot["cost_cents"],
                    snapshot["sn_list"] or "",
                ),
            ).lastrowid
        else:
            allocation_id = allocation["id"]
        conn.execute(
            """INSERT OR IGNORE INTO inventory_movements(
                movement_date,movement_type,product_id,batch_id,quantity_delta,
                unit_cost_cents,total_cost_cents,source_type,source_id,
                shipment_allocation_id,ledger_entry_id,sn_list,idempotency_key
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                snapshot["shipped_date"], "sales_shipment", snapshot["product_id"],
                snapshot["batch_id"], -snapshot["quantity"],
                snapshot["unit_cost_cents"], snapshot["cost_cents"], "quote",
                str(snapshot["quote_id"]), allocation_id, snapshot["ledger_entry_id"],
                snapshot["sn_list"] or "", f"shipment-allocation:{allocation_id}",
            ),
        )

    for record in conn.execute(
        """SELECT sr.*,q.batch_id,b.product_id,ss.unit_cost_cents,sa.id allocation_id
           FROM sales_returns sr JOIN quotes q ON q.id=sr.quote_id
           JOIN batches b ON b.id=q.batch_id
           LEFT JOIN shipment_snapshots ss ON ss.quote_id=q.id
           LEFT JOIN shipment_allocations sa
             ON sa.shipment_snapshot_id=ss.id AND sa.batch_id=q.batch_id
           WHERE sr.restock_quantity>0 ORDER BY sr.id"""
    ).fetchall():
        if record["unit_cost_cents"] is None or record["cost_cents"] != record["unit_cost_cents"] * record["quantity"]:
            raise DatabaseMigrationError(f"销售退货 #{record['id']} 的成本无法与原出库快照核对")
        conn.execute(
            """INSERT OR IGNORE INTO inventory_movements(
                movement_date,movement_type,product_id,batch_id,quantity_delta,
                unit_cost_cents,total_cost_cents,source_type,source_id,
                shipment_allocation_id,ledger_entry_id,sn_list,idempotency_key
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                record["return_date"], "sales_return", record["product_id"],
                record["batch_id"], record["restock_quantity"],
                record["unit_cost_cents"],
                record["restock_quantity"] * record["unit_cost_cents"],
                "sales_return", str(record["id"]), record["allocation_id"],
                record["ledger_entry_id"], "", f"sales-return:{record['id']}:batch:{record['batch_id']}",
            ),
        )

    for record in conn.execute(
        """SELECT pr.*,b.product_id,b.purchase_price_cents
           FROM purchase_returns pr JOIN batches b ON b.id=pr.batch_id ORDER BY pr.id"""
    ).fetchall():
        conn.execute(
            """INSERT OR IGNORE INTO inventory_movements(
                movement_date,movement_type,product_id,batch_id,quantity_delta,
                unit_cost_cents,total_cost_cents,source_type,source_id,
                ledger_entry_id,sn_list,idempotency_key
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                record["return_date"], "purchase_return", record["product_id"],
                record["batch_id"], -record["quantity"], record["purchase_price_cents"],
                record["amount_cents"], "purchase_return", str(record["id"]),
                record["ledger_entry_id"], "", f"purchase-return:{record['id']}:inventory",
            ),
        )

    # Preserve unexplained legacy stock as an explicit, non-GL migration event.
    for batch in conn.execute("SELECT * FROM batches ORDER BY id").fetchall():
        calculated = int(conn.execute(
            "SELECT COALESCE(SUM(quantity_delta),0) FROM inventory_movements WHERE batch_id=?",
            (batch["id"],),
        ).fetchone()[0])
        delta = batch["remaining"] - calculated
        if delta:
            conn.execute(
                """INSERT INTO inventory_movements(
                    movement_date,movement_type,product_id,batch_id,quantity_delta,
                    unit_cost_cents,total_cost_cents,source_type,source_id,
                    sn_list,idempotency_key
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    batch["date"], "migration_adjustment", batch["product_id"],
                    batch["id"], delta, batch["purchase_price_cents"],
                    abs(delta) * batch["purchase_price_cents"], "migration_v5",
                    str(batch["id"]), "", f"migration-v5:batch:{batch['id']}:gap",
                ),
            )


def _migrate_v5_to_v6(conn: sqlite3.Connection) -> None:
    """Recover return allocations without changing stock or financial history."""
    _execute_current_schema(conn)
    for record in conn.execute("SELECT * FROM sales_returns ORDER BY id").fetchall():
        if conn.execute("SELECT 1 FROM sales_return_allocations WHERE sales_return_id=?",
                        (record["id"],)).fetchone():
            continue
        originals = {row["id"]: dict(row) for row in conn.execute(
            "SELECT sa.* FROM shipment_allocations sa JOIN shipment_snapshots ss "
            "ON ss.id=sa.shipment_snapshot_id WHERE ss.quote_id=?", (record["quote_id"],),
        )}
        event = conn.execute(
            "SELECT after_json FROM audit_events WHERE entity_type='sales_returns' "
            "AND entity_id=? AND action='create' ORDER BY id DESC LIMIT 1", (record["id"],),
        ).fetchone()
        try:
            items = json.loads(event[0]).get("allocations", []) if event else []
        except (ValueError, TypeError, AttributeError):
            items = []
        valid = bool(items) and all(
            isinstance(item, dict) and item.get("shipment_allocation_id") in originals
            and type(item.get("quantity")) is int and item["quantity"] > 0
            for item in items
        )
        if not valid or sum(item["quantity"] for item in items) != record["quantity"]:
            items = [dict(shipment_allocation_id=row["shipment_allocation_id"],
                          quantity=row["quantity_delta"], sn_list=row["sn_list"])
                     for row in conn.execute(
                         "SELECT * FROM inventory_movements WHERE source_type='sales_return' "
                         "AND source_id=? AND movement_type='sales_return'", (str(record["id"]),),
                     ) if row["shipment_allocation_id"] in originals]
        if sum(item["quantity"] for item in items) != record["quantity"]:
            if len(originals) != 1:
                # Missing cross-batch history cannot be guessed. Reconciliation
                # reports the gap and further returns on this quote are blocked.
                continue
            items = [dict(shipment_allocation_id=next(iter(originals)),
                          quantity=record["quantity"], sn_list="")]
        remaining_restock = record["restock_quantity"]
        for item in items:
            restocked = min(remaining_restock, item["quantity"])
            conn.execute(
                "INSERT INTO sales_return_allocations "
                "(sales_return_id,shipment_allocation_id,quantity,restock_quantity,sn_list) "
                "VALUES (?,?,?,?,?)",
                (record["id"], item["shipment_allocation_id"], item["quantity"],
                 restocked, item.get("sn_list", "")),
            )
            remaining_restock -= restocked


def _verify_v5_schema(conn: sqlite3.Connection) -> None:
    _verify_v4_schema(conn)
    for table in ("shipment_allocations", "inventory_movements"):
        if not _table_exists(conn, table):
            raise DatabaseMigrationError(f"schema v5 missing table: {table}")


def _verify_migrated_inventory(conn: sqlite3.Connection) -> None:
    mismatches = conn.execute(
        """SELECT b.id,b.remaining,COALESCE(SUM(im.quantity_delta),0) movement_balance
           FROM batches b LEFT JOIN inventory_movements im ON im.batch_id=b.id
           GROUP BY b.id HAVING b.remaining!=movement_balance LIMIT 10"""
    ).fetchall()
    if mismatches:
        detail = ", ".join(
            f"batch#{row['id']}={row['remaining']}/{row['movement_balance']}"
            for row in mismatches
        )
        raise DatabaseMigrationError("库存流水回建后不守恒: " + detail)


def _migrate_v6_to_v7(conn: sqlite3.Connection) -> None:
    """Track which payment supplied each cash refund; legacy rows stay unresolved."""
    _execute_current_schema(conn)


def _verify_v6_schema(conn: sqlite3.Connection) -> None:
    _verify_v5_schema(conn)
    if not _table_exists(conn, "sales_return_allocations"):
        raise DatabaseMigrationError("schema v6 missing sales_return_allocations")


def _migration_snapshot(conn: sqlite3.Connection, *, check_rows: bool = False) -> dict[str, int]:
    snapshot = {
        f"count:{table}": int(
            conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
        )
        for table in (
            "products",
            "batches",
            "customers",
            "suppliers",
            "quotes",
            "payments",
        )
        if _table_exists(conn, table)
    }
    for table, source, column in LEGACY_MONEY_COLUMNS:
        columns = _columns(conn, table)
        if check_rows and (source in columns or column in columns):
            # Legacy ALTER TABLE upgrades may have created the cents column
            # without populating it. Compare the same IDs before and after v3.
            yuan = f'"{source}"' if source in columns else "NULL"
            cents = f'"{column}"' if column in columns else "NULL"
            total = 0
            for row_id, old, value in conn.execute(f'SELECT id,{yuan},{cents} FROM "{table}"'):
                if value is None and source in columns:
                    value = _to_cents(old, table, row_id, source)
                if type(value) is not int:
                    raise DatabaseMigrationError(f"{table}#{row_id} 的 {column} 缺失或不是整数分")
                snapshot[f"row:{table}#{row_id}.{column}"] = value
                total += value
            snapshot[f"sum:{table}.{column}"] = total
        elif column in columns:
            snapshot[f"sum:{table}.{column}"] = int(
                conn.execute(
                    f'SELECT COALESCE(SUM("{column}"),0) FROM "{table}"'
                ).fetchone()[0]
            )
    return snapshot


def _verify_database_structure(
    conn: sqlite3.Connection,
    backup: BackupInfo | None,
) -> tuple[list[str], list[dict]]:
    _verify_v6_schema(conn)
    if not check_guards(conn):
        raise DatabaseMigrationError("schema 10 写入保护缺失或定义已变化，已停止使用", backup)
    if not conn.execute("SELECT 1 FROM schema_migrations WHERE version=?", (SCHEMA_VERSION,)).fetchone():
        raise DatabaseMigrationError("当前数据库缺少对应版本的迁移记录", backup)
    if not _table_exists(conn, "payment_refund_allocations"):
        raise DatabaseMigrationError("schema v7 missing payment_refund_allocations")
    request_columns = _columns(conn, "business_requests")
    required = {"id", "operation", "request_key", "input_json", "payment_id",
                "batch_id", "shipment_id", "sales_return_id", "purchase_return_id",
                "allocated_cents", "warnings_json"}
    if not required.issubset(request_columns):
        raise DatabaseMigrationError("schema v8 请求表结构不完整", backup)
    unique_keys = conn.execute("""
        SELECT 1 FROM pragma_index_list('business_requests') i
        WHERE i.[unique]=1 AND i.partial=0
          AND (SELECT COUNT(*) FROM pragma_index_info(i.name))=2
          AND EXISTS (SELECT 1 FROM pragma_index_info(i.name)
                      WHERE seqno=0 AND name='operation')
          AND EXISTS (SELECT 1 FROM pragma_index_info(i.name)
                      WHERE seqno=1 AND name='request_key')
    """).fetchone()
    if not unique_keys:
        raise DatabaseMigrationError("schema v8 请求键缺少唯一约束", backup)
    if not _table_exists(conn, "sn_attribution_reviews"):
        raise DatabaseMigrationError("schema v9 缺少 sn_attribution_reviews 表", backup)
    # A successful accounting check does not exercise every desktop query.
    # Compare against the shipped column set, allowing extra legacy columns.
    for table, fields in business_columns().items():
        missing = fields.keys() - _columns(conn, table)
        if missing:
            raise DatabaseMigrationError(f"业务表 {table} 缺少字段 {', '.join(sorted(missing))}", backup)
    check = conn.execute("PRAGMA integrity_check").fetchone()[0]
    if check != "ok":
        raise DatabaseMigrationError(f"迁移后完整性检查失败: {check}", backup)
    foreign_keys = conn.execute("PRAGMA foreign_key_check").fetchall()
    if foreign_keys:
        sample = ", ".join(
            f"{row['table']}#{row['rowid']}" for row in foreign_keys[:10]
        )
        raise DatabaseMigrationError(f"迁移后外键检查失败: {sample}", backup)
    return [check], [dict(row) for row in foreign_keys]


def _verify_database(conn: sqlite3.Connection, backup: BackupInfo | None) -> None:
    _verify_database_structure(conn, backup)
    _verify_migrated_inventory(conn)


def verify_current_database(conn: sqlite3.Connection) -> tuple[list[str], list[dict]]:
    if conn.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
        raise DatabaseMigrationError("数据库结构版本与当前程序不一致")
    return _verify_database_structure(conn, None)


def _migrate_legacy_to_v2(conn: sqlite3.Connection) -> None:
    required = {"products", "batches", "customers", "suppliers", "quotes", "payments"}
    missing = sorted(table for table in required if not _table_exists(conn, table))
    if missing:
        raise DatabaseMigrationError(f"旧数据库缺少必要表: {', '.join(missing)}")

    _ensure_legacy_compatibility_columns(conn)

    for table in ("products", "batches", "customers", "suppliers", "quotes"):
        _add_column(conn, table, "deleted_at TIMESTAMP")
        _add_column(conn, table, "deleted_reason TEXT")

    _add_column(conn, "batches", "purchase_price_cents INTEGER")
    _add_column(conn, "quotes", "quote_price_cents INTEGER")
    _add_column(conn, "quotes", "received_amount_cents INTEGER")
    _add_column(conn, "payments", "amount_cents INTEGER")
    _add_column(conn, "payments", "entry_kind TEXT NOT NULL DEFAULT 'payment'")
    _add_column(conn, "payments", "reversal_of_id INTEGER")
    _add_column(conn, "payments", "supersedes_id INTEGER")
    _add_column(conn, "customers", "balance_cents INTEGER")
    _add_column(conn, "suppliers", "balance_cents INTEGER")

    for table, source, target in LEGACY_MONEY_COLUMNS:
        _backfill_money(conn, table, source, target)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS payment_allocations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            payment_id INTEGER NOT NULL,
            quote_id INTEGER NOT NULL,
            amount_cents INTEGER NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (payment_id) REFERENCES payments(id),
            FOREIGN KEY (quote_id) REFERENCES quotes(id)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS audit_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            entity_type TEXT NOT NULL,
            entity_id INTEGER,
            action TEXT NOT NULL,
            before_json TEXT,
            after_json TEXT,
            reason TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

    if conn.execute("SELECT 1 FROM payment_allocations LIMIT 1").fetchone():
        # An unrelated missing column must never cause a second FIFO allocation.
        invalid = conn.execute("""
            SELECT a.id FROM payment_allocations a
            LEFT JOIN quotes q ON q.id=a.quote_id
            LEFT JOIN payments p ON p.id=a.payment_id
            WHERE q.id IS NULL OR p.id IS NULL OR p.type!='receivable'
               OR typeof(a.amount_cents)!='integer'
               OR p.customer_id IS NOT q.customer_id
               OR (p.quote_id IS NOT NULL AND p.quote_id!=q.id)
            LIMIT 1
        """).fetchone()
        difference = conn.execute("""
            SELECT q.id FROM quotes q LEFT JOIN payment_allocations a ON a.quote_id=q.id
            GROUP BY q.id HAVING q.received_amount_cents!=COALESCE(SUM(a.amount_cents),0)
            LIMIT 1
        """).fetchone()
        if invalid or difference:
            raise DatabaseMigrationError("已有收款分配与原报价不一致，已停止升级，未重排记录")
    else:
        _rebuild_missing_allocations(conn)
    for statement in (
        "CREATE INDEX IF NOT EXISTS idx_payments_customer ON payments(customer_id)",
        "CREATE INDEX IF NOT EXISTS idx_payments_supplier ON payments(supplier_id)",
        "CREATE INDEX IF NOT EXISTS idx_allocations_payment ON payment_allocations(payment_id)",
        "CREATE INDEX IF NOT EXISTS idx_allocations_quote ON payment_allocations(quote_id)",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_one_reversal_per_payment "
        "ON payments(reversal_of_id) WHERE reversal_of_id IS NOT NULL",
        "CREATE INDEX IF NOT EXISTS idx_audit_entity ON audit_events(entity_type, entity_id)",
    ):
        conn.execute(statement)


def _rebuild_missing_allocations(conn: sqlite3.Connection) -> None:
    quote_remaining: dict[int, int] = {
        row["id"]: row["received_amount_cents"]
        for row in conn.execute(
            "SELECT id, received_amount_cents FROM quotes ORDER BY quote_date, id"
        )
    }
    quotes_by_customer: dict[int, list[int]] = {}
    for row in conn.execute(
        "SELECT id, customer_id FROM quotes WHERE customer_id IS NOT NULL "
        "ORDER BY quote_date, id"
    ):
        quotes_by_customer.setdefault(row["customer_id"], []).append(row["id"])

    for payment in conn.execute(
        "SELECT id, quote_id, customer_id, amount_cents FROM payments "
        "WHERE type='receivable' AND entry_kind='payment' ORDER BY pay_date, id"
    ):
        remaining = payment["amount_cents"]
        candidates = (
            [payment["quote_id"]]
            if payment["quote_id"] is not None
            else quotes_by_customer.get(payment["customer_id"], [])
        )
        for quote_id in candidates:
            available = quote_remaining.get(quote_id, 0)
            if available <= 0:
                continue
            allocated = min(remaining, available)
            conn.execute(
                "INSERT INTO payment_allocations(payment_id, quote_id, amount_cents) "
                "VALUES (?,?,?)",
                (payment["id"], quote_id, allocated),
            )
            quote_remaining[quote_id] -= allocated
            remaining -= allocated
            if remaining == 0:
                break
        if remaining:
            raise DatabaseMigrationError(
                f"收款#{payment['id']} 有 {remaining} 分无法分配到历史报价"
            )

    unresolved = {qid: amount for qid, amount in quote_remaining.items() if amount}
    if unresolved:
        sample = ", ".join(f"quote#{qid}={amount}" for qid, amount in list(unresolved.items())[:5])
        raise DatabaseMigrationError(f"历史已收金额无法由流水完整解释: {sample}")


@phase("migration")
def migrate_database(db_path: str | Path, *, expected_original=None, validate=None,
                     isolated=False) -> BackupInfo | None:
    path = Path(db_path)
    backup: BackupInfo | None = None
    check_supported_schema(path)
    conn = connect(path)
    try:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise DatabaseMigrationError(
                f"数据库版本 {version} 高于程序支持的版本 {SCHEMA_VERSION}"
            )

        is_fresh = not _table_exists(conn, "products")
        if is_fresh:
            conn.execute("BEGIN IMMEDIATE")
            _execute_current_schema(conn)
            conn.execute(
                "INSERT OR REPLACE INTO schema_migrations(version, name) VALUES (?,?)",
                (SCHEMA_VERSION, f"fresh_schema_v{SCHEMA_VERSION}"),
            )
            conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            install_guards(conn)
            _verify_database(conn, None)
            conn.commit()
            return None

        if version < SCHEMA_VERSION:
            # Hold off writers while the backup reader and migration snapshot
            # inspect the same original rows. No schema/data changes precede them.
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute("PRAGMA user_version").fetchone()[0] != version:
                raise DatabaseMigrationError("等待升级期间版本已变化，请重新预检")
            if expected_original is not None:
                with closing(connect(expected_original, read_only=True)) as prior:
                    verify_copied_facts(prior, conn)
            backup = create_backup(path, prefix="pre_migration_v10", retain=False)
            if backup is None:
                raise DatabaseMigrationError("未生成迁移前安全备份，已停止升级")
            if file_sha256(backup.path) != backup.sha256:
                raise DatabaseMigrationError("升级前备份摘要不一致", backup)
            with closing(connect(backup.path, read_only=True)) as prior:
                verify_copied_facts(prior, conn)
            before = _migration_snapshot(conn, check_rows=version < 3)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version INTEGER PRIMARY KEY,
                    name TEXT NOT NULL,
                    applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            if version == 0:
                conn.execute(
                    "INSERT OR IGNORE INTO schema_migrations(version, name) VALUES (1,?)",
                    ("legacy_schema_validated",),
                )
            if version < 3:
                v3_cols = _columns(conn, "customers")
                if "balance" not in v3_cols and "balance_cents" in v3_cols:
                    raise DatabaseMigrationError(
                        f"数据库 schema 已是 v3+（无 REAL 金额列），但 user_version={version}。"
                        "请勿手动修改数据库版本号。"
                    )
            if version < 2:
                _migrate_legacy_to_v2(conn)
                conn.execute(
                    "INSERT OR REPLACE INTO schema_migrations(version, name) VALUES (2,?)",
                    ("cents_soft_delete_ledger",),
                )
            elif version < 3 and _needs_v2_schema_repair(conn):
                _migrate_legacy_to_v2(conn)
            if version < 3:
                _migrate_v2_to_v3(conn)
                conn.execute(
                    "INSERT OR REPLACE INTO schema_migrations(version, name) VALUES (3,?)",
                    ("integer_money_audit_ui",),
                )
            if version < 4:
                _migrate_v3_to_v4(conn)
                conn.execute(
                    "INSERT OR REPLACE INTO schema_migrations(version, name) VALUES (4,?)",
                    ("operating_finance_ledger",),
                )
            if version < 5:
                if version == 4:
                    _verify_v4_schema(conn)
                _migrate_v4_to_v5(conn)
                conn.execute(
                    "INSERT OR REPLACE INTO schema_migrations(version, name) VALUES (5,?)",
                    ("inventory_subledger_allocations",),
                )
            if version < 6:
                _migrate_v5_to_v6(conn)
                conn.execute(
                    "INSERT OR REPLACE INTO schema_migrations(version,name) VALUES (6,?)",
                    ("sales_return_allocations",),
                )
            if version < 7:
                _migrate_v6_to_v7(conn)
                conn.execute(
                    "INSERT OR REPLACE INTO schema_migrations(version,name) VALUES (7,?)",
                    ("payment_refund_allocations",),
                )
            if version < 8:
                conn.execute(BUSINESS_REQUEST_SCHEMA)
                conn.execute(
                    "INSERT INTO schema_migrations(version,name) VALUES (8,?)",
                    ("business_request_replay",),
                )
            if version < 9:
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS sn_attribution_reviews ("
                    " id INTEGER PRIMARY KEY AUTOINCREMENT,"
                    " sn TEXT NOT NULL,"
                    " product_id INTEGER NOT NULL REFERENCES products(id),"
                    " shipment_allocation_id INTEGER REFERENCES shipment_allocations(id),"
                    " attribution_kind TEXT NOT NULL CHECK (attribution_kind IN ('resale_chain','multi_model_reuse','legacy_split')),"
                    " releases_occupation INTEGER NOT NULL DEFAULT 0 CHECK (releases_occupation IN (0,1)),"
                    " basis TEXT NOT NULL,"
                    " impact_scope TEXT NOT NULL,"
                    " return_rule TEXT NOT NULL,"
                    " confirmed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,"
                    " UNIQUE(sn, product_id, shipment_allocation_id)"
                    ")"
                )
                conn.execute(
                    "INSERT INTO schema_migrations(version,name) VALUES (9,?)",
                    ("sn_attribution_reviews",),
                )
            if version < 10:
                conn.execute("INSERT INTO schema_migrations(version,name) VALUES (10,?)",
                             ("verified_business_writes",))
            conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            if version == 9:
                with closing(connect(backup.path, read_only=True)) as prior:
                    verify_copied_facts(prior, conn, version_only_upgrade=True)
            install_guards(conn)
            after = _migration_snapshot(conn, check_rows=version < 3)
            changed = {
                key: (value, after.get(key))
                for key, value in before.items()
                if after.get(key) != value
            }
            if changed:
                details = "；".join(
                    f"{key}: {values[0]} -> {values[1]}"
                    for key, values in sorted(changed.items())
                )
                raise DatabaseMigrationError(
                    f"迁移前后核心记录或金额不一致：{details}",
                    backup,
                )
            if isolated and version >= 9:
                _verify_database_structure(conn, backup)
            else:
                _verify_database(conn, backup)
            if validate:
                validate(conn)
            conn.commit()
            return backup

        _verify_database(conn, backup)
        return backup
    except Exception as exc:
        error = exc if isinstance(exc, DatabaseMigrationError) else DatabaseMigrationError(f"数据库迁移失败: {exc}", backup)
        if error.backup is None:
            error.backup = backup
        error.rollback_status = "当时没有活动事务，未执行回滚"
        if conn.in_transaction:
            try:
                conn.rollback()
                error.rollback_status = "活动迁移事务已回滚"
            except sqlite3.Error as rollback:
                error.rollback_status = "回滚失败，请核对安全备份"
                raise error from rollback
        if error is exc:
            raise
        raise error from exc
    finally:
        conn.close()


def rebuild_import_history(conn: sqlite3.Connection, source_version: int) -> None:
    """Reconstruct only history absent from an older backup format."""
    if source_version < 5:
        _migrate_v4_to_v5(conn)
    if source_version < 6:
        _migrate_v5_to_v6(conn)
    if source_version < 7:
        _migrate_v6_to_v7(conn)
