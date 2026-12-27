"""Independent document-to-journal checks for a read snapshot or a pending write."""
from collections import Counter, defaultdict
from datetime import date
from operator import itemgetter
import json

from src.models.amount_checks import evidence_json, unique_object
from src.models.party_history import unowned_sales
from src.models.finance_queries import counterparty_rows


def _index(rows, *keys):
    result = defaultdict(list)
    get = itemgetter(*keys)
    if len(keys) == 1:
        for row in rows:
            result[(get(row),)].append(row)
    else:
        for row in rows:
            result[get(row)].append(row)
    return result


def _day(value):
    try:
        return date.fromisoformat(value).isoformat()
    except (TypeError, ValueError):
        return None


def _line(account, signed, customer=None, supplier=None, quote=None, batch=None):
    return (account, max(signed, 0), max(-signed, 0), customer, supplier, quote, batch, None)


_actual = itemgetter("account_id", "debit_cents", "credit_cents", "customer_id",
                     "supplier_id", "quote_id", "batch_id", "category_id")


class PostingChecks:
    """Full runs load sets once. Transaction checks use indexed lookups by document."""
    def __init__(self, conn, *, full=False):
        self.conn = conn
        self.full = full
        self.issues = []
        self.notes = []
        self.used = set()
        self.checked_moves = set()
        self.accounts = {r["code"]: r["id"] for r in conn.execute(
            "SELECT code,id FROM ledger_accounts WHERE is_system=1")}
        self.funds = {r[0] for r in conn.execute(
            "SELECT id FROM ledger_accounts WHERE is_system=0 AND account_type='asset' AND code LIKE 'FUNDS:%'")}
        self.settings = conn.execute("SELECT * FROM finance_settings WHERE id=1").fetchone()
        self.cache = {}
        self.decoder = json.JSONDecoder(object_pairs_hook=unique_object)
        self.receipt_evidence = {}
        self.records = {}
        if full:
            records = self.records
            for table, keys in (
                ("payments", ("id",)), ("payments", ("reversal_of_id",)),
                ("ledger_entries", ("id",)), ("ledger_entries", ("source_type", "source_id")),
                ("ledger_lines", ("entry_id",)), ("shipment_allocations", ("shipment_snapshot_id",)),
                ("shipment_allocations", ("id",)), ("shipment_snapshots", ("quote_id",)),
                ("quotes", ("id",)), ("batches", ("id",)), ("sales_return_allocations", ("sales_return_id",)),
                ("audit_events", ("entity_type", "entity_id", "action")),
                ("business_requests", ("payment_id",)), ("supplier_payment_allocations", ("payment_id",)),
                ("payment_allocations", ("payment_id",)),
                ("payment_refund_allocations", ("payment_id",)),
                ("payment_refund_allocations", ("purchase_return_id",)),
                ("payment_refund_allocations", ("sales_return_id",)),
                ("inventory_movements", ("source_type", "source_id")),
            ):
                if table not in records:
                    if table == "audit_events":
                        records[table] = conn.execute("""
                            SELECT id,entity_type,entity_id,action,after_json FROM audit_events
                            WHERE entity_type IN ('payments','batches','ledger_entries')
                            ORDER BY id
                        """).fetchall()
                    elif table == "quotes":
                        records[table] = conn.execute(
                            "SELECT id,customer_id,quote_quantity,quote_price_cents FROM quotes"
                        ).fetchall()
                    elif table == "business_requests":
                        records[table] = conn.execute(
                            "SELECT payment_id,input_json FROM business_requests WHERE payment_id IS NOT NULL"
                        ).fetchall()
                    else:
                        records[table] = conn.execute(f"SELECT * FROM {table}").fetchall()
                self.cache[table, keys] = _index(records[table], *keys)

    def rows(self, table, **where):
        index = self.cache.get((table, tuple(where)))
        if index is not None:
            return index.get(tuple(where.values()), ())
        condition = " AND ".join(f"{key}=?" for key in where)
        return self.conn.execute(f"SELECT * FROM {table} WHERE {condition}", tuple(where.values())).fetchall()

    def one(self, table, **where):
        rows = self.rows(table, **where)
        return rows[0] if len(rows) == 1 else None

    def fail(self, table, number, message):
        self.issues.append(("POSTING_LINK", table, number, f"{table}#{number} {message}"))

    def audit(self, table, number, action):
        # Only the full immutable snapshot may reuse a purchase receipt. A
        # pending transaction must always observe any intervening writes.
        receipt = self.full and table == "batches" and action == "receive"
        if receipt and number in self.receipt_evidence:
            return self.receipt_evidence[number]
        rows = self.rows("audit_events", entity_type=table, entity_id=number, action=action)
        if not rows:
            return {}
        try:
            result = evidence_json(rows[-1]["after_json"], self.decoder)
            if isinstance(result, dict):
                if receipt:
                    self.receipt_evidence[number] = result
                return result
        except (TypeError, ValueError):
            pass
        self.fail(table, number, f"审计 #{rows[-1]['id']} 无法读取")
        return {}

    def verify(self, table, number, entry, source, sid, event, day, expected, *,
               status="normal", reversal=None, replaces=None, key=None):
        if not entry:
            self.fail(table, number, f"应唯一对应 {source}/{sid} 的 {event} 凭证")
            return
        eid = entry["id"]
        self.used.add(eid)
        header = dict(source_type=source, source_id=str(sid), event_type=event, entry_date=_day(day),
                      status=status, reversal_of_id=reversal, supersedes_id=replaces)
        if key is not None:
            header["idempotency_key"] = key
        for field, value in header.items():
            if entry[field] != value:
                self.fail(table, number, f"凭证 #{eid} {field} 应为 {value}，实际 {entry[field]}")
        actual = list(map(_actual, self.rows("ledger_lines", entry_id=eid)))
        if actual == expected:
            return
        lines = Counter(actual)
        wanted = Counter(expected)
        if lines != wanted:
            self.fail(table, number, f"凭证 #{eid} 分录不符（账户、借分、贷分、客户、供应商、报价、批次、类别）"
                      f"应有 {list((wanted-lines).elements())[:5]}，实际多出 {list((lines-wanted).elements())[:5]}")

    def adjustment(self, number, token, day, impact, audit):
        account = impact.account_id
        delta = impact.after_cents - impact.before_cents
        entry = self.one("ledger_entries", id=number)
        self.verify("ledger_entries", number, entry, "account_reconciliation", token,
                    "funds_adjustment", day,
                    [_line(account, delta), _line(self.accounts["OWNER_EQUITY"], -delta)],
                    key=f"account-reconciliation:{token}")
        recorded = self.audit("ledger_entries", number, "funds_preview")
        if json.dumps(recorded, sort_keys=True) != json.dumps(audit, sort_keys=True):
            self.fail("ledger_entries", number, "实盘核对审计与确认金额或账户不一致")

    def payment(self, p):
        number = p["id"]
        customer, supplier = p["customer_id"], p["supplier_id"]
        receipt = p["type"] == "receivable"
        reverse = p["entry_kind"] == "reversal"
        source = "payment_reversal" if reverse else "payment"
        entry = self.one("ledger_entries", source_type=source, source_id=str(number))
        account, amount = p["account_id"], p["amount_cents"]
        request = self.one("business_requests", payment_id=number)
        kind = "receive" if receipt else "pay"
        event = "customer_receipt" if receipt else "supplier_payment"
        audit = self.audit("payments", number, "correct" if p["supersedes_id"] else kind)
        if (account is None and not entry and not request and "account_id" not in audit
                and (not self.settings["enabled_at"] or
                     (p["created_at"] and self.settings["initialized_at"]
                      and p["created_at"] <= self.settings["initialized_at"]
                      and _day(p["pay_date"]) and _day(p["pay_date"]) < self.settings["enabled_at"]))):
            self.notes.append(f"历史收付 #{number} 未含资金账户，未逐笔核实期初前资金")
            return
        if (account not in self.funds or type(amount) is not int or amount <= 0
                or (customer is not None) != receipt or (supplier is not None) == receipt
                or p["entry_kind"] not in ("payment", "reversal") or p["type"] not in ("receivable", "payable")):
            self.fail("payments", number, f"收付主体、金额或资金账户 #{account} 无效")
            return
        evidence = [audit]
        if request:
            try:
                data = evidence_json(request["input_json"], self.decoder)
                if not isinstance(data, dict):
                    raise ValueError
                evidence.append(data)
            except (TypeError, ValueError):
                self.fail("payments", number, "原始请求无法读取")
        for record in evidence:
            for key in ("amount_cents", "account_id", "customer_id", "supplier_id", "supersedes_id", "pay_date"):
                if key in record and (type(record[key]) is not type(p[key]) or record[key] != p[key]):
                    self.fail("payments", number, f"{key} 与收付审计或请求不符，原值 {record[key]}，现值 {p[key]}")
            funds = record.get("funds")
            if funds and (not isinstance(funds, dict) or type(funds.get("account_id")) is not int
                          or type(funds.get("amount_cents")) is not int or funds.get("account_id") != account
                          or funds.get("amount_cents") != amount):
                self.fail("payments", number, "资金预览与原账户或金额不符")
        original = p["reversal_of_id"] if reverse else p["supersedes_id"]
        linked = None
        if reverse != bool(p["reversal_of_id"]) or (reverse and p["supersedes_id"] is not None):
            self.fail("payments", number, "冲销或更正来源无效")
        if original is not None:
            prior = self.one("payments", id=original)
            linked = self.one("ledger_entries", source_type="payment", source_id=str(original))
            keys = ("customer_id", "supplier_id", "type") + (("account_id", "amount_cents") if reverse else ())
            if (not prior or original >= number or prior["entry_kind"] != "payment" or not linked
                    or not self.rows("payments", reversal_of_id=original)
                    or any(prior[k] != p[k] for k in keys)):
                self.fail("payments", number, f"与原收付 #{original} 的冲销或更正链不符")
        batch = None
        alloc_table = "payment_allocations" if receipt else "supplier_payment_allocations"
        target = "quote_id" if receipt else "batch_id"
        allocations = Counter()
        for row in self.rows(alloc_table, payment_id=number):
            allocations[row[target]] += row["amount_cents"]
            obj = self.one("quotes" if receipt else "batches", id=row[target])
            owner = "customer_id" if receipt else "supplier_id"
            if not obj or obj[owner] != p[owner]:
                self.fail("payments", number, f"分配 #{row['id']} 跨主体")
        refunds = sum(r["amount_cents"] for r in self.rows("payment_refund_allocations", payment_id=number))
        if not reverse and (any(value < 0 for value in allocations.values())
                            or sum(allocations.values()) + refunds > amount):
            self.fail("payments", number, f"原款 {amount} 分，净分配 {sum(allocations.values())} 分，退款 {refunds} 分")
        if reverse and original:
            for row in self.rows(alloc_table, payment_id=original):
                allocations[row[target]] += row["amount_cents"]
            if any(allocations.values()):
                self.fail("payments", number, "反冲分配未逐单抵消")
        if not receipt:
            pid = original if reverse else number
            for row in self.rows(alloc_table, payment_id=pid):
                bid = row["batch_id"]
                purchase = self.audit("batches", bid, "receive")
                if purchase.get("payment_id") == pid:
                    batch = bid
                    total = purchase.get("total_cents", amount)
                    advance = purchase.get("advance_applied_cents", 0)
                    if (purchase.get("account_id") != account or purchase.get("supplier_id") != supplier
                            or type(total) is not int or type(advance) is not int
                            or advance < 0 or total - advance != amount):
                        self.fail("payments", number, f"与入库现付批次 #{bid} 不符")
        value = amount if receipt != reverse else -amount
        expected = [_line(account, value, customer, supplier, batch=batch),
                    _line(self.accounts["AR" if receipt else "AP"], -value, customer, supplier, batch=batch)]
        status = ("reversal" if reverse else "reversed" if self.rows("payments", reversal_of_id=number)
                  else "corrected" if original else "normal")
        self.verify("payments", number, entry, source, number, event + ("_reversal" if reverse else ""),
                    p["pay_date"], expected, status=status,
                    reversal=linked["id"] if linked and reverse else None,
                    replaces=linked["id"] if linked and not reverse else None,
                    key=f"payment:{number}:{'reversal' if reverse else kind}")

    def movements(self, source, number, kind, day, entry, expected):
        actual = []
        for m in self.rows("inventory_movements", source_type=source, source_id=str(number)):
            self.checked_moves.add(m["id"])
            self.check_cost(m)
            if m["movement_type"] != kind or m["ledger_entry_id"] != entry or m["movement_date"] != day:
                self.fail("inventory_movements", m["id"], f"流水类型、凭证或日期与 {source} #{number} 不符")
            actual.append((m["shipment_allocation_id"], m["batch_id"], m["quantity_delta"],
                           m["unit_cost_cents"], m["sn_list"] or ""))
        if Counter(expected) != Counter(actual):
            self.fail("inventory_movements", number, f"{source} #{number} 与原分配、批次、数量、成本或 SN 不符")

    def check_cost(self, m):
        qty, unit, total = m["quantity_delta"], m["unit_cost_cents"], m["total_cost_cents"]
        batch = self.one("batches", id=m["batch_id"])
        if not batch or batch["product_id"] != m["product_id"]:
            self.fail("inventory_movements", m["id"], "批次或机型不符")
        if (type(qty) is not int or type(unit) is not int or type(total) is not int
                or not qty or unit < 0 or abs(qty)*unit != total):
            self.issues.append(("MOVEMENT_COST", "inventory_movements", m["id"],
                f"库存流水 #{m['id']} 批次 #{m['batch_id']} 数量 {qty}，单位成本 {unit} 分与总成本 {total} 分不符"))

    def purchase(self, batch):
        number = batch["id"]
        entry = self.one("ledger_entries", source_type="batch", source_id=str(number))
        evidence = self.audit("batches", number, "receive")
        moves = self.rows("inventory_movements", source_type="batch", source_id=str(number))
        if entry or moves:
            self.movements("batch", number, "purchase_receipt", batch["date"], entry["id"] if entry else None,
                           [(None, number, batch["quantity"], batch["purchase_price_cents"], batch["sn_list"] or "")])
        if not entry and not evidence and not any(m["ledger_entry_id"] is not None for m in moves):
            return  # Pre-finance stock has no receipt journal.
        supplier = batch["supplier_id"]
        if type(batch["quantity"]) is not int or type(batch["purchase_price_cents"]) is not int:
            self.fail("batches", number, "原批次数量或单价无效")
            return
        amount = batch["quantity"] * batch["purchase_price_cents"]
        account = self.accounts["AP"] if supplier else evidence.get("account_id")
        if not supplier and (type(account) is not int or account not in self.funds):
            self.fail("batches", number, "缺少入库现付资金账户依据")
        owner = dict(supplier=supplier, batch=number)
        self.verify("batches", number, entry, "batch", number, "inventory_receipt", batch["date"],
                    [_line(self.accounts["INVENTORY"], amount, **owner), _line(account, -amount, **owner)],
                    key=f"batch:{number}:receive")
        if evidence.get("payment_id") is not None:
            if type(evidence["payment_id"]) is not int:
                self.fail("batches", number, "入库付款审计 ID 无效")
                return
            payment = self.one("payments", id=evidence["payment_id"])
            if (not payment or payment["supplier_id"] != supplier
                    or payment["account_id"] != evidence.get("account_id")
                    or not any(a["batch_id"] == number and a["amount_cents"] == payment["amount_cents"]
                               for a in self.rows("supplier_payment_allocations", payment_id=payment["id"]))):
                self.fail("batches", number, "入库现付与原付款或分配不符")

    def shipment(self, snapshot):
        number, qid = snapshot["id"], snapshot["quote_id"]
        quote = self.one("quotes", id=qid)
        if not quote:
            self.fail("shipment_snapshots", number, "找不到原报价")
            return
        customer = quote["customer_id"]
        revenue = snapshot["revenue_cents"]
        if (snapshot["quantity"] != quote["quote_quantity"] or snapshot["unit_sale_cents"] != quote["quote_price_cents"]
                or revenue != snapshot["quantity"] * snapshot["unit_sale_cents"]):
            self.fail("quotes", qid, "快照与原报价数量或收入不符")
        expected = [_line(self.accounts["AR"], revenue, customer, quote=qid),
                    _line(self.accounts["SALES"], -revenue, customer, quote=qid)]
        total = count = 0
        expected_moves = []
        for a in self.rows("shipment_allocations", shipment_snapshot_id=number):
            batch = a["batch_id"]
            cost = a["unit_cost_cents"] * a["quantity"]
            total += cost
            count += a["quantity"]
            expected_moves.append((a["id"], batch, -a["quantity"], a["unit_cost_cents"],
                                   a["sn_list"] or ""))
            if cost != a["cost_cents"]:
                self.fail("shipment_allocations", a["id"], f"分配成本应为 {cost} 分")
            expected.extend((_line(self.accounts["COGS"], cost, customer, quote=qid, batch=batch),
                             _line(self.accounts["INVENTORY"], -cost, customer, quote=qid, batch=batch)))
        if total != snapshot["cost_cents"] or count != snapshot["quantity"]:
            self.fail("shipment_snapshots", number, f"分配合计 {count} 台，成本 {total} 分，与快照不符")
        self.movements("quote", qid, "sales_shipment", snapshot["shipped_date"],
                       snapshot["ledger_entry_id"], expected_moves)
        entry = self.one("ledger_entries", id=snapshot["ledger_entry_id"])
        self.verify("quotes", qid, entry, "quote", qid, "sales_shipment", snapshot["shipped_date"],
                    expected, key=f"quote:{qid}:ship")

    def returned(self, row, sale):
        table = "sales_returns" if sale else "purchase_returns"
        number, cash, account = row["id"], row["cash_refund_cents"], row["account_id"]
        entry = self.one("ledger_entries", id=row["ledger_entry_id"])
        if cash and account not in self.funds:
            self.fail(table, number, "退款资金账户无效")
        if sale:
            anchor = row["quote_id"]
            snapshot = self.one("shipment_snapshots", quote_id=anchor)
            if not snapshot:
                self.fail(table, number, "缺少原出库快照")
                return
            quote = self.one("quotes", id=anchor)
            if not quote:
                self.fail(table, number, "找不到原报价")
                return
            customer = quote["customer_id"]
            owner = dict(customer=customer, quote=anchor)
            value = snapshot["unit_sale_cents"] * row["quantity"]
            expected = [_line(self.accounts["SALES"], value, **owner), _line(self.accounts["AR"], -value, **owner)]
            count = cost = stock = 0
            moves = []
            for part in self.rows("sales_return_allocations", sales_return_id=number):
                a = self.one("shipment_allocations", id=part["shipment_allocation_id"])
                if not a or a["shipment_snapshot_id"] != snapshot["id"]:
                    self.fail(table, number, f"退货分配 #{part['id']} 串单")
                    continue
                count += part["quantity"]
                cost += a["unit_cost_cents"] * part["quantity"]
                if part["restock_quantity"]:
                    stock += part["restock_quantity"]
                    moves.append((a["id"], a["batch_id"], part["restock_quantity"],
                                  a["unit_cost_cents"], part["sn_list"] or ""))
                    amount = a["unit_cost_cents"] * part["restock_quantity"]
                    expected.extend((_line(self.accounts["INVENTORY"], amount, batch=a["batch_id"], **owner),
                                     _line(self.accounts["COGS"], -amount, batch=a["batch_id"], **owner)))
            if (count, stock, cost, value) != (row["quantity"], row["restock_quantity"], row["cost_cents"], row["revenue_cents"]):
                self.fail(table, number, "退货分配、数量、原成本或收入不符")
            if cash:
                expected.extend((_line(self.accounts["AR"], cash, **owner), _line(account, -cash, **owner)))
        else:
            anchor = row["batch_id"]
            batch = self.one("batches", id=anchor)
            value = row["amount_cents"]
            if (not batch or type(batch["purchase_price_cents"]) is not int
                    or batch["supplier_id"] != row["supplier_id"]
                    or batch["purchase_price_cents"] * row["quantity"] != value):
                self.fail(table, number, "退货与采购批次不符")
            moves = [(None, anchor, -row["quantity"], batch["purchase_price_cents"], "")]
            owner = dict(supplier=row["supplier_id"], batch=anchor)
            expected = [_line(self.accounts["AP"], value, **owner),
                        _line(self.accounts["INVENTORY"], -value, **owner)]
            if cash:
                expected.extend((_line(account, cash, **owner), _line(self.accounts["AP"], -cash, **owner)))
        source = "sales_return" if sale else "purchase_return"
        self.movements(source, number, source, row["return_date"], row["ledger_entry_id"], moves)
        sources = self.rows("payment_refund_allocations", **{source + "_id": number})
        if sum(f["amount_cents"] for f in sources) != cash:
            self.fail(table, number, f"退款 {cash} 分与来源分配不一致")
        # The full finance snapshot already reports the exact REFUND_SOURCE_*
        # code, source and amount. Run the local equivalent for pending writes.
        for refund in (() if self.full and self.settings["enabled_at"] else sources):
            p = self.one("payments", id=refund["payment_id"])
            field = "customer_id" if sale else "supplier_id"
            subject = customer if sale else row["supplier_id"]
            if (not p or p[field] != subject or p["entry_kind"] != "payment"
                    or self.rows("payments", reversal_of_id=p["id"])):
                self.fail(table, number, f"退款来源 #{refund['payment_id']} 已失效或主体不符")
            else:
                self.payment(p)
        request = self.one("business_requests", **{source + "_id": number})
        token = request["request_key"] if request else entry["source_id"] if entry else None
        if not token:
            self.fail(table, number, "缺少退货凭证来源标识")
        self.verify(table, number, entry, source, token, source, row["return_date"], expected,
                    key=f"{source.replace('_','-')}:{anchor}:{token}")

    def history(self):
        for qid, day, amount, allocated, returned, cash, payments in unowned_sales(self.conn):
            self.issues.append(("SALE_OWNER", "quotes", qid,
                f"无主销售 #{qid}，日期 {day}，原额 {amount} 分，分配 {allocated} 分，退货 {returned} 分，"
                f"退款 {cash} 分，剩余 {amount-returned-allocated} 分，关联收款 {payments or '无'}"))
        for kind, table, label in (("customer","customers","客户"), ("supplier","suppliers","供应商")):
            if not self.conn.execute(f"SELECT 1 FROM {table} WHERE deleted_at IS NOT NULL LIMIT 1").fetchone():
                continue
            for row in counterparty_rows(self.conn, kind, include_settled=True):
                if row["deleted_at"] is None:
                    continue
                number = row["id"]
                description = (f"归档{label} #{number} 未结 {row['open_cents']} 分，可用 {row['advance_cents']} 分，"
                               f"纳入净往来 {row['balance_cents']} 分。后续交易请先恢复原 ID")
                if row["status"] == "待核对":
                    self.fail(table, number, description)
                elif row["open_cents"] or row["advance_cents"] or not row["enabled"]:
                    self.notes.append(description)
        # Running cash balance follows posting order, including backdated entries.
        balances = Counter()
        for row in self.conn.execute("""
            SELECT e.id,e.entry_date,e.source_type,e.event_type,l.account_id,l.debit_cents-l.credit_cents
            FROM ledger_lines l JOIN ledger_entries e ON l.entry_id=e.id
            JOIN ledger_accounts a ON a.id=l.account_id WHERE a.code LIKE 'FUNDS:%'
            ORDER BY e.id,l.id"""):
            eid, day, source, event, account, delta = row
            balances[account] += delta
            if source == "account_reconciliation" and event == "funds_adjustment" and balances[account] in (0, 1):
                self.notes.append(f"实盘凭证 #{eid} {day} 账户 #{account} 从 {balances[account]-delta} 分"
                                  f"调至 {balances[account]} 分。请核实银行凭据，不能由结果推断原输入类型")

    def _scan_rows(self, table):
        if table in self.records:
            return self.records[table]
        return self.conn.execute(f"SELECT * FROM {table}")

    def scan(self):
        self.history()
        for p in self._scan_rows("payments"):
            self.payment(p)
        for number, in self.conn.execute("SELECT supersedes_id FROM payments WHERE supersedes_id IS NOT NULL "
                                         "GROUP BY supersedes_id HAVING COUNT(*)>1"):
            self.fail("payments", number, "同一原单存在多个更正")
        for batch in self._scan_rows("batches"):
            self.purchase(batch)
        for snapshot in self._scan_rows("shipment_snapshots"):
            self.shipment(snapshot)
        for table in ("sales_returns", "purchase_returns"):
            for row in self.conn.execute(f"SELECT * FROM {table}"):
                self.returned(row, table == "sales_returns")
        for m in self._scan_rows("inventory_movements"):
            if m["id"] not in self.checked_moves:
                self.check_cost(m)
                if m["movement_type"] != "migration_adjustment" or m["ledger_entry_id"] is not None:
                    self.fail("inventory_movements", m["id"], "没有对应原单的库存流水")
        for entry in self._scan_rows("ledger_entries"):
            if entry["id"] in self.used:
                continue
            if (entry["source_type"] in ("payment", "payment_reversal", "batch", "quote", "sales_return", "purchase_return")
                    or entry["event_type"] in ("customer_receipt", "supplier_payment", "inventory_receipt", "customer_receipt_reversal",
                                               "supplier_payment_reversal", "sales_shipment", "sales_return", "purchase_return")):
                self.fail("ledger_entries", entry["id"], "孤立或重复的业务凭证")
        return self.issues, self.notes
