"""Read a day's original vouchers. Keep one row per entry regardless of posting line count."""
import json
from contextlib import closing
from datetime import date, datetime, time, timedelta, timezone

from src.models.connection import connect


def read_source_document(path, customer, target):
    """Include archived counterparties when opening an original order or batch."""
    sql = ("""
        SELECT q.id,q.quote_date AS day,p.series,c.name,q.quote_price_cents AS price,
               q.quote_quantity AS quantity,q.remark,q.sn_list,q.deleted_at
        FROM quotes q JOIN batches b ON b.id=q.batch_id JOIN products p ON p.id=b.product_id
        LEFT JOIN customers c ON c.id=q.customer_id WHERE q.id=?
    """ if customer else """
        SELECT b.id,b.date AS day,p.series,s.name,b.purchase_price_cents AS price,
               b.quantity,b.remark,b.sn_list,b.deleted_at
        FROM batches b JOIN products p ON p.id=b.product_id
        LEFT JOIN suppliers s ON s.id=b.supplier_id WHERE b.id=?
    """)
    with closing(connect(path, read_only=True)) as conn:
        row = conn.execute(sql, (target,)).fetchone()
        return dict(row) if row else None


def _utc_midnight(day):
    # Convert each local midnight independently to respect daylight saving boundaries.
    return datetime.combine(day, time.min).astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


# StockMate uses SQLite CURRENT_TIMESTAMP (UTC). Do not infer a date from
# unrecognised legacy strings or replace missing timestamps with entry_date.
_STAMP = """CASE WHEN length(e.created_at)=19 AND
    strftime('%Y-%m-%d %H:%M:%S',e.created_at,'+0 seconds')=e.created_at THEN e.created_at END"""


def daily_entries(db_path, day, by_recorded=False, *, end=None):
    target = date.fromisoformat(day)
    last = date.fromisoformat(end or day)
    if last < target:
        raise ValueError("结束日期不能早于开始日期")
    if by_recorded:
        condition = f"({_STAMP}) >= ? AND ({_STAMP}) < ?"
        args = (_utc_midnight(target), _utc_midnight(last + timedelta(days=1)))
    else:
        condition, args = "e.entry_date BETWEEN ? AND ?", (day, last.isoformat())
    with closing(connect(db_path, read_only=True)) as conn:
        conn.execute("BEGIN")
        setting = conn.execute("SELECT enabled_at FROM finance_settings WHERE id=1").fetchone()
        unknown = conn.execute(f"SELECT COUNT(*) FROM ledger_entries e WHERE ({_STAMP}) IS NULL").fetchone()[0]
        rows = conn.execute(f"""
            SELECT e.id,e.event_type,e.entry_date,e.source_type,e.source_id,e.status,
                   e.reversal_of_id,e.supersedes_id,datetime(({_STAMP}),'localtime') AS recorded,
                   json_group_array(DISTINCT json_array(l.customer_id,c.name,l.supplier_id,s.name)) AS identities,
                   GROUP_CONCAT(DISTINCT CASE WHEN a.is_system=0 THEN a.name END) AS accounts,
                   GROUP_CONCAT(DISTINCT l.batch_id) AS batch_ids,
                   GROUP_CONCAT(DISTINCT l.quote_id) AS quote_ids,
                   SUM(CASE WHEN a.is_system=0 THEN l.debit_cents-l.credit_cents ELSE 0 END) AS cash,
                   SUM(CASE WHEN a.code='SALES' THEN l.credit_cents-l.debit_cents ELSE 0 END) AS sales,
                   SUM(CASE WHEN a.code='COGS' THEN l.debit_cents-l.credit_cents ELSE 0 END) AS cost,
                   SUM(CASE WHEN a.code='AP' THEN l.credit_cents-l.debit_cents ELSE 0 END) AS payable,
                   SUM(l.debit_cents) AS debit,
                   sr.id AS sale_return,pr.id AS purchase_return,
                   COALESCE(sr.quantity,pr.quantity,ss.quantity,b.quantity) AS quantity,
                   sr.restock_quantity AS restocked,pr.amount_cents AS purchase_return_amount,
                   e.remark,e.reason
            FROM ledger_entries e
            LEFT JOIN ledger_lines l ON l.entry_id=e.id
            LEFT JOIN ledger_accounts a ON a.id=l.account_id
            LEFT JOIN customers c ON c.id=l.customer_id
            LEFT JOIN suppliers s ON s.id=l.supplier_id
            LEFT JOIN sales_returns sr ON sr.ledger_entry_id=e.id
            LEFT JOIN purchase_returns pr ON pr.ledger_entry_id=e.id
            LEFT JOIN shipment_snapshots ss ON ss.ledger_entry_id=e.id
            LEFT JOIN batches b ON e.source_type='batch' AND b.id=e.source_id
            WHERE {condition}
            GROUP BY e.id ORDER BY {"recorded DESC," if by_recorded else ""} e.id DESC
        """, args)
        records = [dict(row) for row in rows]
        for row in records:
            parties = set()
            for cid, customer, sid, supplier in json.loads(row.pop("identities")):
                if cid is not None:
                    parties.add(f"客户 #{cid} {customer or '待核实'}")
                if sid is not None:
                    parties.add(f"供应商 #{sid} {supplier or '待核实'}")
            row["parties"] = tuple(sorted(parties))
            row["late"] = bool(row["recorded"] and row["entry_date"] < row["recorded"][:10])
        return setting[0] if setting else None, unknown, records


def linked_entries(db_path, entry_id):
    """Pair a paid batch with its simultaneous payment via the batch-tagged payment line."""
    with closing(connect(db_path, read_only=True)) as conn:
        return [dict(r) for r in conn.execute("""
            SELECT DISTINCT n.id,n.event_type,n.entry_date
            FROM ledger_entries e JOIN ledger_entries n ON
                n.id IN (e.reversal_of_id,e.supersedes_id) OR n.reversal_of_id=e.id OR n.supersedes_id=e.id
            WHERE e.id=?
            UNION
            SELECT DISTINCT n.id,n.event_type,n.entry_date
            FROM ledger_entries e JOIN ledger_lines l ON l.entry_id=e.id
            JOIN ledger_lines m ON m.batch_id=l.batch_id
            JOIN ledger_entries n ON n.id=m.entry_id
            WHERE e.id=? AND ((e.event_type='inventory_receipt' AND n.event_type='supplier_payment')
                          OR (e.event_type='supplier_payment' AND n.event_type='inventory_receipt'))
            ORDER BY 1
        """, (entry_id, entry_id))]
