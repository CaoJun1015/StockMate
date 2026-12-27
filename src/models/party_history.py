"""Read stable party identities and corroborate obligations in the caller's snapshot."""
from src.models.finance_queries import counterparty_rows
from src.models.finance_repository import list_unattributed_cash_refunds


def party_history(conn, kind, number):
    customer = kind == "customer"
    table = "customers" if customer else "suppliers"
    row = conn.execute(f"SELECT * FROM {table} WHERE id=?", (number,)).fetchone()
    if not row:
        return None
    balance, = counterparty_rows(conn, kind, party_id=number, include_settled=True)
    same = tuple(r[0] for r in conn.execute(
        f"SELECT id FROM {table} WHERE name=? AND deleted_at IS NULL AND id<>? ORDER BY id",
        (row["name"], number)))
    event = conn.execute("SELECT MAX(id) FROM audit_events WHERE entity_type=? AND entity_id=? "
                         "AND action='soft_delete'", (table, number)).fetchone()[0]
    refunds = list_unattributed_cash_refunds(conn, owner_field=kind + "_id", owner_id=number,
                                            pay_type="receivable" if customer else "payable")
    if customer:
        pending = tuple(r[0] for r in conn.execute(
            "SELECT id FROM quotes WHERE customer_id=? AND deleted_at IS NULL "
            "AND status IN ('待确认','已报价') ORDER BY id", (number,)))
        items = conn.execute("""
            SELECT q.id, q.quote_price_cents*q.quote_quantity-q.received_amount_cents-
                COALESCE((SELECT SUM(revenue_cents) FROM sales_returns WHERE quote_id=q.id),0) due
            FROM quotes q WHERE customer_id=? AND q.deleted_at IS NULL
                AND (q.status IN ('已出库','已收款','已全退') OR q.received_amount_cents<>0)
            ORDER BY q.id""", (number,))
    else:
        pending = ()
        items = conn.execute("""
            SELECT b.id,b.purchase_price_cents*b.quantity-
                COALESCE((SELECT SUM(amount_cents) FROM purchase_returns WHERE batch_id=b.id),0)-
                COALESCE((SELECT SUM(amount_cents) FROM supplier_payment_allocations WHERE batch_id=b.id),0)
            FROM batches b WHERE supplier_id=? AND b.deleted_at IS NULL ORDER BY b.id""", (number,))
    outstanding = tuple((r[0], r[1]) for r in items if r[1] != 0)
    return dict(record=dict(row), event=event, namesakes=same, balance=balance,
                pending=pending, outstanding=outstanding, refunds=tuple(r["id"] for r in refunds))


def restore_party(conn, table, number, archived_at):
    if table not in ("customers", "suppliers"):
        raise ValueError("无效的档案类型")
    return conn.execute(f"UPDATE {table} SET deleted_at=NULL, deleted_reason=NULL "
                        "WHERE id=? AND deleted_at=?", (number, archived_at)).rowcount


def archived_ids(conn, table):
    if table not in ("customers", "suppliers"):
        raise ValueError("无效的档案类型")
    return [dict(r) for r in conn.execute(f"SELECT id,name,deleted_at FROM {table} "
                                         "WHERE deleted_at IS NOT NULL ORDER BY id")]


def unowned_sales(conn):
    return conn.execute("""
        SELECT q.id,COALESCE(s.shipped_date,q.quote_date),COALESCE(s.revenue_cents,
            q.quote_price_cents*q.quote_quantity),q.received_amount_cents,
            COALESCE((SELECT SUM(revenue_cents) FROM sales_returns WHERE quote_id=q.id),0),
            COALESCE((SELECT SUM(cash_refund_cents) FROM sales_returns WHERE quote_id=q.id),0),
            (SELECT group_concat(DISTINCT payment_id) FROM payment_allocations WHERE quote_id=q.id)
        FROM quotes q LEFT JOIN shipment_snapshots s ON s.quote_id=q.id
        LEFT JOIN customers c ON c.id=q.customer_id
        WHERE c.id IS NULL AND (s.id IS NOT NULL OR q.status IN ('已出库','已收款','已全退')
             OR q.id IN (SELECT l.quote_id FROM ledger_lines l JOIN ledger_accounts a ON a.id=l.account_id
                       WHERE l.quote_id IS NOT NULL AND a.code IN ('SALES','AR')))
        ORDER BY q.id
    """)
