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


def verify_copied_facts(source, target):
    for table in FACT_COLUMNS:
        with closing(_rows(source, table)) as expected, closing(_rows(target, table)) as actual:
            _compare(table, expected, actual)


def verify_restore_types(conn):
    """SQLite backups also need checks beyond column affinity and integrity_check."""
    for table, fields in FACT_COLUMNS.items():
        columns = ",".join(fields)
        if table == "business_requests":
            columns += ",operation"
        with closing(conn.execute(f"SELECT id,{columns} FROM {table}")) as rows:
            for row in rows:
                validate_facts(table, dict(row))


def inspect_prices(conn):
    """Read the latest price-setting event, ignoring later status and payment events."""
    issues, zeros = [], []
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
                    (type(cents) is int and (cents < 0 or cents * quantity > MAX_INTEGER))):
                issues.append(("PRICE_RANGE", table, number, f"{name} 单价或数量异常，单价 {cents} 分，数量 {quantity}"))
            if not valid_tax_rate(tax):
                issues.append(("TAX_RATE", table, number, f"{name} 的税率不在 0% 到 100% 之间"))
            if cents == 0:
                zeros.append(f"{name} 单价为 0 分，数量 {quantity}")
            if event is None:
                continue
            try:
                recorded = json.loads(raw)
                if not isinstance(recorded, dict):
                    raise ValueError
            except (ValueError, TypeError):
                issues.append(("PRICE_AUDIT", table, number, f"{name} 的审计 #{event} 无法读取"))
                continue
            for field, actual in ((price, cents), (count, quantity)):
                if field in recorded and (type(recorded[field]) is not int or recorded[field] != actual):
                    issues.append(("PRICE_AUDIT", table, number,
                                   f"{name} 的 {field} 当前为 {actual}，审计 #{event} 记录为 {recorded[field]}"))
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
    return issues, tuple(zeros)
