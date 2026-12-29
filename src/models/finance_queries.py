"""Read-only queries for the v1.16 operating-finance UI and reports."""

from __future__ import annotations

from datetime import date

from src.models.connection import connect, read_snapshot
from src.models.finance_repository import BUSINESS_FLOW_CODE
from src.models.inventory_repository import duplicate_active_shipped_sns, normalize_sn_list

def get_finance_setup_state(db_path=None, *, conn=None) -> dict:
    with read_snapshot(db_path, conn=conn) as conn:
        settings = conn.execute(
            "SELECT enabled_at,initialized_at FROM finance_settings WHERE id=1"
        ).fetchone()
        shipped = conn.execute(
            "SELECT COUNT(*) AS count,"
            "COALESCE(SUM(quote_price_cents*quote_quantity-received_amount_cents-COALESCE(("
            "SELECT SUM(sr.revenue_cents) FROM sales_returns sr WHERE sr.quote_id=quotes.id"
            "),0)),0) "
            "AS cents FROM quotes WHERE deleted_at IS NULL AND status='已出库' "
            "AND quote_price_cents*quote_quantity-COALESCE(("
            "SELECT SUM(sr.revenue_cents) FROM sales_returns sr WHERE sr.quote_id=quotes.id"
            "),0)>received_amount_cents"
        ).fetchone()
        inventory = conn.execute(
            "SELECT COUNT(*) AS count,"
            "COALESCE(SUM((SELECT COALESCE(SUM(im.quantity_delta),0) "
            "FROM inventory_movements im WHERE im.batch_id=b.id) "
            "*b.purchase_price_cents),0) AS cents "
            "FROM batches b WHERE b.deleted_at IS NULL"
        ).fetchone()
        supplier = conn.execute(
            "SELECT COALESCE(SUM(balance_cents),0) AS cents "
            "FROM suppliers WHERE deleted_at IS NULL"
        ).fetchone()
        return {
            "enabled": bool(settings and settings["enabled_at"]),
            "enabled_at": settings["enabled_at"] if settings else None,
            "initialized_at": settings["initialized_at"] if settings else None,
            "opening_receivable_count": shipped["count"],
            "opening_receivable_cents": shipped["cents"],
            "opening_inventory_count": inventory["count"],
            "opening_inventory_cents": inventory["cents"],
            "opening_payable_cents": supplier["cents"],
        }


def list_financial_accounts(
    *,
    include_inactive: bool = False,
    db_path=None,
    conn=None,
) -> list[dict]:
    with read_snapshot(db_path, conn=conn) as conn:
        active = "" if include_inactive else "AND a.is_active=1"
        return [
            dict(row)
            for row in conn.execute(
                f"""
                SELECT a.*,
                       COALESCE(SUM(l.debit_cents-l.credit_cents),0) AS balance_cents
                FROM ledger_accounts a
                LEFT JOIN ledger_lines l ON l.account_id=a.id
                WHERE a.is_system=0 AND a.deleted_at IS NULL AND a.code<>? {active}
                GROUP BY a.id
                ORDER BY a.is_active DESC,a.id
                """, (BUSINESS_FLOW_CODE,)
            ).fetchall()
        ]


def list_account_transactions(
    *,
    date_from: str,
    date_to: str,
    db_path=None,
    conn=None,
) -> list[dict]:
    with read_snapshot(db_path, conn=conn) as conn:
        return [
            dict(row)
            for row in conn.execute(
                """
                SELECT e.id,e.entry_date,e.event_type,e.source_type,e.source_id,
                       e.status,e.remark,e.reason,a.id AS account_id,
                       a.name AS account_name,l.debit_cents,l.credit_cents,
                       CASE WHEN c.deleted_at IS NULL THEN c.name ELSE c.name||'（已归档）' END AS customer_name,CASE WHEN s.deleted_at IS NULL THEN s.name ELSE s.name||'（已归档）' END AS supplier_name
                FROM ledger_lines l
                JOIN ledger_entries e ON e.id=l.entry_id
                JOIN ledger_accounts a ON a.id=l.account_id
                LEFT JOIN customers c ON c.id=l.customer_id
                LEFT JOIN suppliers s ON s.id=l.supplier_id
                WHERE a.is_system=0
                  AND e.entry_date BETWEEN ? AND ?
                ORDER BY e.entry_date,e.id,l.id
                """,
                (date_from, date_to),
            ).fetchall()
        ]


def list_finance_categories(
    kind: str | None = None,
    *,
    include_inactive: bool = False,
    db_path=None,
) -> list[dict]:
    conditions = ["deleted_at IS NULL"]
    params: list[object] = []
    if kind:
        conditions.append("kind=?")
        params.append(kind)
    if not include_inactive:
        conditions.append("is_active=1")
    conn = connect(db_path, read_only=True)
    try:
        return [
            dict(row)
            for row in conn.execute(
                "SELECT * FROM finance_categories WHERE "
                + " AND ".join(conditions)
                + " ORDER BY kind,name",
                params,
            ).fetchall()
        ]
    finally:
        conn.close()


def get_finance_dashboard(
    date_from: str | None = None,
    date_to: str | None = None,
    db_path=None,
    *,
    conn=None,
) -> dict:
    today = date.today()
    date_from = date_from or today.replace(day=1).isoformat()
    date_to = date_to or today.isoformat()
    with read_snapshot(db_path, conn=conn) as conn:
        funds = conn.execute(
            """
            SELECT COALESCE(SUM(l.debit_cents-l.credit_cents),0)
            FROM ledger_lines l
            JOIN ledger_accounts a ON a.id=l.account_id
            WHERE a.is_system=0 AND a.deleted_at IS NULL AND a.code<>?
            """, (BUSINESS_FLOW_CODE,)
        ).fetchone()[0]
        customers = counterparty_rows(conn, "customer")
        suppliers = counterparty_rows(conn, "supplier")
        period = {
            row["code"]: row["amount"]
            for row in conn.execute(
                """
                SELECT a.code,
                       COALESCE(SUM(
                           CASE WHEN a.account_type IN ('asset','expense')
                                THEN l.debit_cents-l.credit_cents
                                ELSE l.credit_cents-l.debit_cents END
                       ),0) AS amount
                FROM ledger_accounts a
                LEFT JOIN ledger_lines l ON l.account_id=a.id
                LEFT JOIN ledger_entries e ON e.id=l.entry_id
                WHERE a.code IN ('SALES','COGS','EXPENSE','OTHER_INCOME')
                  AND e.entry_date BETWEEN ? AND ?
                GROUP BY a.code
                """,
                (date_from, date_to),
            )
        }
        cash_change = conn.execute(
            """
            SELECT COALESCE(SUM(l.debit_cents-l.credit_cents),0)
            FROM ledger_lines l
            JOIN ledger_accounts a ON a.id=l.account_id
            JOIN ledger_entries e ON e.id=l.entry_id
            WHERE a.is_system=0
              AND e.entry_date BETWEEN ? AND ?
              AND e.event_type NOT IN (
                  'opening_funds','account_opening','funds_adjustment'
              )
            """,
            (date_from, date_to),
        ).fetchone()[0]
        sales = period.get("SALES", 0)
        cogs = period.get("COGS", 0)
        expense = period.get("EXPENSE", 0)
        other_income = period.get("OTHER_INCOME", 0)
        gross = sales - cogs
        return {
            "date_from": date_from,
            "date_to": date_to,
            "funds_cents": funds,
            "receivable_cents": sum(r["open_cents"] for r in customers),
            "customer_advance_cents": sum(r["advance_cents"] for r in customers),
            "payable_cents": sum(r["open_cents"] for r in suppliers),
            "supplier_advance_cents": sum(r["advance_cents"] for r in suppliers),
            "sales_cents": sales,
            "cogs_cents": cogs,
            "gross_profit_cents": gross,
            "expense_cents": expense,
            "other_income_cents": other_income,
            "net_profit_cents": gross - expense + other_income,
            "cash_change_cents": cash_change,
        }


def list_operating_entries(
    *,
    date_from: str | None = None,
    date_to: str | None = None,
    event_type: str | None = None,
    status: str | None = None,
    source_id: str | int | None = None,
    keyword: str | None = None,
    limit: int = 1000,
    db_path=None,
    conn=None,
) -> list[dict]:
    conditions = ["1=1"]
    params: list[object] = []
    if date_from:
        conditions.append("e.entry_date>=?")
        params.append(date_from)
    if date_to:
        conditions.append("e.entry_date<=?")
        params.append(date_to)
    if event_type:
        conditions.append("e.event_type=?")
        params.append(event_type)
    if status:
        conditions.append("e.status=?")
        params.append(status)
    if source_id not in (None, ""):
        conditions.append("e.source_id=?")
        params.append(str(source_id))
    if keyword:
        # Match the entire voucher before aggregating its lines.
        conditions.append("""EXISTS (SELECT 1 FROM ledger_lines x
            LEFT JOIN customers cx ON cx.id=x.customer_id LEFT JOIN suppliers sx ON sx.id=x.supplier_id
            WHERE x.entry_id=e.id AND matches_text(?,e.id,e.remark,e.reason,cx.name,sx.name))""")
        params.append(keyword)
    params.append(-1 if limit is None else limit)
    from src.utils.matching import register_match
    with read_snapshot(db_path, conn=conn) as conn:
        register_match(conn)
        return [
            dict(row)
            for row in conn.execute(
                f"""
                SELECT e.*,
                       MAX(CASE WHEN c.deleted_at IS NULL THEN c.name ELSE c.name||'（已归档）' END) AS customer_name,
                       MAX(CASE WHEN s.deleted_at IS NULL THEN s.name ELSE s.name||'（已归档）' END) AS supplier_name,
                       COALESCE(SUM(l.debit_cents),0) AS debit_total_cents,
                       COALESCE(SUM(
                           CASE WHEN a.is_system=0
                                THEN l.debit_cents-l.credit_cents ELSE 0 END
                       ),0) AS cash_change_cents
                FROM ledger_entries e
                JOIN ledger_lines l ON l.entry_id=e.id
                JOIN ledger_accounts a ON a.id=l.account_id
                LEFT JOIN customers c ON c.id=l.customer_id
                LEFT JOIN suppliers s ON s.id=l.supplier_id
                WHERE {" AND ".join(conditions)}
                GROUP BY e.id
                ORDER BY e.entry_date DESC,e.id DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
        ]


def get_operating_entry_detail(entry_id: int, db_path=None) -> dict | None:
    conn = connect(db_path, read_only=True)
    try:
        entry = conn.execute(
            "SELECT * FROM ledger_entries WHERE id=?",
            (entry_id,),
        ).fetchone()
        if not entry:
            return None
        lines = [
            dict(row)
            for row in conn.execute(
                """
                SELECT l.*,a.code,a.name AS account_name,CASE WHEN c.deleted_at IS NULL THEN c.name ELSE c.name||'（已归档）' END AS customer_name,
                       CASE WHEN s.deleted_at IS NULL THEN s.name ELSE s.name||'（已归档）' END AS supplier_name,fc.name AS category_name
                FROM ledger_lines l
                JOIN ledger_accounts a ON a.id=l.account_id
                LEFT JOIN customers c ON c.id=l.customer_id
                LEFT JOIN suppliers s ON s.id=l.supplier_id
                LEFT JOIN finance_categories fc ON fc.id=l.category_id
                WHERE l.entry_id=? ORDER BY l.id
                """,
                (entry_id,),
            ).fetchall()
        ]
        result = dict(entry)
        result["lines"] = lines
        result["related_entries"] = [
            dict(row)
            for row in conn.execute(
                """
                SELECT id,entry_date,event_type,status,reversal_of_id,supersedes_id
                FROM ledger_entries
                WHERE id IN (?,?)
                   OR reversal_of_id=?
                   OR supersedes_id=?
                ORDER BY id
                """,
                (
                    entry["reversal_of_id"] or -1,
                    entry["supersedes_id"] or -1,
                    entry_id,
                    entry_id,
                ),
            ).fetchall()
        ]
        quote_ids = sorted(
            {line["quote_id"] for line in lines if line["quote_id"] is not None}
        )
        batch_ids = sorted(
            {line["batch_id"] for line in lines if line["batch_id"] is not None}
        )
        result["shipment_snapshots"] = []
        result["sales_returns"] = []
        if quote_ids:
            placeholders = ",".join("?" for _ in quote_ids)
            result["shipment_snapshots"] = [
                dict(row)
                for row in conn.execute(
                    f"SELECT * FROM shipment_snapshots "
                    f"WHERE quote_id IN ({placeholders}) ORDER BY id",
                    quote_ids,
                ).fetchall()
            ]
            result["sales_returns"] = [
                dict(row)
                for row in conn.execute(
                    f"SELECT * FROM sales_returns "
                    f"WHERE quote_id IN ({placeholders}) ORDER BY id",
                    quote_ids,
                ).fetchall()
            ]
        result["purchase_returns"] = []
        if batch_ids:
            placeholders = ",".join("?" for _ in batch_ids)
            result["purchase_returns"] = [
                dict(row)
                for row in conn.execute(
                    f"SELECT * FROM purchase_returns "
                    f"WHERE batch_id IN ({placeholders}) ORDER BY id",
                    batch_ids,
                ).fetchall()
            ]
        result["payment"] = None
        result["allocations"] = []
        if entry["source_type"] == "payment" and entry["source_id"]:
            try:
                payment_id = int(entry["source_id"])
            except (TypeError, ValueError):
                payment_id = None
            if payment_id is not None:
                payment = conn.execute(
                    "SELECT * FROM payments WHERE id=?",
                    (payment_id,),
                ).fetchone()
                result["payment"] = dict(payment) if payment else None
                if payment:
                    allocation_table = (
                        "payment_allocations"
                        if payment["type"] == "receivable"
                        else "supplier_payment_allocations"
                    )
                    result["allocations"] = [
                        dict(row)
                        for row in conn.execute(
                            f"SELECT * FROM {allocation_table} "
                            "WHERE payment_id=? ORDER BY id",
                            (payment_id,),
                        ).fetchall()
                    ]
        return result
    finally:
        conn.close()


def counterparty_rows(conn, kind, *, include_settled=False, party_id=None):
    """Current balances in one read snapshot. Never net unrelated parties."""
    if kind not in ("customer", "supplier"):
        raise ValueError("kind must be customer or supplier")
    customer = kind == "customer"
    if customer:
        table, owner, code, direction = "customers", "customer_id", "AR", "receivable"
        allocations = "payment_allocations"
        items = """
            SELECT q.customer_id party, COALESCE(ss.shipped_date,q.quote_date) day,
                   q.quote_price_cents*q.quote_quantity-q.received_amount_cents
                   -COALESCE((SELECT SUM(revenue_cents) FROM sales_returns
                              WHERE quote_id=q.id),0) due
            FROM quotes q LEFT JOIN shipment_snapshots ss ON ss.quote_id=q.id
            WHERE q.deleted_at IS NULL AND q.status='已出库'
        """
    else:
        table, owner, code, direction = "suppliers", "supplier_id", "AP", "payable"
        allocations = "supplier_payment_allocations"
        items = """
            SELECT b.supplier_id party,b.date day,b.purchase_price_cents*b.quantity
                   -COALESCE((SELECT SUM(amount_cents) FROM purchase_returns
                              WHERE batch_id=b.id),0)
                   -COALESCE((SELECT SUM(amount_cents) FROM supplier_payment_allocations
                              WHERE batch_id=b.id),0) due
            FROM batches b WHERE b.deleted_at IS NULL
        """
    # The payment preview requests one party. Restrict by original owner
    # before grouping, never by the owner of a linked order or refund. All
    # allocations, reversals and refunds of the selected payments still count.
    allocation_scope = payment_scope = ledger_scope = ""
    if party_id is not None:
        items += " AND q.customer_id=:party" if customer else " AND b.supplier_id=:party"
        allocation_scope = f"WHERE payment_id IN (SELECT id FROM payments WHERE {owner}=:party)"
        payment_scope = f"AND p.{owner}=:party"
        ledger_scope = f"AND l.{owner}=:party"
    rows = conn.execute(f"""
        WITH items AS ({items}),
        outstanding AS (
            SELECT party, SUM(due) amount,COUNT(*) n,MIN(day) oldest
            FROM items WHERE due>0 GROUP BY party
        ), applied AS (
            SELECT payment_id,SUM(amount_cents) amount FROM {allocations} {allocation_scope} GROUP BY payment_id
        ), refunded AS (
            SELECT payment_id,SUM(amount_cents) amount FROM payment_refund_allocations {allocation_scope} GROUP BY payment_id
        ), advances AS (
            SELECT p.{owner} party,
                   SUM(p.amount_cents-COALESCE(a.amount,0)-COALESCE(f.amount,0)) amount
            FROM payments p LEFT JOIN applied a ON a.payment_id=p.id
            LEFT JOIN refunded f ON f.payment_id=p.id
            WHERE p.type=:direction AND p.entry_kind='payment' {payment_scope}
              AND NOT EXISTS (SELECT 1 FROM payments r WHERE r.reversal_of_id=p.id)
            GROUP BY p.{owner}
        ), ledger AS (
            SELECT l.{owner} party,SUM(l.debit_cents-l.credit_cents)*:sign amount
            FROM ledger_lines l JOIN ledger_accounts a ON a.id=l.account_id
            WHERE a.code=:code {ledger_scope} GROUP BY l.{owner}
        )
        SELECT p.id,CASE WHEN p.deleted_at IS NULL THEN p.name ELSE p.name||'（已归档）' END AS name,
               p.deleted_at,p.wechat,p.phone,COALESCE(o.amount,0) open_cents,
               COALESCE(o.n,0) open_item_count,o.oldest oldest_open_date,
               COALESCE(v.amount,0) advance_cents,COALESCE(l.amount,0) balance_cents,
               EXISTS(SELECT 1 FROM finance_settings WHERE enabled_at IS NOT NULL) enabled
        FROM {table} p LEFT JOIN outstanding o ON o.party=p.id
        LEFT JOIN advances v ON v.party=p.id LEFT JOIN ledger l ON l.party=p.id
        WHERE (:party IS NULL OR p.id=:party)
        ORDER BY ABS(COALESCE(l.amount,0)) DESC,p.id
    """, {"direction": direction, "sign": 1 if customer else -1, "code": code, "party": party_id})
    result = []
    for raw in rows:
        row = dict(raw)
        due, advance, net = row["open_cents"], row["advance_cents"], row["balance_cents"]
        if not include_settled and not (due or advance or net):
            continue
        if not row["enabled"]:
            row["status"] = "未启用"
        elif due - advance != net or advance < 0:
            row["status"] = "待核对"
        elif due and advance:
            row["status"] = "应收及预收" if customer else "应付及预付"
        elif net > 0:
            row["status"] = "应收" if customer else "应付"
        elif net < 0:
            row["status"] = "预收" if customer else "预付"
        else:
            row["status"] = "已结清"
        result.append(row)
    return result


def list_counterparty_balances(kind: str, db_path=None, *, include_settled=False, party_id=None, conn=None):
    with read_snapshot(db_path, conn=conn) as conn:
        return counterparty_rows(conn, kind, include_settled=include_settled, party_id=party_id)


def get_profit_report(
    *,
    date_from: str,
    date_to: str,
    group_by: str = "quote",
    db_path=None,
    conn=None,
) -> list[dict]:
    grouping = {
        "quote": ("COALESCE(l.quote_id,0)", "CAST(l.quote_id AS TEXT)"),
        "customer": (
            "COALESCE(l.customer_id,0)",
            "COALESCE(CASE WHEN c.deleted_at IS NULL THEN c.name ELSE c.name||'（已归档）' END,'未关联客户')",
        ),
        "product": (
            "COALESCE(p.id,0)",
            "TRIM(COALESCE(p.series,'') || ' ' || COALESCE(p.cpu,''))",
        ),
        "month": ("SUBSTR(e.entry_date,1,7)", "SUBSTR(e.entry_date,1,7)"),
    }
    if group_by not in grouping:
        raise ValueError("unsupported profit grouping")
    key_expr, label_expr = grouping[group_by]
    with read_snapshot(db_path, conn=conn) as conn:
        return [
            dict(row)
            for row in conn.execute(
                f"""
                SELECT {key_expr} AS group_key,{label_expr} AS label,
                       COALESCE(SUM(
                           CASE WHEN a.code='SALES'
                                THEN l.credit_cents-l.debit_cents ELSE 0 END
                       ),0) AS sales_cents,
                       COALESCE(SUM(
                           CASE WHEN a.code='COGS'
                                THEN l.debit_cents-l.credit_cents ELSE 0 END
                       ),0) AS cogs_cents,
                       COALESCE(SUM(
                           CASE WHEN a.code='EXPENSE'
                                THEN l.debit_cents-l.credit_cents ELSE 0 END
                       ),0) AS expense_cents,
                       COALESCE(SUM(
                           CASE WHEN a.code='OTHER_INCOME'
                                THEN l.credit_cents-l.debit_cents ELSE 0 END
                       ),0) AS other_income_cents
                FROM ledger_lines l
                JOIN ledger_entries e ON e.id=l.entry_id
                JOIN ledger_accounts a ON a.id=l.account_id
                LEFT JOIN quotes q ON q.id=l.quote_id
                LEFT JOIN customers c ON c.id=COALESCE(l.customer_id,q.customer_id)
                LEFT JOIN batches b ON b.id=COALESCE(l.batch_id,q.batch_id)
                LEFT JOIN products p ON p.id=b.product_id
                WHERE e.entry_date BETWEEN ? AND ?
                  AND a.code IN ('SALES','COGS','EXPENSE','OTHER_INCOME')
                GROUP BY {key_expr}
                ORDER BY sales_cents DESC,label
                """,
                (date_from, date_to),
            ).fetchall()
        ]


def finance_workspace_snapshot(db_path=None, *, dashboard, daily, profit, audit, include_settled):
    """Read the five finance views at one commit, retaining each view's filters."""
    with read_snapshot(db_path) as conn:
        state = get_finance_setup_state(conn=conn)
        data = {"state": state}
        if not state["enabled"]:
            return data
        data["dashboard"] = get_finance_dashboard(**dashboard, conn=conn)
        data["accounts"] = list_financial_accounts(include_inactive=True, conn=conn)
        data["daily"] = list_operating_entries(limit=None, **daily, conn=conn)
        for kind in ("customer", "supplier"):
            data[kind] = list_counterparty_balances(kind, include_settled=include_settled, conn=conn)
        data["profit"] = get_profit_report(**profit, conn=conn)
        data["audit"] = list_operating_entries(limit=None, **audit, conn=conn)
        return data


def finance_export_snapshot(date_from: str, date_to: str, db_path=None) -> dict:
    """Collect all sheets before formatting the file, even when a receipt arrives mid-read."""
    with read_snapshot(db_path) as conn:
        period = dict(date_from=date_from, date_to=date_to, conn=conn)
        return {
            "dashboard": get_finance_dashboard(**period),
            "accounts": list_financial_accounts(include_inactive=True, conn=conn),
            "transactions": list_account_transactions(**period),
            "entries": list_operating_entries(limit=None, **period),
            "customer": counterparty_rows(conn, "customer"),
            "supplier": counterparty_rows(conn, "supplier"),
            "profit": get_profit_report(**period),
        }


def get_customer_actual_performance(customer_id: int, db_path=None, *, conn=None) -> dict:
    """All-time actual customer performance from posted ledger events."""
    with read_snapshot(db_path, conn=conn) as conn:
        setting = conn.execute(
            "SELECT enabled_at FROM finance_settings WHERE id=1"
        ).fetchone()
        enabled_at = setting["enabled_at"] if setting else None
        history = [
            dict(row)
            for row in conn.execute(
                """
                SELECT ss.quote_id AS id,ss.shipped_date AS business_date,q.remark,
                       p.series,p.cpu,p.ram,p.storage,p.gpu,p.screen,p.note,
                       ss.quantity-COALESCE((
                           SELECT SUM(sr.quantity) FROM sales_returns sr
                           WHERE sr.quote_id=ss.quote_id
                       ),0) AS actual_quantity,
                       COALESCE((
                           SELECT SUM(l.credit_cents-l.debit_cents)
                           FROM ledger_lines l JOIN ledger_accounts a ON a.id=l.account_id
                           WHERE l.quote_id=ss.quote_id AND a.code='SALES'
                       ),0) AS actual_sales_cents,
                       COALESCE((
                           SELECT SUM(l.debit_cents-l.credit_cents)
                           FROM ledger_lines l JOIN ledger_accounts a ON a.id=l.account_id
                           WHERE l.quote_id=ss.quote_id AND a.code='COGS'
                       ),0) AS actual_cost_cents
                FROM shipment_snapshots ss
                JOIN quotes q ON q.id=ss.quote_id
                JOIN batches b ON b.id=q.batch_id
                JOIN products p ON p.id=b.product_id
                WHERE q.customer_id=? AND q.deleted_at IS NULL
                ORDER BY ss.shipped_date DESC,ss.id DESC
                """,
                (customer_id,),
            ).fetchall()
        ]
    for row in history:
        row["actual_profit_cents"] = (
            row["actual_sales_cents"] - row["actual_cost_cents"]
        )
    earliest = min((row["business_date"] for row in history), default=None)
    complete = bool(enabled_at and (earliest is None or earliest >= enabled_at))
    return {
        "history": history,
        "total_quotes": len(history),
        "total_amount_cents": sum(row["actual_sales_cents"] for row in history),
        "total_profit_cents": sum(row["actual_profit_cents"] for row in history),
        "total_quantity": sum(row["actual_quantity"] for row in history),
        "enabled_at": enabled_at,
        "history_complete": complete,
    }


def get_missing_supplier_ledger_balances(conn) -> dict[int, int]:
    """Propose AP balances only when the supplier cache is NULL and the ledger is enabled."""
    rows = conn.execute(
        """
        SELECT s.id, COALESCE(SUM(l.credit_cents-l.debit_cents),0) AS balance_cents
        FROM suppliers s
        JOIN finance_settings f ON f.id=1 AND f.enabled_at IS NOT NULL
        JOIN ledger_accounts a ON a.code='AP' AND a.is_system=1
        LEFT JOIN ledger_lines l ON l.supplier_id=s.id AND l.account_id=a.id
        WHERE s.balance_cents IS NULL
        GROUP BY s.id
        HAVING COUNT(CASE WHEN l.id IS NOT NULL AND (
            typeof(l.debit_cents)!='integer' OR typeof(l.credit_cents)!='integer'
        ) THEN 1 END)=0
        ORDER BY s.id
        """
    )
    return {row["id"]: row["balance_cents"] for row in rows}


def collect_finance_reconciliation_snapshot(db_path=None, *, conn=None) -> dict:
    owns_connection = conn is None
    if owns_connection:
        conn = connect(db_path, read_only=True)
    try:
        enabled = bool(
            conn.execute(
                "SELECT enabled_at FROM finance_settings WHERE id=1"
            ).fetchone()["enabled_at"]
        )
        unbalanced = [
            dict(row)
            for row in conn.execute(
                """
                SELECT e.id,SUM(l.debit_cents) AS debit_cents,
                       SUM(l.credit_cents) AS credit_cents
                FROM ledger_entries e
                JOIN ledger_lines l ON l.entry_id=e.id
                GROUP BY e.id
                HAVING SUM(l.debit_cents)!=SUM(l.credit_cents)
                """
            ).fetchall()
        ]
        customer_balances = [
            dict(row)
            for row in conn.execute(
                """
                SELECT c.id,c.name,
                       COALESCE((
                           SELECT SUM(
                               q.quote_price_cents * q.quote_quantity
                               - q.received_amount_cents
                               - COALESCE((
                                   SELECT SUM(sr.revenue_cents)
                                   FROM sales_returns sr WHERE sr.quote_id=q.id
                                 ), 0)
                           )
                           FROM quotes q
                           WHERE q.customer_id=c.id AND q.status='已出库'
                             AND q.deleted_at IS NULL
                       ), 0) - COALESCE((
                           SELECT SUM(
                               CASE WHEN p.entry_kind='reversal'
                                    THEN -p.amount_cents ELSE p.amount_cents END
                               - COALESCE((
                                   SELECT SUM(pa.amount_cents)
                                   FROM payment_allocations pa
                                   WHERE pa.payment_id=p.id
                                 ), 0)
                           )
                           FROM payments p
                           WHERE p.customer_id=c.id
                             AND p.type='receivable'
                       ), 0) + COALESCE((
                           SELECT SUM(sr.cash_refund_cents)
                           FROM sales_returns sr
                           JOIN quotes rq ON rq.id=sr.quote_id
                           WHERE rq.customer_id=c.id
                       ), 0) AS business_cents,
                       COALESCE(SUM(l.debit_cents-l.credit_cents),0)
                           AS ledger_cents
                FROM customers c
                LEFT JOIN ledger_lines l ON l.customer_id=c.id
                    AND l.account_id=(
                        SELECT id FROM ledger_accounts WHERE code='AR'
                    )
                GROUP BY c.id
                HAVING business_cents!=ledger_cents
                """
            ).fetchall()
        ]
        supplier_balances = [
            dict(row)
            for row in conn.execute(
                """
                SELECT s.id,s.name,s.balance_cents,
                       COALESCE(SUM(l.credit_cents-l.debit_cents),0)
                           AS ledger_cents
                FROM suppliers s
                LEFT JOIN ledger_lines l ON l.supplier_id=s.id
                    AND l.account_id=(
                        SELECT id FROM ledger_accounts WHERE code='AP'
                    )
                GROUP BY s.id
                HAVING balance_cents!=ledger_cents
                """
            ).fetchall()
        ]
        inventory = conn.execute(
            """
            SELECT
                COALESCE((
                    SELECT SUM(remaining*purchase_price_cents)
                    FROM batches WHERE deleted_at IS NULL
                ),0) AS business_cents,
                COALESCE((
                    SELECT SUM(l.debit_cents-l.credit_cents)
                    FROM ledger_lines l
                    WHERE l.account_id=(
                        SELECT id FROM ledger_accounts WHERE code='INVENTORY'
                    )
                ),0) AS ledger_cents
            """
        ).fetchone()
        movement_inventory_cents = int(conn.execute(
            """SELECT COALESCE(SUM(im.quantity_delta*im.unit_cost_cents),0)
               FROM inventory_movements im JOIN batches b ON b.id=im.batch_id
               WHERE b.deleted_at IS NULL"""
        ).fetchone()[0])
        allocation_issues = [dict(row) for row in conn.execute(
            """
            WITH costs AS (
                SELECT entry_id,SUM(debit_cents-credit_cents) AS cost
                FROM ledger_lines
                WHERE account_id=(SELECT id FROM ledger_accounts WHERE code='COGS')
                GROUP BY entry_id
            )
            SELECT ss.id,ss.quantity,ss.cost_cents,
                   COALESCE(SUM(sa.quantity),0) allocated_quantity,
                   COALESCE(SUM(sa.cost_cents),0) allocated_cost,
                   COALESCE(costs.cost,0) shipment_ledger_cost
            FROM shipment_snapshots ss
            LEFT JOIN costs ON costs.entry_id=ss.ledger_entry_id
            LEFT JOIN shipment_allocations sa ON sa.shipment_snapshot_id=ss.id
            GROUP BY ss.id
            HAVING ss.quantity!=allocated_quantity OR ss.cost_cents!=allocated_cost
                OR ss.cost_cents!=shipment_ledger_cost
            """
        ).fetchall()]
        movement_issues = [dict(row) for row in conn.execute(
            """
            SELECT b.id,b.remaining,COALESCE(SUM(im.quantity_delta),0) movement_balance
            FROM batches b LEFT JOIN inventory_movements im ON im.batch_id=b.id
            GROUP BY b.id HAVING b.remaining!=movement_balance
            UNION ALL
            SELECT sa.batch_id,NULL,NULL FROM shipment_allocations sa
            JOIN shipment_snapshots ss ON ss.id=sa.shipment_snapshot_id
            JOIN quotes q ON q.id=ss.quote_id
            JOIN batches qb ON qb.id=q.batch_id
            JOIN batches ab ON ab.id=sa.batch_id
            WHERE qb.product_id!=ab.product_id
            UNION ALL
            SELECT sa.batch_id,NULL,NULL FROM shipment_allocations sa
            WHERE NOT EXISTS(
                SELECT 1 FROM inventory_movements im
                WHERE im.shipment_allocation_id=sa.id
                  AND im.movement_type='sales_shipment'
            )
            UNION ALL
            SELECT sa.batch_id,NULL,NULL FROM shipment_allocations sa
            WHERE COALESCE((
                SELECT SUM(im.quantity_delta) FROM inventory_movements im
                WHERE im.shipment_allocation_id=sa.id
                  AND im.movement_type='sales_return'
            ),0)>sa.quantity
            UNION ALL
            SELECT q.batch_id,NULL,NULL FROM sales_returns sr
            JOIN quotes q ON q.id=sr.quote_id
            WHERE sr.restock_quantity>COALESCE((
                SELECT SUM(im.quantity_delta) FROM inventory_movements im
                WHERE im.source_type='sales_return'
                  AND im.source_id=CAST(sr.id AS TEXT)
                  AND im.movement_type='sales_return'
            ),0)
            """
        ).fetchall()]
        movement_issues.extend(dict(row) for row in conn.execute(
            """SELECT sr.quote_id AS id,NULL AS remaining,NULL AS movement_balance
               FROM sales_returns sr LEFT JOIN sales_return_allocations ra
                 ON ra.sales_return_id=sr.id
               GROUP BY sr.id HAVING sr.quantity!=COALESCE(SUM(ra.quantity),0)
                 OR sr.restock_quantity!=COALESCE(SUM(ra.restock_quantity),0)
               UNION ALL
               SELECT sa.batch_id,NULL,NULL FROM shipment_allocations sa
               JOIN sales_return_allocations ra ON ra.shipment_allocation_id=sa.id
               GROUP BY sa.id HAVING SUM(ra.quantity)>sa.quantity"""
        ).fetchall())
        sn_issues = [
            {"id": None, "sn_list": sn}
            for sn in duplicate_active_shipped_sns(conn)
        ]
        sn_ownership = []
        for row in conn.execute(
            """
            SELECT ra.id,ra.sales_return_id,ra.shipment_allocation_id,
                   ra.restock_quantity,ra.sn_list AS return_sn_list,
                   sa.sn_list AS shipment_sn_list
            FROM sales_return_allocations ra
            JOIN shipment_allocations sa ON sa.id=ra.shipment_allocation_id
            WHERE ra.restock_quantity>0 AND TRIM(COALESCE(sa.sn_list,''))!=''
            """
        ).fetchall():
            returned_sns = normalize_sn_list(row["return_sn_list"])
            shipment_sns = set(normalize_sn_list(row["shipment_sn_list"]))
            if (len(returned_sns) != row["restock_quantity"]
                    or len(set(returned_sns)) != len(returned_sns)
                    or not set(returned_sns).issubset(shipment_sns)):
                sn_ownership.append({
                    **dict(row),
                    "confirmed_count": len(returned_sns),
                    "difference": row["restock_quantity"] - len(returned_sns),
                })
        shipment_issues = [
            dict(row)
            for row in conn.execute(
                """
                SELECT q.id
                FROM quotes q
                LEFT JOIN shipment_snapshots ss ON ss.quote_id=q.id
                WHERE q.deleted_at IS NULL
                  AND q.status IN ('已出库','已收款')
                  AND ss.id IS NULL
                  AND EXISTS(
                      SELECT 1 FROM ledger_entries e
                      WHERE e.source_type='quote'
                        AND e.source_id=CAST(q.id AS TEXT)
                        AND e.event_type='sales_shipment'
                  )
                """
            ).fetchall()
        ]
        sales_return_issues = [
            dict(row)
            for row in conn.execute(
                """
                SELECT ss.quote_id,ss.quantity,
                       COALESCE(SUM(sr.quantity),0) AS returned_quantity
                FROM shipment_snapshots ss
                LEFT JOIN sales_returns sr ON sr.quote_id=ss.quote_id
                GROUP BY ss.quote_id
                HAVING returned_quantity>ss.quantity
                """
            ).fetchall()
        ]
        customer_allocations = [
            dict(row)
            for row in conn.execute(
                """
                SELECT p.id,p.amount_cents,p.entry_kind,
                       COALESCE((SELECT SUM(pra.amount_cents)
                                 FROM payment_refund_allocations pra
                                 WHERE pra.payment_id=p.id),0) AS refunded_cents,
                       COALESCE((SELECT SUM(a.amount_cents) FROM payment_allocations a
                                 WHERE a.payment_id=p.id),0) AS allocated_cents
                FROM payments p
                WHERE p.type='receivable'
                  AND (
                    (p.entry_kind='payment' AND (
                        COALESCE((SELECT SUM(a.amount_cents) FROM payment_allocations a
                                  WHERE a.payment_id=p.id),0)<0
                        OR COALESCE((SELECT SUM(a.amount_cents) FROM payment_allocations a
                                    WHERE a.payment_id=p.id),0)>(p.amount_cents-COALESCE((
                            SELECT SUM(pra.amount_cents) FROM payment_refund_allocations pra
                            WHERE pra.payment_id=p.id
                        ),0))
                    ))
                    OR (p.entry_kind='reversal' AND (
                        COALESCE((SELECT SUM(a.amount_cents) FROM payment_allocations a
                                  WHERE a.payment_id=p.id),0)>0
                        OR COALESCE((SELECT SUM(a.amount_cents) FROM payment_allocations a
                                    WHERE a.payment_id=p.id),0)<-p.amount_cents
                    ))
                  )
                """
            ).fetchall()
        ]
        supplier_allocations = [
            dict(row)
            for row in conn.execute(
                """
                SELECT p.id,p.amount_cents,p.entry_kind,
                       COALESCE((SELECT SUM(pra.amount_cents)
                                 FROM payment_refund_allocations pra
                                 WHERE pra.payment_id=p.id),0) AS refunded_cents,
                       COALESCE((SELECT SUM(a.amount_cents) FROM supplier_payment_allocations a
                                 WHERE a.payment_id=p.id),0) AS allocated_cents
                FROM payments p
                WHERE p.type='payable'
                  AND (
                    (p.entry_kind='payment' AND (
                        COALESCE((SELECT SUM(a.amount_cents) FROM supplier_payment_allocations a
                                  WHERE a.payment_id=p.id),0)<0
                        OR COALESCE((SELECT SUM(a.amount_cents) FROM supplier_payment_allocations a
                                    WHERE a.payment_id=p.id),0)>(p.amount_cents-COALESCE((
                            SELECT SUM(pra.amount_cents) FROM payment_refund_allocations pra
                            WHERE pra.payment_id=p.id
                        ),0))
                    ))
                    OR (p.entry_kind='reversal' AND (
                        COALESCE((SELECT SUM(a.amount_cents) FROM supplier_payment_allocations a
                                  WHERE a.payment_id=p.id),0)>0
                        OR COALESCE((SELECT SUM(a.amount_cents) FROM supplier_payment_allocations a
                                    WHERE a.payment_id=p.id),0)<-p.amount_cents
                    ))
                  )
                """
            ).fetchall()
        ]
        refund_sources = [
            dict(row)
            for row in conn.execute(
                """
                SELECT sr.id,sr.cash_refund_cents,
                       COALESCE(SUM(pra.amount_cents),0) AS attributed_cents,
                       'customer' AS owner_type,q.customer_id AS owner_id
                FROM sales_returns sr
                JOIN quotes q ON q.id=sr.quote_id
                LEFT JOIN payment_refund_allocations pra
                  ON pra.sales_return_id=sr.id
                WHERE sr.cash_refund_cents>0
                GROUP BY sr.id
                HAVING attributed_cents!=sr.cash_refund_cents
                UNION ALL
                SELECT pr.id,pr.cash_refund_cents,
                       COALESCE(SUM(pra.amount_cents),0) AS attributed_cents,
                       'supplier' AS owner_type,pr.supplier_id AS owner_id
                FROM purchase_returns pr
                LEFT JOIN payment_refund_allocations pra
                  ON pra.purchase_return_id=pr.id
                WHERE pr.cash_refund_cents>0
                GROUP BY pr.id
                HAVING attributed_cents!=pr.cash_refund_cents
                """
            ).fetchall()
        ]
        invalid_refund_sources = [
            dict(row)
            for row in conn.execute(
                """
                SELECT a.id,a.payment_id,a.sales_return_id,a.purchase_return_id,
                       a.amount_cents,p.entry_kind,r.id AS reversal_id
                FROM payment_refund_allocations a
                JOIN payments p ON p.id=a.payment_id
                LEFT JOIN payments r ON r.reversal_of_id=p.id
                LEFT JOIN sales_returns sr ON sr.id=a.sales_return_id
                LEFT JOIN quotes q ON q.id=sr.quote_id
                LEFT JOIN purchase_returns pr ON pr.id=a.purchase_return_id
                WHERE p.entry_kind!='payment' OR r.id IS NOT NULL
                   OR (a.sales_return_id IS NOT NULL AND
                       (p.type!='receivable' OR p.customer_id IS NOT q.customer_id))
                   OR (a.purchase_return_id IS NOT NULL AND
                       (p.type!='payable' OR p.supplier_id IS NOT pr.supplier_id))
                """
            )
        ]
        quote_statuses = [
            dict(row)
            for row in conn.execute(
                """
                SELECT q.id,q.status,q.received_amount_cents,
                       q.quote_price_cents*q.quote_quantity-COALESCE((
                           SELECT SUM(sr.revenue_cents) FROM sales_returns sr
                           WHERE sr.quote_id=q.id
                       ),0) AS net_cents,
                       ss.id AS shipment_snapshot_id,
                       ss.quantity AS shipped_quantity,
                       COALESCE((SELECT SUM(sr.quantity) FROM sales_returns sr
                                 WHERE sr.quote_id=q.id),0) AS returned_quantity,
                       EXISTS(
                           SELECT 1 FROM ledger_entries e
                           WHERE e.source_type='quote' AND e.source_id=CAST(q.id AS TEXT)
                             AND e.event_type='sales_shipment'
                       ) AS shipment_ledger
                FROM quotes q LEFT JOIN shipment_snapshots ss ON ss.quote_id=q.id
                WHERE q.deleted_at IS NULL AND (
                    (q.status IN ('已出库','已收款','已全退')
                     AND (ss.id IS NULL OR shipment_ledger=0))
                    OR (q.status='已收款' AND q.received_amount_cents!=(
                        q.quote_price_cents*q.quote_quantity-COALESCE((
                            SELECT SUM(sr.revenue_cents) FROM sales_returns sr
                            WHERE sr.quote_id=q.id
                        ),0)
                    ))
                    OR (q.status='已全退' AND (
                        ss.id IS NULL OR returned_quantity<ss.quantity
                    ))
                    OR (q.status IN ('待确认','已报价') AND ss.id IS NOT NULL)
                    OR (ss.id IS NOT NULL AND q.status IN ('已出库','已收款','已全退')
                        AND (q.paid IS NOT CASE WHEN net_cents>0 AND q.received_amount_cents>=net_cents
                                               THEN '是' ELSE '否' END
                          OR (q.status='已出库' AND net_cents>0 AND q.received_amount_cents>=net_cents)
                          OR (q.status!='已全退' AND returned_quantity>=ss.quantity)))
                )
                """
            ).fetchall()
        ]
        return {
            "enabled": enabled,
            "unbalanced_entries": unbalanced,
            "customer_balances": customer_balances,
            "supplier_balances": supplier_balances,
            "inventory": dict(inventory),
            "movement_inventory_cents": movement_inventory_cents,
            "shipment_snapshots": shipment_issues,
            "sales_returns": sales_return_issues,
            "customer_allocations": customer_allocations,
            "supplier_allocations": supplier_allocations,
            "refund_sources": refund_sources,
            "invalid_refund_sources": invalid_refund_sources,
            "shipment_allocations": allocation_issues,
            "inventory_movements": movement_issues,
            "inventory_sns": sn_issues,
            "sn_ownership": sn_ownership,
            "quote_statuses": quote_statuses,
        }
    finally:
        if owns_connection:
            conn.close()


def get_monthly_activity(date_from: str, date_to: str, db_path=None) -> dict:
    """Shipment counts and actual customer cash; inclusive business dates."""
    conn = connect(db_path, read_only=True)
    try:
        enabled = conn.execute("SELECT enabled_at FROM finance_settings WHERE id=1").fetchone()
        count = conn.execute(
            "SELECT COUNT(*) FROM shipment_snapshots WHERE shipped_date BETWEEN ? AND ?",
            (date_from, date_to),
        ).fetchone()[0]
        quantities = {row["product_id"]: row["quantity"] for row in conn.execute(
            """SELECT product_id,SUM(quantity) quantity FROM (
                SELECT b.product_id,ss.quantity FROM shipment_snapshots ss
                JOIN quotes q ON q.id=ss.quote_id JOIN batches b ON b.id=q.batch_id
                WHERE ss.shipped_date BETWEEN ? AND ?
                UNION ALL
                SELECT b.product_id,-sr.quantity FROM sales_returns sr
                JOIN quotes q ON q.id=sr.quote_id JOIN batches b ON b.id=q.batch_id
                WHERE sr.return_date BETWEEN ? AND ?
            ) GROUP BY product_id""", (date_from, date_to, date_from, date_to),
        )}
        cash = conn.execute(
            """SELECT COALESCE(SUM(l.debit_cents-l.credit_cents),0)
               FROM ledger_lines l JOIN ledger_entries e ON e.id=l.entry_id
               JOIN ledger_accounts a ON a.id=l.account_id
               WHERE a.is_system=0 AND a.account_type='asset'
                 AND e.entry_date BETWEEN ? AND ?
                 AND e.event_type IN ('customer_receipt','customer_receipt_reversal',
                                      'sales_return','sales_return_reversal')""",
            (date_from, date_to),
        ).fetchone()[0]
        return {"enabled_at": enabled[0] if enabled else None,
                "order_count": count, "quantities": quantities, "cash_cents": cash}
    finally:
        conn.close()
