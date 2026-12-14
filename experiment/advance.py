"""Run unchanged against 3c32fd7, ab72056 and the candidate."""
from hypothesis import example, given, settings, seed, strategies as st
from src.models.finance_queries import list_counterparty_balances
from refund import sample


def run(number):
    @seed(number)
    @example(1, 1)
    @settings(max_examples=10, database=None, deadline=None)
    @given(st.integers(1, 50000), st.integers(1, 50000))
    def advance(price, extra):
        with sample() as t:
            t.sale(price, cost=1)
            t.pay.receive_customer_payment(t.customer, price+extra, t.day, account_id=t.cash)
            rows = list_counterparty_balances("customer", t.db)
            t.assertEqual(len(rows), 1, "settled sale with surplus must remain visible")
            t.assertEqual(rows[0]["balance_cents"], -extra)
            t.clean()
    advance()
