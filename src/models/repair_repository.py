"""Read corroborating business evidence and update only explicitly derived fields."""
from collections import Counter
from hashlib import sha256
import json

from src.models.amount_checks import unique_object
from src.models.queries import BACKUP_TABLES
from src.models.write_guard import check_guards
from src.models.repositories import update_quote_repair_cache


def snapshot_digest(conn):
    """Same logical rows across SQLite backup, preview and locked write transaction."""
    digest = sha256()
    for table in BACKUP_TABLES:
        digest.update(table.encode())
        for row in conn.execute(f'SELECT * FROM "{table}" ORDER BY id'):
            digest.update(repr(tuple(row)).encode("utf-8"))
    return digest.hexdigest()


def maintenance_blocker(conn):
    # Unknown triggers could change original evidence on a cache or audit write.
    if not check_guards(conn, exact=True):
        return "数据库包含额外触发器，无法保证只修改清单内的字段。请保留原库并联系维护人员。"
    if not conn.execute("SELECT 1 FROM finance_settings WHERE id=1 AND enabled_at IS NOT NULL").fetchone():
        return "尚未启用财务账本，无法按完整凭证复核。请先人工核对期初数据。"
    return ""


def supplier_evidence(conn, number):
    return conn.execute("""
        SELECT s.name,s.balance_cents,COUNT(l.id) AS lines,
               COALESCE(SUM(l.credit_cents-l.debit_cents),0) AS expected
        FROM suppliers s JOIN ledger_accounts a ON a.code='AP' AND a.is_system=1
        LEFT JOIN ledger_lines l ON l.supplier_id=s.id AND l.account_id=a.id
        WHERE s.id=? AND s.deleted_at IS NULL
          AND (s.balance_cents IS NULL OR typeof(s.balance_cents)='integer')
        GROUP BY s.id
        HAVING COUNT(CASE WHEN l.id IS NOT NULL AND (
             typeof(l.debit_cents)!='integer' OR typeof(l.credit_cents)!='integer'
        ) THEN 1 END)=0 AND (s.balance_cents IS NULL OR COUNT(l.id)>0)
    """, (number,)).fetchone()


def unused_customer(conn, number):
    # The customer field isn't a net AR balance. Only a provably unused profile
    # can use the same zero initial value as a newly created customer.
    return conn.execute("""
        SELECT name FROM customers c WHERE id=? AND balance_cents IS NULL AND deleted_at IS NULL
        AND EXISTS(SELECT 1 FROM audit_events WHERE entity_type='customers' AND entity_id=c.id AND action='create')
        AND NOT EXISTS(SELECT 1 FROM quotes WHERE customer_id=c.id)
        AND NOT EXISTS(SELECT 1 FROM payments WHERE customer_id=c.id)
        AND NOT EXISTS(SELECT 1 FROM ledger_lines WHERE customer_id=c.id)
    """, (number,)).fetchone()


def _receipt_evidence(conn, customer, number, positive):
    """Only later advance applications may remain after matching original receipts.

    The full reconciliation of the trial also verifies the original, reversal
    and replacement journals. Here we require their independent audit trail.
    """
    seen = set()
    for row in conn.execute("""
        SELECT p.id,p.amount_cents,p.account_id,p.pay_date,p.supersedes_id,
               a.action,a.after_json,v.id AS reversal,undo.id AS void_audit,
               undo.before_json AS original_json,undo.after_json AS undo_json
        FROM payments p
        LEFT JOIN audit_events a ON a.entity_type='payments' AND a.entity_id=p.id
                                AND a.action IN ('receive','correct')
        LEFT JOIN payments v ON v.reversal_of_id=p.id
        LEFT JOIN audit_events undo ON undo.entity_type='payments' AND undo.entity_id=p.id
                                   AND undo.action='void'
        WHERE p.customer_id=? AND p.type='receivable' AND p.entry_kind='payment'
        ORDER BY p.id
    """, (customer,)):
        payment, prior = row["id"], row["supersedes_id"]
        if payment in seen or row["action"] != ("correct" if prior is not None else "receive"):
            return False
        if prior is not None and prior not in seen:
            return False
        seen.add(payment)
        data = json.loads(row["after_json"], object_pairs_hook=unique_object)
        if (type(data["amount_cents"]) is not int or data["amount_cents"] != row["amount_cents"]
                or data.get("supersedes_id") != prior or not isinstance(data["allocations"], list)):
            return False
        if prior is not None and (type(data["supersedes_id"]) is not int
                or data["account_id"] != row["account_id"] or data["pay_date"] != row["pay_date"]):
            return False
        total = data["unapplied_cents"]
        if type(total) is not int or total < 0:
            return False
        for item in data["allocations"]:
            quote, amount = item["quote_id"], item["amount_cents"]
            if type(quote) is not int or type(amount) is not int or amount <= 0:
                return False
            total += amount
            if quote == number:
                positive[payment, amount] -= 1
                if positive[payment, amount] < 0:
                    return False
        if total != row["amount_cents"]:
            return False
        if row["reversal"] is None:
            if row["void_audit"] is not None:
                return False
            continue
        before = json.loads(row["original_json"], object_pairs_hook=unique_object)
        if (type(before["customer_id"]) is not int or before["customer_id"] != customer
                or before["type"] != "receivable" or before["entry_kind"] != "payment"):
            return False
        for key in ("id", "amount_cents", "account_id", "pay_date", "supersedes_id"):
            if type(before[key]) is not type(row[key]) or before[key] != row[key]:
                return False
        undo = json.loads(row["undo_json"], object_pairs_hook=unique_object)
        if (type(undo["reversal_id"]) is not int or undo["reversal_id"] != row["reversal"]
                or type(undo["amount_cents"]) is not int or undo["amount_cents"] != row["amount_cents"]
                or not isinstance(undo["allocations"], list)):
            return False
        expected = Counter()
        for entry in undo["allocations"]:
            if type(entry["quote_id"]) is not int or type(entry["amount_cents"]) is not int:
                return False
            expected[entry["quote_id"], entry["amount_cents"]] += 1
        original = Counter(map(tuple, conn.execute(
            "SELECT quote_id,amount_cents FROM payment_allocations WHERE payment_id=?", (payment,))))
        if expected != original:
            return False
    return True


def _allocations_match(conn, number, customer, refunds):
    """Returns release part of a receipt. A void mirrors all its signed allocations."""
    running = Counter()
    originals, reversals, positive = Counter(), Counter(), Counter()
    released = 0
    for row in conn.execute("""
        SELECT a.payment_id,a.amount_cents,p.entry_kind,p.reversal_of_id,
               v.id AS void_id,p.amount_cents AS received
        FROM payment_allocations a JOIN payments p ON p.id=a.payment_id
        LEFT JOIN payments v ON v.reversal_of_id=p.id
        WHERE a.quote_id=? ORDER BY a.id
    """, (number,)):
        payment, amount, kind, original, void_id, received = row
        if kind == "reversal":
            reversals[(original, -amount)] += 1
            continue
        running[payment] += amount
        if not 0 <= running[payment] <= received:
            return False
        if amount < 0:
            released -= amount
        else:
            positive[(payment, amount)] += 1
        if void_id:
            originals[(payment, amount)] += 1
    if originals != reversals or released > refunds:
        return False
    shipment = conn.execute("""
        SELECT after_json FROM audit_events
        WHERE entity_type='quotes' AND entity_id=? AND action='ship'
    """, (number,)).fetchall()
    if len(shipment) != 1:
        return False
    try:
        if not _receipt_evidence(conn, customer, number, positive):
            return False
        applied = json.loads(shipment[0][0], object_pairs_hook=unique_object)["advance_applied_cents"]
    except (ValueError, TypeError, KeyError):
        return False
    return type(applied) is int and applied == sum(n * amount for (_, amount), n in positive.items())


def quote_evidence(conn, number):
    """Require the actual linked shipment and original sale, not just a similar entry."""
    row = conn.execute("""
        SELECT q.status,q.received_amount_cents,q.paid,q.customer_id,c.name,ss.id AS snapshot,ss.ledger_entry_id,
               ss.quantity,ss.revenue_cents,
               COALESCE((SELECT SUM(quantity) FROM sales_returns WHERE quote_id=q.id),0) AS returned,
               COALESCE((SELECT SUM(revenue_cents) FROM sales_returns WHERE quote_id=q.id),0) AS refunds,
               COALESCE((SELECT SUM(amount_cents) FROM payment_allocations WHERE quote_id=q.id),0) AS allocated
        FROM quotes q JOIN shipment_snapshots ss ON ss.quote_id=q.id
        JOIN customers c ON c.id=q.customer_id
        JOIN ledger_entries e ON e.id=ss.ledger_entry_id
        WHERE q.id=? AND q.deleted_at IS NULL AND q.status IN ('已报价','待确认','已出库','已收款','已全退')
          AND e.source_type='quote' AND e.source_id=CAST(q.id AS TEXT)
          AND e.event_type='sales_shipment' AND e.status='normal'
          AND ss.quantity=q.quote_quantity AND ss.unit_sale_cents=q.quote_price_cents
          AND ss.revenue_cents=ss.quantity*ss.unit_sale_cents AND ss.revenue_cents>0
          AND ss.revenue_cents=(
              SELECT SUM(l.credit_cents-l.debit_cents) FROM ledger_lines l
              JOIN ledger_accounts a ON a.id=l.account_id AND a.code='SALES' AND a.is_system=1
              WHERE l.entry_id=e.id AND l.quote_id=q.id AND l.customer_id IS q.customer_id)
          AND ss.revenue_cents=(
              SELECT SUM(l.debit_cents-l.credit_cents) FROM ledger_lines l
              JOIN ledger_accounts a ON a.id=l.account_id AND a.code='AR' AND a.is_system=1
              WHERE l.entry_id=e.id AND l.quote_id=q.id AND l.customer_id IS q.customer_id)
          AND NOT EXISTS(
              SELECT 1 FROM payment_allocations pa JOIN payments p ON p.id=pa.payment_id
              WHERE pa.quote_id=q.id AND (p.type!='receivable' OR p.customer_id IS NOT q.customer_id
                  OR typeof(pa.amount_cents)!='integer'
                  OR pa.amount_cents=0
                  OR p.entry_kind NOT IN ('payment','reversal')
                  OR NOT EXISTS(
                      SELECT 1 FROM ledger_entries pe JOIN ledger_lines pl ON pl.entry_id=pe.id
                      JOIN ledger_accounts ar ON ar.id=pl.account_id AND ar.code='AR' AND ar.is_system=1
                      WHERE pe.source_id=CAST(p.id AS TEXT) AND pl.customer_id=q.customer_id
                        AND ((p.entry_kind='payment' AND pe.source_type='payment'
                              AND pe.status=CASE WHEN EXISTS(
                                  SELECT 1 FROM payments v WHERE v.reversal_of_id=p.id
                              ) THEN 'reversed' WHEN p.supersedes_id IS NOT NULL THEN 'corrected'
                                ELSE 'normal' END
                              AND pe.event_type='customer_receipt' AND pl.credit_cents=p.amount_cents)
                          OR (p.entry_kind='reversal' AND pe.source_type='payment_reversal'
                              AND pe.status='reversal' AND EXISTS(
                                  SELECT 1 FROM ledger_entries orig WHERE orig.id=pe.reversal_of_id
                                  AND orig.source_type='payment' AND orig.status='reversed'
                                  AND orig.source_id=CAST(p.reversal_of_id AS TEXT))
                              AND pe.event_type='customer_receipt_reversal' AND pl.debit_cents=p.amount_cents)))))
          AND NOT EXISTS(
              SELECT 1 FROM sales_returns r JOIN ledger_entries re ON re.id=r.ledger_entry_id
              WHERE r.quote_id=q.id AND (r.revenue_cents!=ss.unit_sale_cents*r.quantity
                  OR re.event_type!='sales_return' OR re.source_type!='sales_return' OR re.status!='normal'
                  OR (r.revenue_cents-r.cash_refund_cents) IS NOT (
                      SELECT SUM(l.credit_cents-l.debit_cents) FROM ledger_lines l
                      JOIN ledger_accounts a ON a.id=l.account_id AND a.code='AR' AND a.is_system=1
                      WHERE l.entry_id=re.id AND l.quote_id=q.id AND l.customer_id IS q.customer_id)
                  OR r.revenue_cents IS NOT (
                      SELECT SUM(l.debit_cents-l.credit_cents) FROM ledger_lines l
                      JOIN ledger_accounts a ON a.id=l.account_id AND a.code='SALES' AND a.is_system=1
                      WHERE l.entry_id=re.id AND l.quote_id=q.id AND l.customer_id IS q.customer_id)))
    """, (number,)).fetchone()
    if row and _allocations_match(conn, number, row["customer_id"], row["refunds"]):
        return row
    return None


def batch_evidence(conn, number):
    """Compare the entire multiset of signed movements to receipts, allocations and returns."""
    batch = conn.execute("""
        SELECT product_id,quantity,remaining,purchase_price_cents FROM batches
        WHERE id=? AND deleted_at IS NULL AND quantity>0 AND purchase_price_cents>0
    """, (number,)).fetchone()
    if not batch or not all(type(n) is int for n in batch):
        return None
    product, quantity, remaining, cost = batch
    receipts = conn.execute("""
        SELECT id FROM ledger_entries WHERE source_type='batch' AND source_id=?
          AND event_type='inventory_receipt' AND status='normal'
    """, (str(number),)).fetchall()
    if len(receipts) != 1:
        return None
    expected = Counter([("purchase_receipt", "batch", str(number), None, receipts[0][0], quantity)])
    expected.update(tuple(row) for row in conn.execute("""
        SELECT 'sales_shipment','quote',CAST(ss.quote_id AS TEXT),sa.id,ss.ledger_entry_id,-sa.quantity
        FROM shipment_allocations sa JOIN shipment_snapshots ss ON ss.id=sa.shipment_snapshot_id
        WHERE sa.batch_id=?
        UNION ALL
        SELECT 'sales_return','sales_return',CAST(sr.id AS TEXT),sa.id,sr.ledger_entry_id,ra.restock_quantity
        FROM sales_return_allocations ra JOIN sales_returns sr ON sr.id=ra.sales_return_id
        JOIN shipment_allocations sa ON sa.id=ra.shipment_allocation_id
        WHERE sa.batch_id=? AND ra.restock_quantity>0
        UNION ALL
        SELECT 'purchase_return','purchase_return',CAST(id AS TEXT),NULL,ledger_entry_id,-quantity
        FROM purchase_returns WHERE batch_id=?
    """, (number, number, number)))
    actual = Counter()
    units = 0
    events = {"purchase_receipt": "inventory_receipt", "sales_shipment": "sales_shipment",
              "sales_return": "sales_return", "purchase_return": "purchase_return"}
    for row in conn.execute("""
        SELECT m.*,e.event_type,e.status,e.source_type AS origin,e.source_id AS origin_id,
               sa.unit_cost_cents AS shipment_cost,ss.quote_id AS shipped_quote,
               sr.quote_id AS returned_quote,
               (SELECT SUM(l.debit_cents-l.credit_cents) FROM ledger_lines l
                JOIN ledger_accounts a ON a.id=l.account_id AND a.code='INVENTORY' AND a.is_system=1
                WHERE l.batch_id=m.batch_id AND l.entry_id=m.ledger_entry_id) AS ledger_value
        FROM inventory_movements m LEFT JOIN ledger_entries e ON e.id=m.ledger_entry_id
        LEFT JOIN shipment_allocations sa ON sa.id=m.shipment_allocation_id
        LEFT JOIN shipment_snapshots ss ON ss.id=sa.shipment_snapshot_id
        LEFT JOIN sales_returns sr ON sr.ledger_entry_id=m.ledger_entry_id
        WHERE m.batch_id=? ORDER BY m.id
    """, (number,)):
        kind, delta = row["movement_type"], row["quantity_delta"]
        if (kind not in events or row["event_type"] != events[kind] or row["status"] != "normal"
                or row["origin"] != row["source_type"] or row["product_id"] != product
                or type(delta) is not int or row["unit_cost_cents"] != cost
                or row["total_cost_cents"] != abs(delta)*cost or row["ledger_value"] != delta*cost
                or (row["shipment_allocation_id"] and row["shipment_cost"] != cost)
                or (kind == "sales_shipment" and row["origin_id"] != row["source_id"])
                or (kind == "sales_return" and row["shipped_quote"] != row["returned_quote"])):
            return None
        units += delta
        if not 0 <= units <= quantity:
            return None
        actual[(kind, row["source_type"], row["source_id"], row["shipment_allocation_id"],
                row["ledger_entry_id"], delta)] += 1
    if expected != actual:
        return None
    return remaining, units, sum(actual.values()), cost


def refresh_cache(conn, change):
    """No arbitrary column updates. Caller has re-derived the change in the same transaction."""
    key, number, values = change.entity_type, change.entity_id, change.after
    if key == "quotes":
        update_quote_repair_cache(conn, number, **values)
    elif key == "batches":
        conn.execute("""
            UPDATE batches SET remaining=(SELECT SUM(quantity_delta) FROM inventory_movements WHERE batch_id=?)
            WHERE id=? AND deleted_at IS NULL
        """, (number, number))
    elif key == "suppliers":
        conn.execute("UPDATE suppliers SET balance_cents=? WHERE id=? AND deleted_at IS NULL",
                     (values["balance_cents"], number))
    elif key == "customers":
        conn.execute("UPDATE customers SET balance_cents=0 WHERE id=? AND balance_cents IS NULL", (number,))
    else:
        raise ValueError("未知修复类型")
    if conn.execute("SELECT changes()").fetchone()[0] != 1:
        raise ValueError("修复对象已变化，请重新核对")


def repair_history(path, limit=100):
    from contextlib import closing
    from src.models.connection import connect
    with closing(connect(path, read_only=True)) as conn:
        return [tuple(row) for row in conn.execute("""
            SELECT datetime(created_at,'localtime'),entity_type,entity_id,before_json,after_json,reason
            FROM audit_events WHERE action='historical_repair' ORDER BY id DESC LIMIT ?
        """, (limit,))]
