"""Read stored business evidence while derived figures are under review."""

from contextlib import closing

from src.models.connection import connect


_HISTORY = {
    "quotes": (
        """SELECT q.id,q.quote_date,q.customer_id,c.name,q.batch_id,q.quote_quantity,
                  q.quote_price_cents,q.deleted_at
           FROM quotes q LEFT JOIN customers c ON c.id=q.customer_id""",
        "q.id", "q.id DESC",
    ),
    "shipments": (
        """SELECT s.id,s.shipped_date,s.quote_id,s.quantity,s.revenue_cents,
                  s.cost_cents,s.ledger_entry_id FROM shipment_snapshots s""",
        "s.id", "s.id DESC",
    ),
    "movements": (
        """SELECT m.id,m.movement_date,m.movement_type,m.batch_id,m.quantity_delta,
                  m.sn_list,m.ledger_entry_id FROM inventory_movements m""",
        "m.id", "m.id DESC",
    ),
    "payments": (
        """SELECT p.id,p.pay_date,p.type,p.entry_kind,p.customer_id,p.supplier_id,
                  p.amount_cents,p.reversal_of_id,p.supersedes_id FROM payments p""",
        "p.id", "p.id DESC",
    ),
    "ledger": (
        """SELECT e.id,e.entry_date,e.event_type,a.code,l.debit_cents,l.credit_cents,
                  e.source_type,e.source_id,e.reversal_of_id
           FROM ledger_entries e LEFT JOIN ledger_lines l ON l.entry_id=e.id
           LEFT JOIN ledger_accounts a ON a.id=l.account_id""",
        "e.id", "e.id DESC,l.id",
    ),
}


def read_startup_history(db_path, kind, *, record_id=None, offset=0, limit=101) -> list[tuple]:
    sql, id_column, order = _HISTORY[kind]
    params = []
    if record_id is not None:
        sql += f" WHERE {id_column}=?"
        params.append(record_id)
    params.extend((limit, offset))
    with closing(connect(db_path, read_only=True)) as conn:
        return [tuple(row) for row in conn.execute(f"{sql} ORDER BY {order} LIMIT ? OFFSET ?", params)]
