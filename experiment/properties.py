"""Generated operation sequences plus independent checks on primary evidence."""
from collections import Counter
from itertools import product
from unittest.mock import patch

from hypothesis import given, seed, settings, strategies as st
from src.services.exceptions import DataConflictError, InvalidTransitionError, ServiceError
from src.models.finance_queries import list_counterparty_balances
from src.services.party_service import SupplierService
from refund import sample, Trace


def evidence(t):
    state = t.state()
    net = Counter()
    for line in state["ledger_lines"]:
        debit, credit = line["debit_cents"], line["credit_cents"]
        t.assertTrue(type(debit) is type(credit) is int)
        t.assertTrue((debit > 0 and credit == 0) or (credit > 0 and debit == 0))
        net[line["entry_id"]] += debit-credit
    t.assertEqual(dict(net), {e["id"]: 0 for e in state["ledger_entries"]})
    stock = Counter()
    for m in state["inventory_movements"]:
        stock[m["batch_id"]] += m["quantity_delta"]
    for b in state["batches"]:
        t.assertEqual(b["remaining"], stock[b["id"]])
        t.assertGreaterEqual(b["remaining"], 0)
    for payment in state["payments"]:
        if payment["entry_kind"] != "payment":
            continue
        if any(x["reversal_of_id"] == payment["id"] for x in state["payments"]):
            continue
        def used(table):
            return sum(x["amount_cents"] for x in state[table] if x["payment_id"] == payment["id"])
        assigned = used("payment_allocations")+used("supplier_payment_allocations")
        t.assertGreaterEqual(assigned, 0)
        t.assertLessEqual(assigned+used("payment_refund_allocations"), payment["amount_cents"])
    t.clean()


def quote(t, batch, price):
    return t.orders.create_quote(batch_id=batch, customer_id=t.customer,
                                 quote_price_cents=price, quote_quantity=1, quote_date=t.day)


def transitions(t):
    valid = {"待确认":{"已报价","已取消"}, "已报价":{"已取消"}, "已取消":set()}
    batch = t.batch(1)
    for old, new in product(valid, [*valid, "已出库", "已收款", "已全退", "invalid"]):
        q = quote(t, batch, 1)
        if old != "待确认":
            t.orders.transition(q, old)
        before = t.state()
        if new in valid[old]:
            t.orders.transition(q, new)
            t.assertEqual(t.state()["quotes"][-1]["status"], new)
        else:
            with t.assertRaises(InvalidTransitionError):
                t.orders.transition(q, new)
            t.assertEqual(t.state(), before)
    t.assertEqual(t.state()["batches"][0]["remaining"], 1)
    evidence(t)


def rollback(t):
    batch = t.batch(5)
    q = quote(t, batch, 7)
    before = t.state()
    for point in ("LedgerPostingService.post", "insert_inventory_movement", "audit", "BusinessRequest.save"):
        with patch("src.services.inventory_service."+point, side_effect=RuntimeError(point)):
            with t.assertRaisesRegex(RuntimeError, point):
                t.stock.ship_quote(q, shipped_date=t.day, request_key="retry")
        t.assertEqual(t.state(), before)
    t.stock.ship_quote(q, shipped_date=t.day, request_key="retry")
    evidence(t)


def history(t, price, code):
    b = t.stock.receive_batch(product_id=t.product, supplier_name="新"+code, supplier_id=t.supplier,
                              quantity=1, purchase_price_cents=price, date=t.day, sn_list=code)
    state = t.state()
    new = state["batches"][0]["supplier_id"]
    t.assertNotEqual(new, t.supplier)
    t.assertEqual([(x["id"],x["balance_cents"]) for x in state["suppliers"]], [(t.supplier,0),(new,price)])
    SupplierService(t.db).create(name="新"+code)
    before = t.state()
    with t.assertRaises(ServiceError):
        t.stock.receive_batch(product_id=t.product, supplier_name="新"+code, quantity=1,
                              purchase_price_cents=price, date=t.day)
    t.assertEqual(before, t.state())
    q = quote(t, b, price)
    def ship(qid):
        return t.stock.ship_quote(qid, shipped_date=t.day, sn_list=code, request_key=f"ship-{qid}")
    result = ship(q)
    after = t.state()
    t.assertEqual(ship(q), result)
    t.assertEqual(t.state(), after)
    t.assertEqual(after["batches"][0]["sn_list"], code)
    receipt = t.pay.receive_customer_payment(t.customer, price, t.day, account_id=t.cash)
    t.pay.void_payment(receipt.payment_id, "reverse", reversal_date=t.day)
    t.assertEqual(t.state()["quotes"][0]["status"], "已出库")
    t.pay.receive_customer_payment(t.customer, price, t.day, account_id=t.cash)
    t.returns.return_sale(q, quantity=1, restock=True, reason="back", return_date=t.day,
                          cash_refund_cents=price, refund_account_id=t.cash)
    t.assertEqual(t.state()["quotes"][0]["status"], "已全退")
    q2 = quote(t, b, price)
    ship(q2)
    t.assertEqual(t.state()["quotes"][-1]["received_amount_cents"], 0)
    evidence(t)


def sequence(t, price, choices, trace):
    q = t.sale(price, cost=1)
    paid = 0
    returned = False
    for step, (op, value) in enumerate(choices):
        before = t.state()
        if op == "receive":
            amount = value+1
            def receive(cents):
                return t.pay.receive_customer_payment(t.customer, cents, t.day, account_id=t.cash,
                                                      request_key=f"cash-{step}")
            result = receive(amount)
            paid += amount
            done = t.state()
            t.assertEqual(receive(amount), result)
            with t.assertRaises(DataConflictError):
                receive(amount+1)
            t.assertEqual(t.state(), done)
        elif op == "return":
            cash = min(value, price, paid)
            def submit():
                t.returns.return_sale(q, quantity=1, restock=False, reason="return", return_date=t.day,
                                      cash_refund_cents=cash, refund_account_id=t.cash)
            if returned:
                with t.assertRaises(ServiceError):
                    submit()
                t.assertEqual(t.state(), before)
            else:
                submit()
                paid -= cash
                returned = True
        else:
            with t.assertRaises(InvalidTransitionError):
                t.orders.transition(q, "已出库")
            t.assertEqual(t.state(), before)
        state = t.state()
        row = state["quotes"][0]
        t.assertEqual(row["received_amount_cents"], 0 if returned else min(price,paid))
        t.assertEqual(row["status"], "已全退" if returned else ("已收款" if paid >= price else "已出库"))
        t.assertEqual(state["batches"][0]["remaining"], 0)
        balance = list_counterparty_balances("customer", t.db, include_settled=True)
        t.assertEqual(balance[0]["balance_cents"], (0 if returned else price)-paid)
        evidence(t)
        trace.record(str(step), state)


def run(work, number):
    with sample() as t:
        transitions(t)
    with sample() as t:
        rollback(t)
    with (work/"trace.jsonl").open("w", encoding="utf8") as file:
        @seed(number)
        @settings(database=None, deadline=None, max_examples=12)
        @given(st.integers(1,999), st.lists(st.tuples(st.sampled_from(["receive","return","invalid"]),
                                                     st.integers(0,1000)), min_size=3, max_size=7))
        def exercise(price, choices):
            trace = Trace(file, [price,choices])
            with sample() as t:
                sequence(t, price, choices, trace)
        exercise()

        @seed(number)
        @settings(database=None, deadline=None, max_examples=8)
        @given(st.integers(1,5000))
        def lifecycle(price):
            with sample() as t:
                history(t, price, f"SN{price:06d}")
        lifecycle()
