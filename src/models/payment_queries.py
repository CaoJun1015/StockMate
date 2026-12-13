"""Read the original payment evidence and the present net allocations in one snapshot."""
import json
from contextlib import closing

from src.models.connection import connect
from src.models.finance_repository import list_payment_refunds


def _original(conn, payment, rows, key):
    action = "correct" if payment["supersedes_id"] else ("receive" if key == "quote_id" else "pay")
    audits = conn.execute("""
        SELECT after_json FROM audit_events WHERE entity_type='payments' AND entity_id=? AND action=?
    """, (payment["id"], action)).fetchall()
    if len(audits) != 1 or payment["entry_id"] is None:
        return None
    try:
        saved = json.loads(audits[0][0])
        if any(saved[k] != payment[k] for k in ("amount_cents", "pay_date", "account_id")):
            return None
        owner = "customer_id" if key == "quote_id" else "supplier_id"
        if action != "correct" and saved[owner] != payment[owner]:
            return None
        if saved.get("supersedes_id") != payment["supersedes_id"]:
            return None
        origin = saved.get("entry_quote")
        if origin is not None:
            if (key != "quote_id" or type(origin["target_id"]) is not int
                    or type(origin["after_cents"]) is not int or origin["amount_cents"] != 0
                    or origin["before_cents"] != origin["after_cents"] or origin["after_cents"] < 0
                    or not conn.execute("SELECT 1 FROM quotes WHERE id=? AND customer_id=?",
                                        (origin["target_id"], payment[owner])).fetchone()):
                return None
        original = saved["allocations"]
        left = saved["unapplied_cents"]
        if not isinstance(original, list) or type(left) is not int or left < 0 or len(original) > len(rows):
            return None
        for item, actual in zip(original, rows):
            amount = item["amount_cents"]
            if (type(amount) is not int or amount <= 0 or item[key] != actual[key]
                    or amount != actual["amount_cents"] or actual["owner"] != payment[owner]):
                return None
            if "after_cents" in item or "before_cents" in item:
                if (type(item["after_cents"]) is not int or type(item["before_cents"]) is not int
                        or item["after_cents"] < 0 or item["before_cents"] - amount != item["after_cents"]):
                    return None
        if sum(item["amount_cents"] for item in original) + left != payment["amount_cents"]:
            return None
        return saved
    except (TypeError, ValueError, KeyError, AttributeError, OverflowError):
        return None


def read_payment_detail(db_path, payment_id):
    with closing(connect(db_path, read_only=True)) as conn:
        conn.execute("BEGIN")
        record = conn.execute("""
            SELECT p.*, COALESCE(c.name,s.name) AS party, e.id AS entry_id,
                   v.id AS reversal_id,
                   (SELECT n.id FROM payments n WHERE n.supersedes_id=p.id ORDER BY n.id LIMIT 1) AS replacement_id
            FROM payments p
            LEFT JOIN customers c ON c.id=p.customer_id
            LEFT JOIN suppliers s ON s.id=p.supplier_id
            LEFT JOIN payments v ON v.reversal_of_id=p.id
            LEFT JOIN ledger_entries e ON e.source_type='payment' AND e.source_id=CAST(p.id AS TEXT)
                AND e.entry_date=p.pay_date AND e.event_type=CASE p.type
                    WHEN 'receivable' THEN 'customer_receipt' ELSE 'supplier_payment' END
                AND EXISTS(SELECT 1 FROM ledger_lines l WHERE l.entry_id=e.id AND l.account_id=p.account_id
                    AND l.debit_cents-l.credit_cents=CASE p.type WHEN 'receivable'
                        THEN p.amount_cents ELSE -p.amount_cents END)
                AND EXISTS(SELECT 1 FROM ledger_lines l JOIN ledger_accounts a ON l.account_id=a.id
                    WHERE l.entry_id=e.id AND (
                        (p.type='receivable' AND a.code='AR' AND l.customer_id=p.customer_id
                         AND l.credit_cents=p.amount_cents)
                        OR (p.type='payable' AND a.code='AP' AND l.supplier_id=p.supplier_id
                            AND l.debit_cents=p.amount_cents)))
            WHERE p.id=? AND p.entry_kind='payment'
        """, (payment_id,)).fetchone()
        if not record:
            return None
        result = dict(record)
        if record["type"] == "receivable":
            key = "quote_id"
            sql = """SELECT a.*,q.customer_id AS owner FROM payment_allocations a
                     JOIN quotes q ON q.id=a.quote_id WHERE a.payment_id=? ORDER BY a.id"""
        else:
            key = "batch_id"
            sql = """SELECT a.*,b.supplier_id AS owner FROM supplier_payment_allocations a
                     JOIN batches b ON b.id=a.batch_id WHERE a.payment_id=? ORDER BY a.id"""
        rows = conn.execute(sql, (payment_id,)).fetchall()
        result["targets"] = sorted({item[key] for item in rows})
        result["original"] = _original(conn, record, rows, key)
        result["refunds"] = list_payment_refunds(conn, payment_id)
        current = {}
        if not record["reversal_id"]:
            for item in rows:
                current[item[key]] = current.get(item[key], 0) + item["amount_cents"]
        result["current"] = {target: amount for target, amount in current.items() if amount}
        result["available_cents"] = (0 if record["reversal_id"] else record["amount_cents"]
                                     - sum(current.values()) - sum(r["amount_cents"] for r in result["refunds"]))
        return result
