"""Read-only search and drill-down, with explicit historical projections."""
from contextlib import closing
from dataclasses import dataclass
from src.models.connection import connect
from src.models.finance_queries import counterparty_rows
from src.models.finance_repository import list_supplier_payable_batches
from src.models.inventory_repository import normalize_sn_list, shipped_sn_keys
from src.models.repositories import list_fifo_receivable_quotes
from src.models.startup_history import _HISTORY
from src.utils.matching import rank
from src.utils.money import format_yuan


@dataclass(frozen=True)
class Hit:
    kind: str
    number: int
    label: str
    info: str = ""
    deleted: bool = False
    sn: str = ""
    day: str = ""

    @property
    def key(self):
        return self.kind, self.number, self.sn


# All joins below include historical objects. Active-only lookups remain separate.
CATALOG = {
    "客户": "SELECT id,name,phone,deleted_at,'',wechat,qq,note FROM customers",
    "供应商": "SELECT id,name,phone,deleted_at,'',wechat,qq,note FROM suppliers",
    "报价": """SELECT q.id,coalesce(c.name,'未指定')||coalesce(' #'||c.id,'')||CASE WHEN c.deleted_at IS NULL THEN '' ELSE '（已归档）' END,
        p.series||' · 批次 #'||b.id,coalesce(q.deleted_at,b.deleted_at,p.deleted_at),
        q.quote_date,q.remark,p.cpu,c.phone FROM quotes q JOIN batches b ON b.id=q.batch_id
        JOIN products p ON p.id=b.product_id LEFT JOIN customers c ON c.id=q.customer_id""",
    "机型": """SELECT id,series,coalesce(cpu,'')||' '||coalesce(ram,'')||' '||coalesce(storage,''),
        deleted_at,'',gpu,screen,note FROM products""",
    "批次": """SELECT b.id,p.series,coalesce(s.name,'未指定')||coalesce(' #'||s.id,'')||CASE WHEN s.deleted_at IS NULL THEN '' ELSE '（已归档）' END,
        coalesce(b.deleted_at,p.deleted_at),b.date,b.remark,p.cpu FROM batches b
        JOIN products p ON p.id=b.product_id LEFT JOIN suppliers s ON s.id=b.supplier_id""",
}
HISTORY = {"历史报价": "quotes", "出库记录": "shipments", "库存流水": "movements",
           "收付款记录": "payments", "账本凭证": "ledger"}


def serials(conn, token):
    sources = """SELECT product_id,sn_list FROM batches
        UNION ALL SELECT product_id,sn_list FROM inventory_movements
        UNION ALL SELECT b.product_id,a.sn_list FROM shipment_allocations a JOIN batches b ON b.id=a.batch_id
        UNION ALL SELECT b.product_id,r.sn_list FROM sales_return_allocations r
        JOIN shipment_allocations a ON a.id=r.shipment_allocation_id JOIN batches b ON b.id=a.batch_id
        UNION ALL SELECT product_id,sn FROM sn_attribution_reviews"""
    seen = set()
    for pid, codes, name, cpu, deleted in conn.execute(f"""
        SELECT x.product_id,x.sn_list,p.series,p.cpu,p.deleted_at FROM ({sources}) x
        JOIN products p ON p.id=x.product_id WHERE instr(x.sn_list,?)>0""", (token,)):
        for sn in normalize_sn_list(codes):
            if token in sn and (pid, sn) not in seen:
                seen.add((pid, sn))
                yield Hit("SN", pid, sn, f"{name} {cpu or ''} · 机型 #{pid}", bool(deleted), sn)


def find_hits(db_path, keyword, *, readonly=False):
    token = keyword.strip()
    if not token:
        return []
    found = []
    with closing(connect(db_path, read_only=True)) as conn:
        conn.execute("BEGIN")
        if readonly:
            # Only fields already exposed by StartupHistory. One hit per voucher.
            for kind, view in HISTORY.items():
                seen = set()
                for row in conn.execute(_HISTORY[view][0]):
                    score = 0 if str(row[0]) == token.lstrip("#") else rank(token, *row)
                    if score is not None and row[0] not in seen:
                        seen.add(row[0])
                        found.append((score, Hit(kind, row[0], kind, str(row[2] or ""),
                                                 view == "quotes" and bool(row[-1]), day=row[1] or "")))
        else:
            for kind, sql in CATALOG.items():
                for number, title, info, deleted, day, *extra in conn.execute(sql):
                    score = 0 if str(number) == token.lstrip("#") else rank(token, title, info, *extra)
                    if score is not None:
                        found.append((score, Hit(kind, number, title or "", info or "",
                                                 bool(deleted), day=day or "")))
            for hit in serials(conn, token):
                found.append((0 if hit.sn == token else 3, hit))
    found.sort(key=lambda pair: (pair[0], -pair[1].number))
    return [hit for _, hit in found]


def pending(conn, customer, owner):
    if customer:
        return {q["id"]: q["net_total_cents"] - q["received_amount_cents"]
                for q in list_fifo_receivable_quotes(conn, owner)}
    return {b["id"]: b["payable_cents"] - b["allocated_cents"]
            for b in list_supplier_payable_batches(conn, owner)
            if b["payable_cents"] > b["allocated_cents"]}


def read_detail(db_path, kind, number):
    """Read a fresh selection and its links from one snapshot. No UI state is trusted."""
    with closing(connect(db_path, read_only=True)) as conn:
        conn.execute("BEGIN")
        table = {"客户": "customers", "供应商": "suppliers", "报价": "quotes",
                 "机型": "products", "批次": "batches"}[kind]
        row = conn.execute(f"SELECT * FROM {table} WHERE id=?", (number,)).fetchone()
        if not row:
            raise ValueError("原记录已不可见，请刷新")
        data = dict(row)
        data["enabled"] = bool(conn.execute(
            "SELECT 1 FROM finance_settings WHERE id=1 AND enabled_at IS NOT NULL").fetchone())
        links = data["links"] = []
        if kind in ("客户", "供应商"):
            customer = kind == "客户"
            balances = counterparty_rows(conn, "customer" if customer else "supplier",
                                         include_settled=True, party_id=number)
            data["balance"] = balances[0] if balances else None
            due = pending(conn, customer, number) if data["enabled"] else {}
            sql = ("""SELECT q.id,q.quote_date,p.series,q.deleted_at FROM quotes q
                JOIN batches b ON q.batch_id=b.id JOIN products p ON p.id=b.product_id
                WHERE q.customer_id=? ORDER BY q.quote_date DESC,q.id DESC""" if customer else
                """SELECT b.id,b.date,p.series,b.deleted_at FROM batches b JOIN products p ON p.id=b.product_id
                WHERE b.supplier_id=? ORDER BY b.date DESC,b.id DESC""")
            for i, day, title, deleted in conn.execute(sql, (number,)):
                links.append(Hit("报价" if customer else "批次", i, title,
                                 "未结 " + format_yuan(due[i], decimals=2) if i in due else "",
                                 bool(deleted), day=day or ""))
            links.sort(key=lambda h: not h.info)
            owner = "customer_id" if customer else "supplier_id"
            for i, day, entry, amount in conn.execute(
                    f"SELECT id,pay_date,entry_kind,amount_cents FROM payments WHERE {owner}=? ORDER BY pay_date DESC,id DESC",
                    (number,)):
                links.append(Hit("收付款", i, ("收款" if customer else "付款") +
                                 (" · 冲销" if entry == "reversal" else ""),
                                 format_yuan(amount, decimals=2), day=day or ""))
        elif kind == "机型":
            for i, day, title, deleted in conn.execute("""SELECT b.id,b.date,s.name,b.deleted_at
                FROM batches b LEFT JOIN suppliers s ON s.id=b.supplier_id WHERE product_id=?
                ORDER BY b.date DESC,b.id DESC""", (number,)):
                links.append(Hit("批次", i, title or "未指定供应商", deleted=bool(deleted), day=day or ""))
        else:
            batch = kind == "批次"
            bid = number if batch else data["batch_id"]
            model = conn.execute("""SELECT p.*,b.deleted_at batch_deleted FROM products p
                JOIN batches b ON b.product_id=p.id WHERE b.id=?""", (bid,)).fetchone()
            data["model"] = dict(model)
            data["deleted_at"] = data["deleted_at"] or model["batch_deleted"] or model["deleted_at"]
            owner = data["supplier_id" if batch else "customer_id"]
            if owner:
                party = "suppliers" if batch else "customers"
                name, deleted = conn.execute(f"SELECT name,deleted_at FROM {party} WHERE id=?", (owner,)).fetchone()
                links.append(Hit("供应商" if batch else "客户", owner, name, deleted=bool(deleted)))
                if deleted:
                    data["party_archived_at"] = deleted
            data["due"] = pending(conn, not batch, owner).get(number, 0) if owner and data["enabled"] else 0
            if batch:
                links.append(Hit("机型", model["id"], model["series"], deleted=bool(model["deleted_at"])))
                for day, typ, qty, codes, entry, qid in conn.execute("""
                    SELECT m.movement_date,m.movement_type,m.quantity_delta,m.sn_list,m.ledger_entry_id,s.quote_id
                    FROM inventory_movements m LEFT JOIN shipment_allocations a ON a.id=m.shipment_allocation_id
                    LEFT JOIN shipment_snapshots s ON s.id=a.shipment_snapshot_id WHERE m.batch_id=? ORDER BY m.id""", (bid,)):
                    if entry:
                        links.append(Hit("凭证", entry, typ, f"{qty:+} 台  {codes or ''}", day=day))
                    if qid:
                        links.append(Hit("报价", qid, "关联出库", day=day))
                data["stock"] = conn.execute("SELECT coalesce(sum(quantity_delta),0) FROM inventory_movements WHERE batch_id=?", (bid,)).fetchone()[0]
            else:
                links.append(Hit("批次", bid, "报价批次", deleted=bool(model["batch_deleted"])))
                for day, entry, i, qty, codes in conn.execute("""SELECT s.shipped_date,s.ledger_entry_id,
                    a.batch_id,a.quantity,a.sn_list FROM shipment_snapshots s JOIN shipment_allocations a
                    ON a.shipment_snapshot_id=s.id WHERE s.quote_id=?""", (number,)):
                    links.append(Hit("批次", i, "出库分配", f"{qty} 台  {codes or ''}", day=day))
                    links.append(Hit("凭证", entry, "销售出库", day=day))
                for day, entry, qty, back in conn.execute(
                        "SELECT return_date,ledger_entry_id,quantity,restock_quantity FROM sales_returns WHERE quote_id=?", (number,)):
                    links.append(Hit("凭证", entry, "销售退货", f"{qty} 台 · 回库 {back} 台", day=day))
            allocation = "supplier_payment_allocations" if batch else "payment_allocations"
            col = "batch_id" if batch else "quote_id"
            for i, day, amount in conn.execute(f"""SELECT p.id,p.pay_date,a.amount_cents FROM {allocation} a
                JOIN payments p ON p.id=a.payment_id WHERE a.{col}=?""", (number,)):
                links.append(Hit("收付款", i, "当前分配", format_yuan(amount, decimals=2), day=day))
        return data


def lifecycle(sn, db_path=None, *, product_id=None):
    serial = (sn or "").strip()
    empty = dict(sn=serial, events=[], evidence=[], choices=[])
    if not serial:
        return dict(empty, status="未输入")
    with closing(connect(db_path, read_only=True)) as conn:
        conn.execute("BEGIN")
        choices = [h for h in serials(conn, serial) if h.sn == serial]
        if product_id is None and len(choices) > 1:
            return dict(empty, status="请选择机型", choices=choices,
                        evidence=[h.info for h in choices])
        match = next((h for h in choices if product_id in (None, h.number)), None)
        if not match:
            return dict(empty, status="未找到")
        pid = match.number
        events, issues = [], []
        batches = set()
        receipts, sold, back = set(), {}, set()
        model = conn.execute("SELECT series,cpu FROM products WHERE id=?", (pid,)).fetchone()

        def add(row, kind, restock=None):
            batches.add(row["batch_id"])
            events.append(dict(kind=kind, business_date=row["day"], record_time=row["stamp"],
                               event_id=row["id"], batch_id=row["batch_id"], product_id=pid,
                               quote_id=row["qid"], customer_name=row["customer"] or "",
                               series=model[0], cpu=model[1] or "", restock=restock))

        for r in conn.execute("""SELECT m.id,m.movement_date day,m.created_at stamp,m.batch_id,
                m.movement_type,m.sn_list,m.quantity_delta,m.shipment_allocation_id aid,
                m.source_id,s.quote_id qid,c.name customer FROM inventory_movements m
                LEFT JOIN shipment_allocations a ON m.shipment_allocation_id=a.id
                LEFT JOIN shipment_snapshots s ON s.id=a.shipment_snapshot_id
                LEFT JOIN quotes q ON q.id=s.quote_id LEFT JOIN customers c ON c.id=q.customer_id
                WHERE m.product_id=? ORDER BY m.id""", (pid,)):
            codes = normalize_sn_list(r["sn_list"])
            if serial not in codes:
                continue
            if len(codes) != abs(r["quantity_delta"]) or codes.count(serial) != 1:
                issues.append("库存流水数量与 SN 不符")
            typ, aid = r["movement_type"], r["aid"]
            if typ == "purchase_receipt":
                if r["batch_id"] in receipts or r["quantity_delta"] <= 0:
                    issues.append("入库流水重复或方向异常")
                receipts.add(r["batch_id"])
                add(r, "入库")
            elif typ == "sales_shipment":
                if aid in sold or r["quantity_delta"] >= 0 or r["batch_id"] not in receipts:
                    issues.append("出库顺序或数量缺少有效入库证据")
                sold[aid] = (r["id"], r["batch_id"])
                add(r, "再次销售" if back else "出库")
            elif typ == "sales_return":
                if r["quantity_delta"] <= 0 or any(item[0]==aid for item in back):
                    issues.append("实际回库流水重复或方向异常")
                back.add((aid, str(r["source_id"]), r["batch_id"]))
                if aid not in sold:
                    issues.append("回库缺少在先出库")
                add(r, "实际回库", True)
            else:
                issues.append("历史迁移或采购退货需核实设备归属")

        allocations = {a: b for a, b, codes in conn.execute("""SELECT a.id,a.batch_id,a.sn_list
            FROM shipment_allocations a JOIN batches b ON a.batch_id=b.id WHERE b.product_id=?""", (pid,))
                       if serial in normalize_sn_list(codes)}
        batches.update(allocations.values())
        if {a: v[1] for a, v in sold.items()} != allocations:
            issues.append("出库分配与库存流水不一致")
        expected, not_back = set(), set()
        for r in conn.execute("""SELECT t.id,t.return_date day,t.created_at stamp,a.batch_id,
            a.id aid,x.sn_list,x.restock_quantity,t.quote_id qid,c.name customer,
            a.quantity shipped_count,x.quantity returned_count,a.sn_list shipped_codes
            FROM sales_return_allocations x JOIN sales_returns t ON t.id=x.sales_return_id
            JOIN shipment_allocations a ON a.id=x.shipment_allocation_id JOIN batches b ON b.id=a.batch_id
            JOIN quotes q ON q.id=t.quote_id LEFT JOIN customers c ON c.id=q.customer_id
            WHERE b.product_id=? ORDER BY t.id""", (pid,)):
            codes = normalize_sn_list(r["sn_list"])
            if not codes and r["aid"] in allocations:
                original = normalize_sn_list(r["shipped_codes"])
                if (not r["restock_quantity"] and r["shipped_count"] == r["returned_count"]
                        and len(original) == len(set(original)) == r["shipped_count"]):
                    # Every device on this exact allocation was returned without stock.
                    codes = original
                else:
                    issues.append(f"退货 #{r['id']} 未记录具体 SN，无法确认单台去向")
            if serial not in codes:
                continue
            if len(codes) != r["returned_count"] or codes.count(serial)!=1:
                issues.append("退货分配数量与 SN 不符")
            if r["aid"] not in allocations:
                issues.append("退货无法对应原分配")
            if r["restock_quantity"]:
                expected.add((r["aid"], str(r["id"]), r["batch_id"]))
                if len(codes) != r["restock_quantity"]:
                    issues.append("退货回库数量与 SN 不符")
                add(r, "销售退货")
            else:
                not_back.add(r["aid"])
                add(r, "销售退货（不回库）", False)
        if back != expected:
            issues.append("退货分配与实际回库流水不一致")
        for bid, codes, deleted in conn.execute("SELECT id,sn_list,deleted_at FROM batches WHERE product_id=?", (pid,)):
            if serial in normalize_sn_list(codes):
                batches.add(bid)
                if deleted:
                    issues.append("批次已删除")
        if len(batches) != 1 or receipts != batches or not receipts or match.deleted:
            issues.append("入库来源缺失、已删除或批次归属不唯一")
        reviewed = list(conn.execute("""SELECT shipment_allocation_id,attribution_kind,releases_occupation
            FROM sn_attribution_reviews WHERE product_id=? AND sn=?""", (pid, serial)))
        released = {a for a, _, release in reviewed if release}
        if any(typ == "legacy_split" for _, typ, _ in reviewed):
            issues.append("同机型历史拆分，请核对原分配")
        restocked = {a for a, _, _ in expected}
        active = set(allocations) - restocked - released
        if len(active) > 1 or bool(active) != ((serial, pid) in shipped_sn_keys(conn)):
            issues.append("出库占用无法唯一核实")
        if not_back & active:
            status = "退货未回库"
        elif active:
            status = "再次销售" if len(allocations) > 1 else "已出库"
        else:
            status = "已回库" if restocked else "在库"
            for bid in batches:
                total, ambiguous = conn.execute("""SELECT sum(quantity_delta),sum(
                    CASE WHEN movement_type IN ('purchase_return','migration_adjustment')
                    OR (movement_type='sales_shipment' AND coalesce(sn_list,'')='') THEN 1 ELSE 0 END)
                    FROM inventory_movements WHERE batch_id=?""", (bid,)).fetchone()
                if not total or total < 0 or ambiguous or released - restocked:
                    issues.append("批次数量或去向不足以确认在库")
        events.sort(key=lambda e: (e["record_time"] or "", e["kind"].startswith("销售退货"),
                                   e["event_id"]))
        # Within the same second the inventory ID orders physical events. Insert
        # each return before its own restock rather than sorting by backdated days.
        for aid, rid, bid in expected & back:
            movement = conn.execute("""SELECT id FROM inventory_movements WHERE movement_type='sales_return'
                AND shipment_allocation_id=? AND source_id=? AND batch_id=?""", (aid, rid, bid)).fetchone()
            event = next(e for e in events if e["kind"] == "销售退货" and str(e["event_id"]) == rid and e["batch_id"] == bid)
            events.remove(event)
            events.insert(next(i for i,e in enumerate(events) if e["restock"] and e["event_id"] == movement[0]), event)
        return dict(sn=serial, product_id=pid, choices=choices, events=events,
                    status="未核实" if issues else status, evidence=list(dict.fromkeys(issues)),
                    reviews=reviewed)
