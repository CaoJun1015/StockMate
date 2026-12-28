"""Check original payments, even when party totals and order totals agree."""
from unittest.mock import patch

from test_reconciliation_gate import TradingDay
from src.services.database_service import inspect_database_startup, StartupMode
from src.services.exceptions import DataConflictError


class SourceChecks(TradingDay):
    def pay(self, amount, **kwargs):
        return self.payments.record_supplier_payment(1, amount, self.day, account_id=self.account, **kwargs)

    def buy(self):
        return self.stock.receive_batch(product_id=self.product, purchase_price_cents=50000,
                                        quantity=2, date=self.day, supplier_id=1)

    def test_overdrawn_receipt_hidden_by_other_advance(self):
        self.receive(500000)
        self.damage("UPDATE payment_allocations SET amount_cents=amount_cents+"
                    "CASE id WHEN 1 THEN 1000 ELSE -1000 END")
        self.unchanged(DataConflictError, lambda: self.receive(12345))
        self.unchanged(DataConflictError, lambda: self.refund(100000))
        self.assertEqual(self.receive(600000, request_key="first"), self.first)

    def test_offsetting_supplier_allocations_block_new_business_but_keep_replay(self):
        first = self.pay(100000, request_key="paid")
        self.pay(1600000)
        self.damage("UPDATE supplier_payment_allocations SET amount_cents=amount_cents+"
                    "CASE id WHEN 1 THEN 1000 ELSE -1000 END")
        for action in [
            lambda: self.payments.preview_supplier_payment(1, 500, self.day, account_id=self.account),
            lambda: self.pay(500), self.buy,
            lambda: self.stock.preview_receipt_funds(account_id=self.account, supplier_id=1,
                                                    purchase_price_cents=50000, quantity=2),
            lambda: self.payments.void_payment(first, "错录", reversal_date=self.day),
            lambda: self.payments.correct_payment(first, amount_cents=500, pay_date=self.day,
                                                  remark="", reason="错录"),
            lambda: self.returns.return_purchase(self.batch, quantity=1, return_date=self.day, reason="退货"),
        ]:
            self.unchanged(DataConflictError, action)
        self.assertEqual(self.pay(100000, request_key="paid"), first)

    def test_balance_changes_after_supplier_preview(self):
        plan = self.payments.preview_supplier_payment(1, 100, self.day, account_id=self.account)
        self.damage("UPDATE suppliers SET balance_cents=balance_cents+1000 WHERE id=1")
        self.unchanged(DataConflictError, lambda: self.pay(100, expected_preview=plan))

    def test_supplier_correction_refund_advance_and_reopen(self):
        first = self.pay(110000)
        self.payments.correct_payment(first, amount_cents=100000, pay_date=self.day, remark="", reason="核实")
        self.returns.return_purchase(self.batch, quantity=2, return_date=self.day, reason="退货",
                                     cash_refund_cents=60000, refund_account_id=self.account)
        self.buy()
        plan = self.payments.preview_supplier_payment(1, 100, self.day, account_id=self.account)
        self.assertEqual((plan.open_cents, plan.advance_cents), (1500000, 0))
        self.assertEqual(inspect_database_startup(self.db).mode, StartupMode.NORMAL)

    def test_post_write_failure_rolls_back(self):
        with patch("src.services.posting_guard.supplier_settlement_conflict", side_effect=[None, self.batch]):
            self.unchanged(DataConflictError, lambda: self.pay(1000, request_key="retry"))
        self.assertEqual(self.pay(1000, request_key="retry"), self.pay(1000, request_key="retry"))
