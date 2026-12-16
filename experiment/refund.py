"""D03/D04 oracle and per-operation snapshots. Loaded only by the isolated worker."""
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import re
from unittest.mock import patch

from hypothesis import given, settings, seed, strategies as st
from test_daily_payments import DailyPayments
from src.services.exceptions import DataConflictError, ValidationError


@contextmanager
def sample():
    t = DailyPayments()
    try:
        t.setUp()
        yield t
    finally:
        t.doCleanups()


def fixed():
    for price, count, qty in [(1,2,1), (3,3,1), (10001,3,2), (500000,2,1), (7,3,3)]:
        n, r = price*count, price*qty
        for a in sorted({0,1,n//2,n-r,min(n,n-r+1),n-1,n,3*n//5}):
            yield price, count, qty, a


@st.composite
def deals(draw):
    price = draw(st.integers(1, 500000))
    count = draw(st.integers(1, 12))
    qty = draw(st.integers(1, count))
    n, r = price*count, price*qty
    allocated = draw(st.one_of(st.integers(0,n), st.sampled_from([n-r, n-r+1, n, 0])))
    return price, count, qty, allocated


def now():
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


class Trace:
    """Map generated tokens bijectively within a scenario. Validate wall times before mapping."""
    def __init__(self, file, case):
        self.file, self.case = file, case
        self.ids, self.times = {}, {}
        self.start = now()

    def record(self, label, state, result=None):
        end = now()
        tables = {}
        for table, rows in state.items():
            for row in rows:
                if table == "audit_events" and row["action"] == "ship":
                    before = json.loads(row["before_json"])
                    ident = ("quotes", row["entity_id"], "created_at")
                    stamp, step = self.times[ident]
                    if (before["id"] != row["entity_id"]
                            or datetime.fromisoformat(before["created_at"]) != stamp):
                        raise AssertionError(("audit before-image mismatch", ident))
                    before["created_at"] = step
                    row["before_json"] = json.dumps(before, sort_keys=True)
                for key in ("created_at", "initialized_at"):
                    if row.get(key):
                        stamp = datetime.fromisoformat(row[key])
                        ident = table, row["id"], key
                        if ident in self.times:
                            original, step = self.times[ident]
                            if original != stamp:
                                raise AssertionError((ident, original, stamp))
                        else:
                            if not self.start <= stamp <= end:
                                raise AssertionError((ident, stamp, self.start, end))
                            self.times[ident] = (stamp, label)
                        row[key] = self.times[ident][1]
            raw = json.dumps(rows, ensure_ascii=False, sort_keys=True)
            raw = re.sub(r"(?<![a-f0-9])[a-f0-9]{32}(?![a-f0-9])",
                         lambda m: self.ids.setdefault(m[0], f"uuid-{len(self.ids)}"), raw)
            tables[table] = hashlib.sha256(raw.encode()).hexdigest()
        if len(tables) != 26:
            raise AssertionError(tables.keys())
        print(json.dumps([self.case, label, result, tables], sort_keys=True), file=self.file, flush=True)
        self.start = end


def check(file, deal, sale):
    price, count, qty, a = deal
    n, r = price*count, price*qty
    trace = Trace(file, [*deal, sale])
    with sample() as t:
        batch = t.batch(price, count)
        trace.record("receipt", t.state(), batch)
        kw = dict(quantity=qty, refund_account_id=t.cash)
        if sale:
            obj = t.orders.create_quote(batch_id=batch, customer_id=t.customer, quote_price_cents=price,
                                        quote_quantity=count, quote_date=t.start)
            trace.record("quote", t.state(), obj)
            t.stock.ship_quote(obj, shipped_date=t.day)
            trace.record("ship", t.state())
            if a:
                t.pay.receive_customer_payment(t.customer, a, t.day, account_id=t.cash)
            cap = max(a-(n-r), 0)
            kw["restock"] = True
            before = t.state()
            preview = t.returns.preview_sale_return(obj, **kw, cash_refund_cents=cap, restock_allocations=None)
            t.assertEqual(preview["refund_limit_cents"], cap, f"D03 {deal}")
            t.assertEqual(preview["released_balance_cents"], cap)
            t.assertEqual(preview["retained_balance_cents"], 0)
            t.assertEqual(t.state(), before)
            submit = t.returns.return_sale
        else:
            obj = batch
            if a:
                t.pay.record_supplier_payment(t.supplier, a, t.day, account_id=t.cash)
            cap = min(r, a)
            submit = t.returns.return_purchase
        trace.record("allocated", t.state(), cap)
        before = t.state()
        kw.update(return_date=t.day, reason="limit", operation_id="return-1")
        with t.assertRaises(ValidationError) as exc:
            submit(obj, **kw, cash_refund_cents=cap+1)
        t.assertEqual(before, t.state())
        trace.record("reject", t.state(), str(exc.exception))
        rid = submit(obj, **kw, cash_refund_cents=cap)
        done = t.state()
        t.assertEqual(done["batches"][0]["remaining"], qty if sale else count-qty)
        t.assertEqual(sum(x["amount_cents"] for x in done["payment_refund_allocations"]), cap)
        for row in done["payment_refund_allocations"]:
            t.assertEqual(row["payment_id"], done["payments"][0]["id"])
            t.assertEqual(row["sales_return_id" if sale else "purchase_return_id"], rid)
        trace.record("commit", t.state(), rid)
        if sale:
            t.assertEqual(submit(obj, **kw, cash_refund_cents=cap), rid)
        else:
            with t.assertRaises(DataConflictError):
                submit(obj, **kw, cash_refund_cents=cap)
        with t.assertRaises(DataConflictError):
            submit(obj, **dict(kw, reason="different"), cash_refund_cents=cap)
        t.assertEqual(done, t.state())
        t.clean()
        trace.record("retry", t.state())
        return cap


def partial(file, restock):
    trace = Trace(file, ["partial", restock])
    with sample() as t:
        first, second = t.batch(3), t.batch(7)
        quote = t.orders.create_quote(batch_id=first, customer_id=t.customer,
                                      quote_price_cents=10, quote_quantity=2, quote_date=t.day)
        t.stock.ship_quote(quote, shipped_date=t.day, allocations=[
            dict(batch_id=b, quantity=1) for b in (first, second)])
        t.pay.receive_customer_payment(t.customer, 16, t.day, account_id=t.cash)
        trace.record("split", t.state())
        for i, cap in enumerate((6, 10)):
            row = t.state()["shipment_allocations"][i]
            kw = dict(quantity=1, restock=restock, refund_account_id=t.cash,
                      restock_allocations=[dict(shipment_allocation_id=row["id"], quantity=1)])
            preview = t.returns.preview_sale_return(quote, **kw, cash_refund_cents=cap)
            t.assertEqual(preview["refund_limit_cents"], cap)
            kw.update(return_date=t.day, reason="partial", operation_id=f"split-{i}")
            before = t.state()
            with t.assertRaises(ValidationError):
                t.returns.return_sale(quote, **kw, cash_refund_cents=cap+1)
            t.assertEqual(before, t.state())
            t.returns.return_sale(quote, **kw, cash_refund_cents=cap)
            done = t.state()
            t.assertEqual(done["batches"][i]["remaining"], int(restock))
            t.assertEqual(done["sales_returns"][i]["cost_cents"], (3,7)[i])
            cogs = next(x["id"] for x in done["ledger_accounts"] if x["code"] == "COGS")
            reversed_cost = sum(x["credit_cents"] for x in done["ledger_lines"]
                                if x["entry_id"] == done["sales_returns"][i]["ledger_entry_id"]
                                and x["account_id"] == cogs)
            t.assertEqual(reversed_cost, (3,7)[i] if restock else 0)
            # Old preview cannot be reused with a second document for the returned allocation.
            with t.assertRaises(ValidationError):
                t.returns.return_sale(quote, **dict(kw, operation_id="stale"), cash_refund_cents=cap)
            t.assertEqual(done, t.state())
            t.clean()
            trace.record(f"partial-{i}", t.state())


def missing_source(file):
    trace = Trace(file, ["source"])
    with sample() as t:
        quote = t.sale(5, cost=2)
        t.pay.receive_customer_payment(t.customer, 5, t.day, account_id=t.cash)
        kw = dict(quantity=1, restock=True, refund_account_id=t.cash, cash_refund_cents=5)
        t.returns.preview_sale_return(quote, **kw, restock_allocations=None)
        before = t.state()
        with patch("src.services.return_service.list_customer_allocations_for_release", return_value=[]):
            with t.assertRaises(DataConflictError):
                t.returns.return_sale(quote, **kw, return_date=t.day, reason="source")
        t.assertEqual(before, t.state())
        t.clean()
        trace.record("missing-source", t.state())


def run(work, mutant, number):
    with (work/"trace.jsonl").open("w", encoding="utf8") as file:
        if mutant:
            # Only mutate the test worker's in-memory implementation.
            import inspect
            import textwrap
            from src.services.return_service import ReturnService
            fn = ReturnService._prepare_sale_return
            old = "revenue_cents - min(outstanding_before, revenue_cents)"
            source = textwrap.dedent(inspect.getsource(fn))
            if source.count(old) != 1:
                raise ValueError("Mutation site mismatch")
            code = source.replace(old, 'min(revenue_cents, quote["received_amount_cents"])')
            namespace = dict(fn.__globals__)
            exec("from __future__ import annotations\n"+code, namespace)
            with patch.object(ReturnService, fn.__name__, namespace[fn.__name__]):
                try:
                    check(file, (1,2,1,1), True)
                except AssertionError as error:
                    if "1 != 0 : D03" not in str(error):
                        raise
                    print("Detected wrong sales cap:", error)
                    return
            raise AssertionError("Mutant survived")
        for deal in fixed():
            for sale in (True, False):
                check(file, deal, sale)
        for restock in (False, True):
            partial(file, restock)
        missing_source(file)

        @seed(number)
        @settings(max_examples=20, deadline=None, database=None)
        @given(deals())
        def generated(deal):
            for sale in (True, False):
                check(file, deal, sale)
        generated()
