"""Compare monetary and quantity facts by original record ID, without SQLite coercion."""
import json
from contextlib import closing
from itertools import zip_longest

from src.models.repositories import IMPORT_COLUMNS
from src.utils.tax import valid_tax_rate


MAX_INTEGER = 2**63 - 1
QUANTITIES = {"quantity", "quote_quantity", "remaining", "quantity_delta", "restock_quantity"}
FACT_COLUMNS = {
    table: tuple(field for field in columns if field.endswith("_cents") or field in QUANTITIES)
    for table, columns in IMPORT_COLUMNS.items()
}
FACT_COLUMNS = {table: fields for table, fields in FACT_COLUMNS.items() if fields}


def validate_facts(table, row):
    """The only nullable amounts represent mixed shipment costs and non-receipt requests."""
    for field in FACT_COLUMNS[table]:
        value = row.get(field)
        if value is None and field in row:
            if table == "shipment_snapshots" and field == "unit_cost_cents":
                continue
            if field == "allocated_cents" and row.get("operation") != "customer_receipt":
                continue
        minimum = 0
        if field in ("quantity", "quote_quantity"):
            minimum = 1
        elif field in ("balance_cents", "quantity_delta") or (
                table in ("payment_allocations", "supplier_payment_allocations") and field == "amount_cents"):
            minimum = -MAX_INTEGER - 1
        if (type(value) is not int or not minimum <= value <= MAX_INTEGER
                or (field == "quantity_delta" and value == 0)):
            unit = "整数分" if field.endswith("_cents") else "整数数量"
            raise ValueError(f"{table}#{row['id']} 的 {field} 缺失或不是有效{unit}")
    if table in ("quotes", "batches"):
        price, count = (("quote_price_cents", "quote_quantity") if table == "quotes"
                        else ("purchase_price_cents", "quantity"))
        if row[price] * row[count] > MAX_INTEGER:
            raise ValueError(f"{table}#{row['id']} 的总金额超出整数分范围")


def _rows(conn, table):
    fields = ",".join(FACT_COLUMNS[table])
    return conn.execute(f"SELECT id,{fields} FROM {table} ORDER BY id")


def _compare(table, expected, actual):
    for left, right in zip_longest(expected, actual):
        if left is None or right is None or left["id"] != right["id"]:
            raise ValueError(f"{table} 金额记录 ID 或数量不一致")
        for field in FACT_COLUMNS[table]:
            if type(left[field]) is not type(right[field]) or left[field] != right[field]:
                raise ValueError(f"{table}#{left['id']} 的 {field} 恢复前后不一致")


def verify_imported_facts(conn, payload):
    for table in FACT_COLUMNS:
        if table in payload:
            expected = sorted(payload[table], key=lambda row: row["id"])
            with closing(_rows(conn, table)) as actual:
                _compare(table, expected, actual)


def verify_copied_facts(source, target, *, version_only_upgrade=False):
    # Rollback may involve an older schema or an already inconsistent business
    # database. Compare its own schema and rows without requiring a clean report.
    def schema(conn):
        return list(map(tuple, conn.execute(
            "SELECT type,name,sql FROM sqlite_master ORDER BY type,name")))
    if (schema(source) != schema(target) or (not version_only_upgrade and
            source.execute("PRAGMA user_version").fetchone()[0] !=
            target.execute("PRAGMA user_version").fetchone()[0])):
        raise ValueError("复制前后数据库结构不一致")
    if version_only_upgrade:
        sql = "SELECT * FROM schema_migrations WHERE version<10 ORDER BY version"
        if list(map(tuple, source.execute(sql))) != list(map(tuple, target.execute(sql))):
            raise ValueError("迁移前后的旧版本记录不一致")
    for kind, name, _ in schema(source):
        if kind != "table" or (version_only_upgrade and name == "schema_migrations"):
            continue
        table = name.replace('"', '""')
        sql = f'SELECT * FROM "{table}" ORDER BY rowid'
        with closing(source.execute(sql)) as expected, closing(target.execute(sql)) as actual:
            for left, right in zip_longest(expected, actual):
                if left is None or right is None:
                    raise ValueError(f"{name} 复制前后记录数不一致")
                # Positional comparison avoids quadratic name lookups. SQLite
                # numeric equality alone would incorrectly equate 1 and 1.0.
                for index, (a, b) in enumerate(zip(left, right, strict=True)):
                    if type(a) is not type(b) or a != b:
                        field = left.keys()[index]
                        raise ValueError(f"{name}#{left[0]} 的 {field} 恢复前后不一致")


def verify_restore_types(conn):
    """SQLite backups also need checks beyond column affinity and integrity_check."""
    for table, fields in FACT_COLUMNS.items():
        columns = ",".join(fields)
        if table == "business_requests":
            columns += ",operation"
        with closing(conn.execute(f"SELECT id,{columns} FROM {table}")) as rows:
            for row in rows:
                validate_facts(table, dict(row))


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"JSON 字段重复：{key}")
        result[key] = value
    return result


def evidence_json(raw, decoder):
    # SQLite TEXT normally yields str. Preserve json.loads edge cases for
    # historical blobs, BOM and non-text inputs.
    if isinstance(raw, str) and not raw.startswith("\ufeff"):
        return decoder.decode(raw)
    return json.loads(raw, object_pairs_hook=unique_object)


def price_discrepancies(table, cents, quantity, raw, *, decoder=None):
    price, count = (("quote_price_cents", "quote_quantity") if table == "quotes"
                    else ("purchase_price_cents", "quantity"))
    try:
        record = evidence_json(raw, decoder or json.JSONDecoder(object_pairs_hook=unique_object))
        if not isinstance(record, dict):
            raise ValueError("应为对象")
    except (ValueError, TypeError) as exc:
        return [f"无法读取定价证据：{exc}"], ()
    expected = {price: cents, count: quantity}
    if type(cents) is int and type(quantity) is int:
        expected["total_cents"] = cents * quantity
    errors = []
    for key, actual in expected.items():
        if key not in record:
            continue
        value = record[key]
        minimum = 1 if key == count else 0
        if type(value) is not int or not minimum <= value <= MAX_INTEGER or value != actual:
            diff = f"，差额 {actual - value}" if type(value) is type(actual) is int else ""
            errors.append(f"{key} 当前为 {actual}，审计记录为 {value}{diff}")
    return errors, tuple(k for k in expected if k not in record)


def check_written_price(conn, table, number):
    price, count = (("quote_price_cents", "quote_quantity") if table == "quotes"
                    else ("purchase_price_cents", "quantity"))
    data = conn.execute(f"""
        SELECT r.{price}, r.{count}, a.after_json FROM {table} r
        JOIN audit_events a ON a.entity_type=? AND a.entity_id=r.id
        WHERE r.id=? AND a.action IN ('create','update','receive') ORDER BY a.id DESC LIMIT 1
    """, (table, number)).fetchone()
    if not data or any(price_discrepancies(table, *data)):
        raise ValueError(f"{table}#{number} 写入的定价证据与原单不符")


def inspect_prices(conn):
    """Read the latest price-setting event, ignoring later status and payment events."""
    issues, zeros, notes = [], [], []
    decoder = json.JSONDecoder(object_pairs_hook=unique_object)
    for table, label, price, count, actions in (
        ("quotes", "报价", "quote_price_cents", "quote_quantity", ("create", "update")),
        ("batches", "采购批次", "purchase_price_cents", "quantity", ("receive", "update")),
    ):
        rate = "r.tax_rate" if table == "quotes" else "NULL"
        rows = conn.execute(f"""
            SELECT r.id, r.{price}, r.{count}, {rate}, a.id, a.after_json
            FROM {table} r LEFT JOIN (
                SELECT entity_id, MAX(id) AS event_id FROM audit_events
                WHERE entity_type=? AND action IN (?,?) GROUP BY entity_id
            ) last ON last.entity_id=r.id
            LEFT JOIN audit_events a ON a.id=last.event_id
            ORDER BY r.id
        """, (table, *actions))
        for number, cents, quantity, tax, event, raw in rows:
            name = f"{label}#{number}"
            if (type(quantity) is not int or quantity <= 0 or
                    type(cents) is not int or cents < 0 or cents * quantity > MAX_INTEGER):
                issues.append(("PRICE_RANGE", table, number, f"{name} 单价或数量异常，单价 {cents} 分，数量 {quantity}"))
            if not valid_tax_rate(tax):
                issues.append(("TAX_RATE", table, number, f"{name} 的税率不在 0% 到 100% 之间"))
            if cents == 0:
                zeros.append(f"{name} 单价为 0 分，数量 {quantity}")
            if event is None:
                notes.append(f"{name} 缺少历史定价审计，原价未核实")
                continue
            errors, missing = price_discrepancies(table, cents, quantity, raw, decoder=decoder)
            if errors:
                issues.append(("PRICE_AUDIT", table, number, f"{name} 的审计 #{event} " + "；".join(errors)))
            if missing:
                notes.append(f"{name} 审计 #{event} 未记录 {'、'.join(missing)}，仅核对已有字段")
    for number, rate in conn.execute("SELECT id,default_tax_rate FROM customers WHERE default_tax_rate IS NOT NULL"):
        if not valid_tax_rate(rate):
            issues.append(("TAX_RATE", "customers", number, f"客户#{number} 的默认税率不在 0% 到 100% 之间"))
    # A shipment locks the original selling price. Only mixed-cost shipments lack
    # a single unit cost. Use historical allocations, never today's batch price.
    for number, shipment in conn.execute("""
        SELECT q.id, s.id
        FROM shipment_snapshots s JOIN quotes q ON q.id=s.quote_id
        LEFT JOIN shipment_allocations a ON a.shipment_snapshot_id=s.id
        GROUP BY s.id
        HAVING s.unit_sale_cents IS NOT q.quote_price_cents OR s.quantity IS NOT q.quote_quantity
            OR s.revenue_cents IS NOT s.unit_sale_cents*s.quantity
            OR COUNT(a.id)=0 OR s.cost_cents IS NOT SUM(a.unit_cost_cents*a.quantity)
            OR s.unit_cost_cents IS NOT CASE WHEN MIN(a.unit_cost_cents)=MAX(a.unit_cost_cents)
                                            THEN MIN(a.unit_cost_cents) END
    """):
        issues.append(("SHIPMENT_PRICE", "quotes", number,
                       f"报价#{number} 与出库快照 #{shipment} 的单价、数量或历史成本不一致"))
    return issues, tuple(zeros), notes
