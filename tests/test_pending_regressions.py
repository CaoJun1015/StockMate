"""回归测试：补测多批次出库、出库 SN/分配校验、退货退款上限、账本幂等、
迁移/对账/恢复闭环（仅只读验证，不动 live 库）。

所有用例在临时目录建独立数据库副本，通过显式 db_path 传入服务，
不依赖 DIAOHUO_DATA_DIR，绝不触碰 live diaohuo.db。

请求级幂等和凭证内容校验通过独立事务重放验证。
"""
import os
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import sqlite3
import json
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.models.connection import (
    connect, copy_database, transaction, create_backup, file_sha256, DatabaseRestoreError,
    DatabaseWriteBlocked, restrict_database_writes,
)
from src.models.migrations import migrate_database, DatabaseMigrationError
from src.models.queries import export_backup_data, list_shipment_allocations
from src.models.schema import SCHEMA_VERSION
from src.services.database_service import (
    initialize_database, prepare_database_restore, apply_database_restore, restore_database,
    inspect_database_startup, StartupMode,
)
from src.services.exceptions import (
    DataConflictError, InsufficientStockError, NotFoundError, ServiceError, ValidationError,
)
from src.services.finance_service import FinanceService
from src.services.historical_repair_service import HistoricalRepairService
from src.services.inventory_service import InventoryService
from src.services.ledger_posting_service import LedgerPostingService
from src.services.order_service import OrderService
from src.services.party_service import CustomerService, SupplierService
from src.services.payment_service import PaymentService
from src.services.product_service import ProductService
from src.services.reconciliation_service import ReconciliationService
from src.services.return_service import ReturnService
from src.utils.json_export import export_all_to_json


class _Base(unittest.TestCase):
    day = '2026-12-06'

    def setUp(self):
        folder = tempfile.TemporaryDirectory(dir='.')
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.db = self.root / 'test.db'
        migrate_database(self.db)
        self.account, = FinanceService(self.db).initialize_finance(
            self.day, [dict(name='现金', opening_balance_cents=10000000)]
        )
        self.product = ProductService(self.db).create(series='测试机型')
        self.customer = CustomerService(self.db).create(name='客户')
        self.stock = InventoryService(self.db)
        self.order = OrderService(self.db)
        self.payments = PaymentService(self.db)
        self.returns = ReturnService(self.db)
        self.parties = SupplierService(self.db)

    def _count(self, table):
        conn = connect(self.db, read_only=True)
        try:
            return conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
        finally:
            conn.close()

    def _batch_remaining(self, batch_id):
        conn = connect(self.db, read_only=True)
        try:
            return conn.execute(
                'SELECT remaining FROM batches WHERE id=?', (batch_id,)
            ).fetchone()[0]
        finally:
            conn.close()

    def _quote_status(self, quote_id):
        conn = connect(self.db, read_only=True)
        try:
            return conn.execute(
                'SELECT status FROM quotes WHERE id=?', (quote_id,)
            ).fetchone()[0]
        finally:
            conn.close()

    def _supplier_balance(self, supplier_id):
        conn = connect(self.db, read_only=True)
        try:
            return conn.execute(
                'SELECT balance_cents FROM suppliers WHERE id=?', (supplier_id,)
            ).fetchone()[0]
        finally:
            conn.close()

    def _has_product(self, db, series):
        conn = connect(db, read_only=True)
        try:
            return conn.execute(
                'SELECT 1 FROM products WHERE series=? AND deleted_at IS NULL', (series,)
            ).fetchone() is not None
        finally:
            conn.close()


class ShipmentRegressionTests(_Base):
    def test_multi_batch_shipment_insufficient_rolls_back_then_succeeds(self):
        """前置：两批次 100×10 与 120×10；报价数量 12。
        操作：先给批次1 分配 12（超其 10）→ 库存不足回滚；
        断言：抛 InsufficientStockError 且库存/快照/分配/账本/状态全不变；
        再补足 10+2 成功，断言成本 10×100+2×120、快照 unit_cost_cents 为 None。
        回滚点：每次 ship_quote 都在 transaction 内，失败即回滚。"""
        b1 = self.stock.receive_batch(
            product_id=self.product, purchase_price_cents=100, quantity=10,
            date=self.day, settlement_mode='paid', account_id=self.account)
        b2 = self.stock.receive_batch(
            product_id=self.product, purchase_price_cents=120, quantity=10,
            date=self.day, settlement_mode='paid', account_id=self.account)
        quote = self.order.create_quote(
            batch_id=b1, customer_id=self.customer, quote_price_cents=500,
            quote_quantity=12, quote_date=self.day)

        before = dict(
            b1=self._batch_remaining(b1), b2=self._batch_remaining(b2),
            snapshots=self._count('shipment_snapshots'),
            allocations=self._count('shipment_allocations'),
            entries=self._count('ledger_entries'),
            movements=self._count('inventory_movements'),
            status=self._quote_status(quote),
        )

        with self.assertRaises(InsufficientStockError):
            self.stock.ship_quote(quote, shipped_date=self.day, allocations=[
                dict(batch_id=b1, quantity=12)])

        self.assertEqual(self._batch_remaining(b1), before['b1'])
        self.assertEqual(self._batch_remaining(b2), before['b2'])
        self.assertEqual(self._count('shipment_snapshots'), before['snapshots'])
        self.assertEqual(self._count('shipment_allocations'), before['allocations'])
        self.assertEqual(self._count('ledger_entries'), before['entries'])
        self.assertEqual(self._count('inventory_movements'), before['movements'])
        self.assertEqual(self._quote_status(quote), before['status'])

        self.stock.ship_quote(quote, shipped_date=self.day, allocations=[
            dict(batch_id=b1, quantity=10), dict(batch_id=b2, quantity=2)])

        conn = connect(self.db, read_only=True)
        try:
            snap = conn.execute(
                'SELECT cost_cents, unit_cost_cents FROM shipment_snapshots WHERE quote_id=?',
                (quote,),
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(snap['cost_cents'], 10 * 100 + 2 * 120)
        self.assertIsNone(snap['unit_cost_cents'])


class ShipmentSnValidationTests(_Base):
    def _receive(self, *, quantity, sn_list='', product_id=None):
        return self.stock.receive_batch(
            product_id=product_id or self.product, purchase_price_cents=100,
            quantity=quantity, date=self.day, settlement_mode='paid',
            account_id=self.account, sn_list=sn_list)

    def test_duplicate_sn_rejected(self):
        batch = self._receive(quantity=2, sn_list='')
        quote = self.order.create_quote(
            batch_id=batch, customer_id=self.customer, quote_price_cents=500,
            quote_quantity=2, quote_date=self.day)
        with self.assertRaises(ValidationError) as cm:
            self.stock.ship_quote(quote, shipped_date=self.day, allocations=[
                dict(batch_id=batch, quantity=2, sn_list='A,A')])
        self.assertEqual(cm.exception.diagnostic_code, 'SN_INVALID')
        self.assertEqual(self._count('shipment_snapshots'), 0)

    def test_already_shipped_sn_rejected(self):
        b1 = self._receive(quantity=1, sn_list='SERIAL1')
        b2 = self._receive(quantity=1, sn_list='SERIAL2')
        q1 = self.order.create_quote(
            batch_id=b1, customer_id=self.customer, quote_price_cents=500,
            quote_quantity=1, quote_date=self.day)
        self.stock.ship_quote(q1, shipped_date=self.day, allocations=[
            dict(batch_id=b1, quantity=1, sn_list='SERIAL1')])
        q2 = self.order.create_quote(
            batch_id=b2, customer_id=self.customer, quote_price_cents=500,
            quote_quantity=1, quote_date=self.day)
        with self.assertRaises(ValidationError) as cm:
            self.stock.ship_quote(q2, shipped_date=self.day, allocations=[
                dict(batch_id=b2, quantity=1, sn_list='SERIAL1')])
        self.assertEqual(cm.exception.diagnostic_code, 'SN_INVALID')
        self.assertEqual(self._count('shipment_snapshots'), 1)

    def test_cross_product_rejected(self):
        p2 = ProductService(self.db).create(series='另一机型')
        b1 = self._receive(quantity=1)
        b2 = self._receive(quantity=1, product_id=p2)
        quote = self.order.create_quote(
            batch_id=b1, customer_id=self.customer, quote_price_cents=500,
            quote_quantity=1, quote_date=self.day)
        with self.assertRaises(ValidationError):
            self.stock.ship_quote(quote, shipped_date=self.day, allocations=[
                dict(batch_id=b2, quantity=1)])

    def test_allocation_sum_mismatch_rejected(self):
        batch = self._receive(quantity=5)
        quote = self.order.create_quote(
            batch_id=batch, customer_id=self.customer, quote_price_cents=500,
            quote_quantity=2, quote_date=self.day)
        with self.assertRaises(ValidationError):
            self.stock.ship_quote(quote, shipped_date=self.day, allocations=[
                dict(batch_id=batch, quantity=1)])

    def test_unknown_sn_incomplete_warns_complete_rejects(self):
        inc = self._receive(quantity=2, sn_list='')
        q1 = self.order.create_quote(
            batch_id=inc, customer_id=self.customer, quote_price_cents=500,
            quote_quantity=1, quote_date=self.day)
        result = self.stock.ship_quote(q1, shipped_date=self.day, allocations=[
            dict(batch_id=inc, quantity=1, sn_list='UNKNOWN1')])
        self.assertIn('UNKNOWN1', result['sn_compatibility_warnings'])
        comp = self._receive(quantity=2, sn_list='A,B')
        q2 = self.order.create_quote(
            batch_id=comp, customer_id=self.customer, quote_price_cents=500,
            quote_quantity=1, quote_date=self.day)
        with self.assertRaises(ValidationError):
            self.stock.ship_quote(q2, shipped_date=self.day, allocations=[
                dict(batch_id=comp, quantity=1, sn_list='UNKNOWN2')])


class SaleReturnRegressionTests(_Base):
    def test_resold_sn_stays_returnable_only_on_later_shipment(self):
        first_batch = self.stock.receive_batch(
            product_id=self.product, purchase_price_cents=100, quantity=2,
            date=self.day, settlement_mode='paid', account_id=self.account,
            sn_list='RESOLD,OTHER')
        first_sale = self.order.create_quote(
            batch_id=first_batch, customer_id=self.customer, quote_price_cents=500,
            quote_quantity=2, quote_date=self.day)
        self.stock.ship_quote(first_sale, shipped_date=self.day, sn_list='RESOLD,OTHER')
        first_allocation, = list_shipment_allocations(first_sale, self.db)
        with transaction(self.db) as conn:
            conn.execute(
                "INSERT INTO sn_attribution_reviews "
                "(sn, product_id, shipment_allocation_id, attribution_kind, releases_occupation, "
                "basis, impact_scope, return_rule) VALUES (?, ?, ?, 'resale_chain', 1, ?, ?, ?)",
                ('RESOLD', self.product, first_allocation['id'], '核实转卖', '原分配', '实际销售单退货'),
            )
        later_batch = self.stock.receive_batch(
            product_id=self.product, purchase_price_cents=100, quantity=1,
            date=self.day, settlement_mode='paid', account_id=self.account, sn_list='RESOLD')
        later_sale = self.order.create_quote(
            batch_id=later_batch, customer_id=self.customer, quote_price_cents=500,
            quote_quantity=1, quote_date=self.day)
        self.stock.ship_quote(later_sale, shipped_date=self.day, sn_list='RESOLD')
        explicit_resold = [dict(shipment_allocation_id=first_allocation['id'], quantity=1, sn_list='RESOLD')]
        before = export_backup_data(self.db)
        for restock, quantity, allocations in ((True, 1, explicit_resold), (False, 1, explicit_resold), (True, 2, None)):
            with self.subTest(restock=restock, quantity=quantity):
                args = dict(quantity=quantity, restock=restock, refund_account_id=None,
                            cash_refund_cents=0, restock_allocations=allocations)
                with self.assertRaisesRegex(ValidationError, '已核实转卖'):
                    self.returns.preview_sale_return(first_sale, **args)
                with self.assertRaisesRegex(ValidationError, '已核实转卖'):
                    self.returns.return_sale(first_sale, return_date=self.day, reason='测试', **args)
        self.assertEqual(export_backup_data(self.db), before)

        allowed = [dict(shipment_allocation_id=first_allocation['id'], quantity=1, sn_list='OTHER')]
        self.returns.return_sale(first_sale, quantity=1, return_date=self.day,
                                 restock=True, reason='退还未转卖的设备', restock_allocations=allowed)
        with self.assertRaisesRegex(ValidationError, '已核实转卖'):
            self.returns.return_sale(first_sale, quantity=1, return_date=self.day,
                                     restock=True, reason='留空 SN 也禁止退回已转卖设备')
        self.returns.return_sale(later_sale, quantity=1, return_date=self.day,
                                 restock=True, reason='从实际销售单退还')
        self.assertEqual(self._batch_remaining(first_batch), 1)
        self.assertEqual(self._batch_remaining(later_batch), 1)

    def _ship_two(self, price=5000):
        batch = self.stock.receive_batch(
            product_id=self.product, purchase_price_cents=100, quantity=2,
            date=self.day, settlement_mode='paid', account_id=self.account)
        quote = self.order.create_quote(
            batch_id=batch, customer_id=self.customer, quote_price_cents=price,
            quote_quantity=2, quote_date=self.day)
        self.stock.ship_quote(quote, shipped_date=self.day)
        return quote, batch

    def test_refund_cap_and_debt_first(self):
        """前置：订单 10000（5000×2）、已收 6000。退 5000 先抵欠款 4000，退款上限 1000。
        操作/断言：预览确认 refund_limit=1000、release=1000、现金 600 留存 400；
        现金 1001 被拒；现金 600 成功并回库 1 台。
        回滚点：超限退款在 return_sale 事务内回滚。"""
        quote, batch = self._ship_two(5000)
        self.payments.receive_customer_payment(
            self.customer, 6000, self.day, account_id=self.account)

        preview = self.returns.preview_sale_return(
            quote, quantity=1, restock=True, refund_account_id=self.account,
            cash_refund_cents=600, restock_allocations=None)
        self.assertEqual(preview['refund_limit_cents'], 1000)
        self.assertEqual(preview['released_balance_cents'], 1000)
        self.assertEqual(preview['retained_balance_cents'], 400)

        with self.assertRaises(ValidationError):
            self.returns.return_sale(
                quote, quantity=1, return_date='2026-12-07', restock=True,
                reason='超限退款', refund_account_id=self.account, cash_refund_cents=1001)

        self.returns.return_sale(
            quote, quantity=1, return_date='2026-12-07', restock=True,
            reason='正常退款', refund_account_id=self.account, cash_refund_cents=600)
        self.assertEqual(self._batch_remaining(batch), 1)

    def test_sale_return_over_quantity_rejected(self):
        quote, _ = self._ship_two(5000)
        self.payments.receive_customer_payment(
            self.customer, 6000, self.day, account_id=self.account)
        self.returns.return_sale(
            quote, quantity=1, return_date='2026-12-07', restock=True, reason='第一次')
        with self.assertRaises(ValidationError):
            self.returns.return_sale(
                quote, quantity=2, return_date='2026-12-07', restock=True, reason='超量')

    def test_sale_return_no_restock_keeps_inventory(self):
        quote, batch = self._ship_two(5000)
        self.payments.receive_customer_payment(
            self.customer, 6000, self.day, account_id=self.account)
        remaining = self._batch_remaining(batch)
        self.returns.return_sale(
            quote, quantity=1, return_date='2026-12-07', restock=False, reason='不回库')
        self.assertEqual(self._batch_remaining(batch), remaining)


class PurchaseReturnRegressionTests(_Base):
    def _supplier(self, name='供应商'):
        return self.parties.create(name=name)

    def _credit_batch(self, supplier_id, quantity=5, price=1000):
        return self.stock.receive_batch(
            product_id=self.product, purchase_price_cents=price, quantity=quantity,
            date=self.day, supplier_id=supplier_id, settlement_mode='credit')

    def test_no_supplier_rejected(self):
        batch = self.stock.receive_batch(
            product_id=self.product, purchase_price_cents=1000, quantity=1,
            date=self.day, settlement_mode='paid', account_id=self.account)
        with self.assertRaises(NotFoundError):
            self.returns.return_purchase(
                batch, quantity=1, return_date='2026-12-07', reason='无供应商')

    def test_quantity_over_remaining_rejected(self):
        supplier = self._supplier()
        batch = self._credit_batch(supplier, quantity=1)
        with self.assertRaises(InsufficientStockError):
            self.returns.return_purchase(
                batch, quantity=2, return_date='2026-12-07', reason='超库存')

    def test_cash_refund_over_allocated_rejected(self):
        supplier = self._supplier()
        batch = self._credit_batch(supplier, quantity=5, price=1000)
        self.payments.record_supplier_payment(supplier, 500, self.day, account_id=self.account)
        with self.assertRaises(ValidationError):
            self.returns.return_purchase(
                batch, quantity=1, return_date='2026-12-07', reason='退款超分配',
                refund_account_id=self.account, cash_refund_cents=501)

    def test_normal_purchase_return(self):
        supplier = self._supplier()
        batch = self._credit_batch(supplier, quantity=5, price=1000)
        self.payments.record_supplier_payment(supplier, 2000, self.day, account_id=self.account)
        self.returns.return_purchase(
            batch, quantity=1, return_date='2026-12-07', reason='正常退货')
        self.assertEqual(self._batch_remaining(batch), 4)
        self.assertEqual(self._supplier_balance(supplier), 2000)
        conn = connect(self.db, read_only=True)
        try:
            pr_count = conn.execute(
                'SELECT COUNT(*) FROM purchase_returns WHERE batch_id=?', (batch,)
            ).fetchone()[0]
            mv = conn.execute(
                "SELECT quantity_delta FROM inventory_movements "
                "WHERE batch_id=? AND movement_type='purchase_return'", (batch,)
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(pr_count, 1)
        self.assertEqual(mv['quantity_delta'], -1)

    def test_second_purchase_return_same_quantity_anchor(self):
        """即使库存和可退款分配充足，重提原采购退货单也必须拒绝。"""
        supplier = self._supplier()
        batch = self._credit_batch(supplier, quantity=5, price=1000)
        self.payments.record_supplier_payment(supplier, 5000, self.day, account_id=self.account)
        args = dict(quantity=1, return_date='2026-12-07', reason='退货',
                    refund_account_id=self.account, cash_refund_cents=1000)
        first = self.returns.return_purchase(batch, operation_id="return-1", **args)
        before = export_backup_data(self.db)
        with self.assertRaises(DataConflictError):
            ReturnService(self.db).return_purchase(batch, operation_id="return-1", **args)
        self.assertEqual(before, export_backup_data(self.db))
        self.assertNotEqual(first, self.returns.return_purchase(batch, operation_id="return-2", **args))


class RefundSourceTests(_Base):
    def _purchase(self):
        supplier = self.parties.create(name='供应商')
        batch = self.stock.receive_batch(
            product_id=self.product, purchase_price_cents=1000, quantity=10,
            date=self.day, supplier_id=supplier, settlement_mode='credit')
        return supplier, batch

    def _sale(self, *, ship=True):
        batch = self.stock.receive_batch(
            product_id=self.product, purchase_price_cents=100, quantity=2,
            date=self.day, settlement_mode='paid', account_id=self.account)
        quote = self.order.create_quote(
            batch_id=batch, customer_id=self.customer, quote_price_cents=5000,
            quote_quantity=2, quote_date=self.day)
        if ship:
            self.stock.ship_quote(quote, shipped_date=self.day)
        return quote

    def _assert_protected(self, payment, dependency):
        before = export_backup_data(self.db)
        with self.assertRaisesRegex(DataConflictError, dependency):
            self.payments.void_payment(payment, '作废', reversal_date=self.day)
        self.assertEqual(before, export_backup_data(self.db))
        with self.assertRaisesRegex(DataConflictError, dependency):
            self.payments.correct_payment(payment, amount_cents=7000, pay_date=self.day,
                                          remark='', reason='更正')
        self.assertEqual(before, export_backup_data(self.db))
        report = ReconciliationService(self.db).run()
        self.assertTrue(report.is_clean, report.format_text())

    def test_purchase_refund_blocks_void_and_correction(self):
        supplier, batch = self._purchase()
        payment = self.payments.record_supplier_payment(
            supplier, 6000, self.day, account_id=self.account, request_key='supplier')
        returned = self.returns.return_purchase(
            batch, quantity=5, return_date=self.day, reason='退货',
            refund_account_id=self.account, cash_refund_cents=2000)
        self.assertEqual(self._supplier_balance(supplier), 1000)
        self._assert_protected(payment, f'采购退货#{returned}')

    def test_sale_refund_blocks_void_and_correction(self):
        quote = self._sale()
        receipt = self.payments.receive_customer_payment(
            self.customer, 6000, self.day, account_id=self.account, request_key='receipt')
        returned = self.returns.return_sale(
            quote, quantity=1, restock=False, return_date=self.day, reason='退货',
            refund_account_id=self.account, cash_refund_cents=600)
        self._assert_protected(receipt.payment_id, f'销售退货#{returned}')

    def test_purchase_refund_skips_newer_voided_payment(self):
        supplier, batch = self._purchase()
        first, later = [self.payments.record_supplier_payment(
            supplier, amount, self.day, account_id=self.account) for amount in (6000, 4000)]
        self.payments.void_payment(later, '误付', reversal_date=self.day)
        self.returns.return_purchase(batch, quantity=5, return_date=self.day, reason='退货',
                                     refund_account_id=self.account, cash_refund_cents=2000)
        sources = export_backup_data(self.db)['payment_refund_allocations']
        self.assertEqual([(r['payment_id'], r['amount_cents']) for r in sources], [(first, 2000)])
        self.assertTrue(ReconciliationService(self.db).run().is_clean)

    def test_sale_refund_uses_replacement_and_skips_later_void(self):
        quote = self._sale()
        original = self.payments.receive_customer_payment(
            self.customer, 5000, self.day, account_id=self.account)
        replacement = self.payments.correct_payment(
            original.payment_id, amount_cents=6000, pay_date=self.day, remark='', reason='补正')
        later = self.payments.receive_customer_payment(
            self.customer, 4000, self.day, account_id=self.account)
        self.payments.void_payment(later.payment_id, '误收', reversal_date=self.day)
        returned = self.returns.return_sale(
            quote, quantity=1, restock=True, return_date=self.day, reason='退货',
            refund_account_id=self.account, cash_refund_cents=1000)
        sources = export_backup_data(self.db)['payment_refund_allocations']
        self.assertEqual([r['payment_id'] for r in sources], [replacement])
        self._assert_protected(replacement, f'销售退货#{returned}')

    def test_historical_void_blocks_startup_writes_advances_and_restore(self):
        supplier, batch = self._purchase()
        payment = self.payments.record_supplier_payment(
            supplier, 6000, self.day, account_id=self.account)
        returned = self.returns.return_purchase(
            batch, quantity=5, return_date=self.day, reason='退货',
            refund_account_id=self.account, cash_refund_cents=2000)
        # Reproduce 15db413 in an isolated database, keeping both original and reversal evidence.
        with patch('src.services.payment_service.list_payment_refunds', return_value=[]):
            reversal = self.payments.void_payment(payment, '旧版作废', reversal_date=self.day)
        before = export_backup_data(self.db)
        self.assertEqual(self._supplier_balance(supplier), 7000)
        assessment = inspect_database_startup(self.db)
        self.assertEqual(assessment.mode, StartupMode.READ_ONLY)
        issue, = assessment.report.issues
        self.assertEqual((issue.code, issue.difference_cents), ('REFUND_SOURCE_VOIDED', 2000))
        self.assertIn(f'采购退货#{returned}', issue.message)
        self.assertIn(f'流水#{payment}', issue.message)
        self.assertIn(f'流水#{reversal}', issue.message)
        plan = HistoricalRepairService(self.db).audit()
        self.assertFalse(plan.repairable)
        self.assertIn('退款来源', plan.blocked)
        with self.assertRaisesRegex(DataConflictError, '退款来源'):
            self.stock.receive_batch(product_id=self.product, purchase_price_cents=1000,
                quantity=1, date=self.day, supplier_id=supplier, settlement_mode='credit')
        self.assertEqual(before, export_backup_data(self.db))
        document = self.root / 'broken.json'
        export_all_to_json(document, self.db)
        target = self.root / 'target.db'
        for source, fmt in ((self.db, 'sqlite'), (document, 'json')):
            with self.assertRaisesRegex(DatabaseRestoreError, 'REFUND_SOURCE_VOIDED'):
                restore_database(source, target, backup_format=fmt)
            self.assertFalse(target.exists())

    def test_historical_corrected_receipt_blocks_customer_advances(self):
        quote = self._sale()
        receipt = self.payments.receive_customer_payment(
            self.customer, 6000, self.day, account_id=self.account)
        returned = self.returns.return_sale(
            quote, quantity=1, restock=True, return_date=self.day, reason='退货',
            refund_account_id=self.account, cash_refund_cents=600)
        with patch('src.services.payment_service.list_payment_refunds', return_value=[]):
            self.payments.correct_payment(receipt.payment_id, amount_cents=7000,
                                          pay_date=self.day, remark='', reason='旧版更正')
        issue, = ReconciliationService(self.db).run().issues
        self.assertEqual((issue.code, issue.difference_cents), ('REFUND_SOURCE_VOIDED', 600))
        self.assertIn(f'销售退货#{returned}', issue.message)
        next_quote = self._sale(ship=False)
        before = export_backup_data(self.db)
        with self.assertRaisesRegex(DataConflictError, '退款来源'):
            self.stock.ship_quote(next_quote, shipped_date=self.day)
        self.assertEqual(before, export_backup_data(self.db))

    def test_refund_must_not_reference_reversal_or_another_supplier(self):
        supplier, batch = self._purchase()
        payment = self.payments.record_supplier_payment(
            supplier, 6000, self.day, account_id=self.account)
        other = self.parties.create(name='另一供应商')
        wrong_owner = self.payments.record_supplier_payment(
            other, 6000, self.day, account_id=self.account)
        reversal = self.payments.void_payment(payment, '误付', reversal_date=self.day)
        self.payments.record_supplier_payment(supplier, 6000, self.day, account_id=self.account)
        self.returns.return_purchase(batch, quantity=5, return_date=self.day, reason='退货',
                                     refund_account_id=self.account, cash_refund_cents=2000)
        document = self.root / 'source.json'
        export_all_to_json(document, self.db)
        data = json.loads(document.read_text(encoding='utf-8'))
        before = export_backup_data(self.db)
        for source, code in ((reversal, 'REFUND_SOURCE_INVALID'), (wrong_owner, 'REFUND_SOURCE_OWNER')):
            data['data']['payment_refund_allocations'][0]['payment_id'] = source
            document.write_text(json.dumps(data), encoding='utf-8')
            with self.assertRaisesRegex(DatabaseRestoreError, code):
                restore_database(document, self.db, backup_format='json')
            self.assertEqual(before, export_backup_data(self.db))


class RequestReplayTests(_Base):
    def _submit(self, method, *args, **kwargs):
        return method(*args, request_key="retry-01", **kwargs)

    def _assert_replay(self, first, method, *args, **kwargs):
        before = export_backup_data(self.db)
        self.assertEqual(first, self._submit(method, *args, **kwargs))
        self.assertEqual(before, export_backup_data(self.db))

    def test_customer_receipt_replays_original_result(self):
        args = (self.customer, 100, self.day)
        first = self._submit(self.payments.receive_customer_payment, *args, account_id=self.account)
        batch = self.stock.receive_batch(product_id=self.product, purchase_price_cents=50,
            quantity=1, date=self.day, settlement_mode="paid", account_id=self.account)
        quote = self.order.create_quote(batch_id=batch, customer_id=self.customer,
            quote_price_cents=100, quote_quantity=1, quote_date=self.day)
        self.stock.ship_quote(quote, shipped_date=self.day)
        self._assert_replay(first, PaymentService(self.db).receive_customer_payment,
                            *args, account_id=self.account)

    def test_supplier_payment_posts_once(self):
        supplier = self.parties.create(name="供货方")
        args = (supplier, 100, self.day)
        first = self._submit(self.payments.record_supplier_payment, *args, account_id=self.account)
        self._assert_replay(first, PaymentService(self.db).record_supplier_payment,
                            *args, account_id=self.account)

    def test_paid_batch_receives_and_pays_once(self):
        args = dict(product_id=self.product, purchase_price_cents=100, quantity=2,
                    date=self.day, supplier_name="供货方", settlement_mode="paid", account_id=self.account)
        first = self._submit(self.stock.receive_batch, **args)
        self._assert_replay(first, InventoryService(self.db).receive_batch, **args)

    def test_shipment_replays_original_warnings(self):
        batch = self.stock.receive_batch(product_id=self.product, purchase_price_cents=50,
            quantity=1, date=self.day, settlement_mode="paid", account_id=self.account)
        quote = self.order.create_quote(batch_id=batch, customer_id=self.customer,
            quote_price_cents=100, quote_quantity=1, quote_date=self.day)
        args = dict(shipped_date=self.day, sn_list="unknown")
        first = self._submit(self.stock.ship_quote, quote, **args)
        self.assertTrue(first["sn_compatibility_warnings"])
        self._assert_replay(first, InventoryService(self.db).ship_quote, quote, **args)

    def test_four_request_types_reject_changed_content(self):
        supplier = self.parties.create(name="供货方")
        batch_args = dict(product_id=self.product, purchase_price_cents=50, quantity=2,
                          date=self.day, supplier_id=supplier, request_key="batch")
        batch = self.stock.receive_batch(**batch_args)
        quote = self.order.create_quote(batch_id=batch, customer_id=self.customer,
            quote_price_cents=100, quote_quantity=1, quote_date=self.day)
        scenarios = [
            (self.payments.receive_customer_payment,
             dict(customer_id=self.customer, amount_cents=100, pay_date=self.day,
                  account_id=self.account, request_key="receive"), dict(amount_cents=200)),
            (self.payments.record_supplier_payment,
             dict(supplier_id=supplier, amount_cents=100, pay_date=self.day,
                  account_id=self.account, request_key="pay"), dict(remark="改备注")),
            (self.stock.receive_batch, batch_args, dict(quantity=3)),
            (self.stock.ship_quote, dict(quote_id=quote, request_key="ship"), dict(sn_list="OTHER")),
        ]
        for submit, args, change in scenarios:
            with self.subTest(operation=submit.__name__):
                submit(**args)
                before = export_backup_data(self.db)
                with self.assertRaises(DataConflictError):
                    submit(**(args | change))
                self.assertEqual(before, export_backup_data(self.db))

    def test_failed_receipt_then_two_concurrent_retries(self):
        args = dict(product_id=self.product, purchase_price_cents=50, quantity=2, date=self.day,
                    settlement_mode="paid", supplier_name="供货方", account_id=self.account,
                    request_key="receipt")
        before = export_backup_data(self.db)
        with patch("src.services.business_request.insert_business_request", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                self.stock.receive_batch(**args)
        self.assertEqual(before, export_backup_data(self.db))
        ready = Barrier(2)
        def submit():
            ready.wait(timeout=5)
            return InventoryService(self.db).receive_batch(**args)
        with ThreadPoolExecutor(max_workers=2) as pool:
            calls = [pool.submit(submit) for _ in range(2)]
            ids = [call.result(timeout=10) for call in calls]
        self.assertEqual(ids[0], ids[1])
        for table in ("batches", "payments", "inventory_movements", "business_requests"):
            self.assertEqual(self._count(table), len(before[table]) + 1)

    def test_sqlite_and_json_restore_preserve_replay(self):
        args = dict(customer_id=self.customer, amount_cents=200, pay_date=self.day,
                    account_id=self.account, request_key="before-backup")
        original = self.payments.receive_customer_payment(**args)
        with patch.object(tempfile, "tempdir", str(self.root)):
            sql = create_backup(self.db, retain=False)
            document = self.root / "backup.json"
            export_all_to_json(document, self.db)
            for source, fmt in ((sql.path, "sqlite"), (document, "json")):
                target = self.root / fmt / "restored.db"
                restore_database(source, target, backup_format=fmt)
                before = export_backup_data(target)
                self.assertEqual(original, PaymentService(target).receive_customer_payment(**args))
                self.assertEqual(before, export_backup_data(target))
            data = json.loads(document.read_text(encoding="utf-8"))
            # A schema-7 document legitimately has no request identities.
            data["schema_version"] = 7
            del data["data"]["business_requests"]
            document.write_text(json.dumps(data), encoding="utf-8")
            legacy = self.root / "legacy.db"
            # JSON 2 was never emitted by schema 7. Reject a relabelled modern file.
            with self.assertRaises(DatabaseRestoreError):
                restore_database(document, legacy, backup_format="json")
            self.assertFalse(legacy.exists())
            del data["backup_format"], data["app_version"], data["data"]["sn_attribution_reviews"]
            data["version"] = "v1.17.1"
            document.write_text(json.dumps(data), encoding="utf-8")
            restore_database(document, legacy, backup_format="json")
            restored = export_backup_data(legacy)
            self.assertEqual(restored["business_requests"], [])
            self.assertEqual(restored["payments"], data["data"]["payments"])

    def test_invalid_original_receipt_blocks_json_restore(self):
        self.payments.receive_customer_payment(self.customer, 100, self.day,
            account_id=self.account, request_key="receipt")
        document = self.root / "bad.json"
        export_all_to_json(document, self.db)
        data = json.loads(document.read_text(encoding="utf-8"))
        data["data"]["business_requests"][0]["allocated_cents"] = 101
        document.write_text(json.dumps(data), encoding="utf-8")
        before = export_backup_data(self.db)
        with self.assertRaisesRegex(DatabaseRestoreError, "BUSINESS_REQUEST"):
            restore_database(document, self.db, backup_format="json")
        self.assertEqual(before, export_backup_data(self.db))

    def test_manual_documents_and_balance_check(self):
        finance = FinanceService(self.db)
        other = finance.create_account("资金二")
        with transaction(self.db) as conn:
            categories = dict(conn.execute(
                "SELECT kind,MIN(id) FROM finance_categories GROUP BY kind").fetchall())
        base = dict(account_id=self.account, amount_cents=100, entry_date=self.day)
        for submit, args, change in (
            (finance.record_income, base | dict(category_id=categories["income"]), dict(remark="不同")),
            (finance.record_expense, base | dict(category_id=categories["expense"]), dict(amount_cents=200)),
            (finance.transfer, dict(from_account_id=self.account, to_account_id=other,
                amount_cents=100, entry_date=self.day), dict(amount_cents=200)),
            (finance.adjust_account, dict(account_id=self.account, delta_cents=100,
                reason="调整", entry_date=self.day), dict(delta_cents=-100)),
        ):
            with self.subTest(operation=submit.__name__):
                first = submit(**args, operation_id="one")
                before = export_backup_data(self.db)
                self.assertEqual(first, submit(**args, operation_id="one"))
                with self.assertRaises(DataConflictError):
                    submit(**(args | change), operation_id="one")
                self.assertEqual(before, export_backup_data(self.db))
                self.assertNotEqual(first, submit(**args, operation_id="two"))
        check = dict(account_id=other, actual_balance_cents=500, entry_date=self.day, reason="实盘")
        self.assertIsNotNone(finance.reconcile_account(**check))
        self.assertIsNone(finance.reconcile_account(**check))
        # A historical replay still has its original result after an account is disabled.
        adjustment = dict(account_id=other, delta_cents=10, reason="测试",
                          entry_date=self.day, operation_id="historical")
        entry = finance.adjust_account(**adjustment)
        finance.update_account(other, name="资金二", is_active=False)
        before = export_backup_data(self.db)
        self.assertEqual(entry, finance.adjust_account(**adjustment))
        self.assertEqual(before, export_backup_data(self.db))

    def test_submission_retry_uses_same_key_and_only_refreshes_after_save(self):
        from PyQt6.QtWidgets import QMessageBox
        from src.ui.document_submission import submit_document, refresh_saved_document
        first_attempt = True
        def receive(**args):
            nonlocal first_attempt
            result = self.payments.receive_customer_payment(**args)
            if first_attempt:
                first_attempt = False
                raise OSError("simulated lost result")
            return result
        calls = []
        def refresh():
            calls.append(None)
            if len(calls) == 1:
                raise RuntimeError("simulated refresh failure")
        with patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.Retry):
            receipt = submit_document(None, receive, customer_id=self.customer,
                amount_cents=200, pay_date=self.day, account_id=self.account, request_key="form")
            refresh_saved_document(None, refresh)
        self.assertEqual(receipt.unapplied_cents, 200)
        self.assertEqual(len(calls), 2)
        self.assertEqual(self._count("payments"), 1)


class LedgerIdempotencyTests(_Base):
    def _post(self, conn, key, amount):
        return LedgerPostingService.post(
            conn, entry_date=self.day, event_type='manual_income',
            source_type='manual', source_id='sid', idempotency_key=key,
            lines=[
                {'account_id': self.account, 'debit_cents': amount},
                {'account_code': 'OWNER_EQUITY', 'credit_cents': amount},
            ],
        )

    def test_same_key_same_content_returns_same_id(self):
        with transaction(self.db) as conn:
            first = self._post(conn, 'key:same', 100)
            second = self._post(conn, 'key:same', 100)
        self.assertEqual(first, second)
        conn = connect(self.db, read_only=True)
        try:
            count = conn.execute(
                "SELECT COUNT(*) FROM ledger_entries WHERE idempotency_key='key:same'"
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(count, 1)

    def test_same_key_different_content_anchor(self):
        """同键不同分值必须拒绝。"""
        with transaction(self.db) as conn:
            self._post(conn, 'key:diff', 100)
            with self.assertRaises(DataConflictError):
                self._post(conn, 'key:diff', 200)

    def test_reverse_replay_and_conflicting_reversal(self):
        with transaction(self.db) as conn:
            original = self._post(conn, 'original', 100)
            args = dict(entry_id=original, entry_date=self.day, idempotency_key='reverse',
                        source_type='manual_void', source_id=original, reason='更正')
            first = LedgerPostingService.reverse(conn, **args)
        before = export_backup_data(self.db)
        with transaction(self.db) as conn:
            self.assertEqual(first, LedgerPostingService.reverse(conn, **args))
            for change in (dict(reason='其他'), dict(idempotency_key='another')):
                with self.assertRaises(DataConflictError):
                    LedgerPostingService.reverse(conn, **(args | change))
        self.assertEqual(before, export_backup_data(self.db))

    def test_two_independent_sales_return_documents(self):
        """两张独立的销售退货单可退相同数量，同一张单重放保持原结果。"""
        batch = self.stock.receive_batch(
            product_id=self.product, purchase_price_cents=100, quantity=2,
            date=self.day, settlement_mode='paid', account_id=self.account)
        quote = self.order.create_quote(
            batch_id=batch, customer_id=self.customer, quote_price_cents=500,
            quote_quantity=2, quote_date=self.day)
        self.stock.ship_quote(quote, shipped_date=self.day)
        first = self.returns.return_sale(
            quote, quantity=1, return_date='2026-12-07', restock=False, reason='退货', operation_id='sale-1')
        second = self.returns.return_sale(
            quote, quantity=1, return_date='2026-12-07', restock=False, reason='退货', operation_id='sale-2')
        self.assertNotEqual(first, second)
        before = export_backup_data(self.db)
        replay = self.returns.return_sale(quote, quantity=1, return_date='2026-12-07',
            restock=False, reason='退货', operation_id='sale-1')
        self.assertEqual(replay, first)
        with self.assertRaises(DataConflictError):
            self.returns.return_sale(quote, quantity=1, return_date='2026-12-07',
                restock=True, reason='退货', operation_id='sale-1')
        self.assertEqual(before, export_backup_data(self.db))
        conn = connect(self.db, read_only=True)
        try:
            count = conn.execute(
                'SELECT COUNT(*) FROM sales_returns WHERE quote_id=?', (quote,)
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(count, 2)


class MigrationReconcileRestoreTests(_Base):
    def _use_legacy_party_balances(self):
        with transaction(self.db) as conn:
            for table in ('customers', 'suppliers'):
                conn.execute(f'ALTER TABLE {table} RENAME COLUMN balance_cents TO old_balance_cents')
                conn.execute(f'ALTER TABLE {table} ADD COLUMN balance_cents INTEGER')
                conn.execute(f'UPDATE {table} SET balance_cents=old_balance_cents')
                conn.execute(f'ALTER TABLE {table} DROP COLUMN old_balance_cents')

    def test_new_parties_start_with_integer_zero_on_migrated_schema(self):
        self._use_legacy_party_balances()
        customer = CustomerService(self.db).create(name='旧库新增客户')
        batch = self.stock.receive_batch(
            product_id=self.product, purchase_price_cents=1200, quantity=2,
            date=self.day, supplier_name='旧库入库新增供应商', settlement_mode='paid',
            account_id=self.account,
        )
        data = export_backup_data(self.db)
        self.assertEqual(data['customers'][-1]['id'], customer)
        self.assertEqual(data['customers'][-1]['balance_cents'], 0)
        self.assertEqual(data['batches'][-1]['id'], batch)
        self.assertEqual(data['suppliers'][-1]['id'], data['batches'][-1]['supplier_id'])
        self.assertEqual(data['suppliers'][-1]['balance_cents'], 0)
        self.assertTrue(initialize_database(self.db)[0])

    def _legacy_supplier_missing_balance(self):
        self._use_legacy_party_balances()
        with transaction(self.db) as conn:
            supplier = conn.execute("INSERT INTO suppliers(name) VALUES ('旧版新增供应商')").lastrowid
        # Reproduce the old writer's NULL arithmetic only while constructing
        # the historical fixture. The current writer must reject such a cache.
        def legacy_adjust(conn, owner, delta):
            conn.execute("UPDATE suppliers SET balance_cents=balance_cents+? WHERE id=?", (delta, owner))
        with patch("src.models.repositories.adjust_supplier_balance", legacy_adjust):
            self.stock.receive_batch(
                product_id=self.product, purchase_price_cents=1200, quantity=2,
                date=self.day, supplier_id=supplier,
            )
            self.payments.record_supplier_payment(supplier, 3000, self.day, account_id=self.account)
        self.assertIsNone(self._supplier_balance(supplier))
        return supplier

    def test_missing_supplier_cache_rejects_new_business_atomically(self):
        supplier = self._legacy_supplier_missing_balance()
        before = export_backup_data(self.db)
        with self.assertRaises(DataConflictError):
            self.stock.receive_batch(product_id=self.product, purchase_price_cents=1, quantity=1,
                                     date=self.day, supplier_id=supplier, request_key="bad-cache")
        with self.assertRaises(DataConflictError):
            self.payments.record_supplier_payment(supplier, 1, self.day, account_id=self.account)
        self.assertEqual(export_backup_data(self.db), before)

    def test_startup_can_recover_missing_supplier_cache_without_changing_evidence(self):
        supplier = self._legacy_supplier_missing_balance()
        evidence = export_backup_data(self.db)
        with self.assertRaisesRegex(DatabaseRestoreError, 'CENTS_TYPE'):
            initialize_database(self.db, confirm_supplier_balance_repair=lambda _: False)
        self.assertEqual(export_backup_data(self.db), evidence)
        self.assertFalse((self.root / 'backup').exists())

        def confirm(balances):
            self.assertEqual(balances, {supplier: -600})
            return True

        self.assertTrue(initialize_database(self.db, confirm_supplier_balance_repair=confirm)[0])
        self.assertEqual(self._supplier_balance(supplier), -600)
        repaired = export_backup_data(self.db)
        for table in evidence.keys() - {'suppliers', 'audit_events', 'operation_logs'}:
            self.assertEqual(repaired[table], evidence[table], table)
        self.assertEqual(repaired['audit_events'][:-1], evidence['audit_events'])
        event = repaired['audit_events'][-1]
        self.assertEqual(event['action'], 'historical_repair')
        self.assertEqual(json.loads(event['before_json']), {'balance_cents': None})
        self.assertEqual(json.loads(event['after_json']), {'balance_cents': -600})
        backups = list((self.root / 'backup').glob('pre_historical_repair_*.db'))
        self.assertEqual(len(backups), 1)
        self.assertEqual(export_backup_data(backups[0]), evidence)
        self.assertTrue(initialize_database(self.db)[0])
        self.assertEqual(export_backup_data(self.db), repaired)

    def test_supplier_repair_reports_backup_failure_with_only_verified_safety_backups(self):
        supplier = self._legacy_supplier_missing_balance()
        repair = HistoricalRepairService(self.db)
        balances = {supplier: -600}
        before = export_backup_data(self.db)
        before_hash = file_sha256(self.db)
        for failure in (OSError('备份目录不可写'), sqlite3.OperationalError('无法写入备份')):
            with self.subTest(failure=type(failure).__name__):
                with patch('src.services.historical_repair_service.create_backup', side_effect=failure):
                    with self.assertRaisesRegex(DatabaseRestoreError, '修复前安全备份失败') as ctx:
                        repair.apply_missing_supplier_balances(balances)
                self.assertIs(ctx.exception.__cause__, failure)
                self.assertIsNone(ctx.exception.safety_backup)
        with patch('src.services.historical_repair_service.file_sha256', return_value='wrong digest'):
            with self.assertRaisesRegex(DatabaseRestoreError, '候选备份未通过验证') as ctx:
                repair.apply_missing_supplier_balances(balances)
        candidate, = (self.root / 'backup').glob('pre_historical_repair_*.db')
        self.assertIn(str(candidate), str(ctx.exception))
        self.assertIsNone(ctx.exception.safety_backup)
        self.assertEqual(file_sha256(self.db), before_hash)
        self.assertEqual(export_backup_data(self.db), before)

    def test_missing_supplier_cache_repair_rolls_back_if_ap_disagrees_with_business(self):
        supplier = self._legacy_supplier_missing_balance()
        with transaction(self.db) as conn:
            LedgerPostingService.post(
                conn, entry_date=self.day, event_type='manual_adjustment',
                source_type='diagnostic_fixture', source_id=supplier,
                idempotency_key='diagnostic_fixture',
                lines=[
                    {'account_id': self.account, 'debit_cents': 100},
                    {'account_code': 'AP', 'credit_cents': 100, 'supplier_id': supplier},
                ],
            )
        evidence = export_backup_data(self.db)
        with self.assertRaisesRegex(DatabaseRestoreError, 'SUPPLIER_BALANCE') as ctx:
            initialize_database(self.db, confirm_supplier_balance_repair=lambda _: True)
        self.assertTrue(ctx.exception.safety_backup.path.exists())
        self.assertEqual(export_backup_data(self.db), evidence)

    def test_read_only_workspace_browses_history_and_keeps_database_guarded(self):
        from PyQt6.QtWidgets import QApplication, QMessageBox
        from src.ui import startup_recovery

        app = QApplication.instance() or QApplication([])
        supplier = self._legacy_supplier_missing_balance()
        before = export_backup_data(self.db)
        with restrict_database_writes(self.db):
            assessment = inspect_database_startup(self.db)
            self.assertEqual(assessment.mode, StartupMode.READ_ONLY)
            self.assertEqual([(issue.code, issue.entity_id) for issue in assessment.report.issues],
                             [('CENTS_TYPE', supplier)])
            window = startup_recovery.StartupRecoveryWindow(assessment)
            self.assertIn('只读工作区', window.windowTitle())
            self.assertFalse(window.repair_button.isHidden())
            window.history.view.setCurrentIndex(3)
            self.assertEqual(window.history.table.rowCount(), 1)
            self.assertEqual(window.history.table.item(0, 6).text(), '3000')
            window.history.view.setCurrentIndex(2)
            self.assertEqual(window.history.table.rowCount(), 1)
            window._copy_details()
            self.assertIn('CENTS_TYPE', app.clipboard().text())
            with patch.object(startup_recovery, 'export_dialog') as export:
                window._export_diagnostics()
                export.assert_called_once_with(window, focus_error=window.error_id)
            with ThreadPoolExecutor(max_workers=1) as worker:
                pending = worker.submit(self.payments.record_supplier_payment,
                                        supplier, 100, self.day, account_id=self.account)
                with self.assertRaises(DatabaseWriteBlocked):
                    pending.result()
            with self.assertRaises(DatabaseWriteBlocked):
                connect(self.db)
            with self.assertRaises(DatabaseWriteBlocked):
                copy_database(self.db, self.db)

            with patch.object(startup_recovery, 'confirm_supplier_balance_repair', return_value=False):
                window._repair()
            self.assertEqual(export_backup_data(self.db), before)
            with patch.object(startup_recovery, 'confirm_supplier_balance_repair', return_value=True), \
                 patch.object(HistoricalRepairService, '_create_verified_backup', side_effect=OSError('备份目录不可写')), \
                 patch.object(startup_recovery, 'error_dialog') as failed:
                window._repair()
                self.assertIn('备份目录不可写', failed.call_args.args[2])
            self.assertEqual(export_backup_data(self.db), before)
            with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.Yes), \
                 patch.object(QMessageBox, 'information'):
                window._repair()
            self.assertEqual(self._supplier_balance(supplier), -600)
            self.assertEqual(inspect_database_startup(self.db, allow_upgrade=False).mode, StartupMode.NORMAL)
            with self.assertRaises(DatabaseWriteBlocked):
                connect(self.db)
            window.close()
        self.assertTrue(initialize_database(self.db)[0])

    def test_read_only_for_customer_cache_inventory_and_ledger_differences(self):
        self._use_legacy_party_balances()
        batch = self.stock.receive_batch(
            product_id=self.product, purchase_price_cents=100, quantity=2,
            date=self.day, settlement_mode='paid', account_id=self.account,
        )
        quote = self.order.create_quote(
            batch_id=batch, customer_id=self.customer, quote_price_cents=200,
            quote_quantity=1, quote_date=self.day,
        )
        with transaction(self.db) as conn:
            conn.execute('UPDATE customers SET balance_cents=NULL WHERE id=?', (self.customer,))
            conn.execute('UPDATE batches SET remaining=1 WHERE id=?', (batch,))
            conn.execute('DELETE FROM ledger_lines WHERE id=(SELECT MAX(id) FROM ledger_lines)')
        before = file_sha256(self.db)
        assessment = inspect_database_startup(self.db)
        self.assertEqual(assessment.mode, StartupMode.READ_ONLY)
        self.assertTrue({'CENTS_TYPE', 'INVENTORY_BALANCE', 'LEDGER_UNBALANCED'}.issubset(
            {issue.code for issue in assessment.report.issues}))
        self.assertEqual(HistoricalRepairService(self.db).preview_missing_supplier_balances(), {})
        self.assertEqual(file_sha256(self.db), before)
        self.assertEqual(quote, export_backup_data(self.db)['quotes'][-1]['id'])

    def test_recovery_for_corruption_foreign_key_newer_and_failed_migration(self):
        corrupt = self.root / 'corrupt.db'
        corrupt.write_bytes(b'not sqlite')
        with closing(connect(self.db)) as conn:
            conn.execute("PRAGMA foreign_keys=OFF")  # synthetic orphan for recovery classification
            conn.execute("INSERT INTO quotes(batch_id,quote_price_cents,quote_date) VALUES (99999,100,'2026-12-06')")
            conn.commit()
        future = self.root / 'future.db'
        migrate_database(future)
        with transaction(future) as conn:
            conn.execute(f'PRAGMA user_version={SCHEMA_VERSION + 1}')
        unrelated = self.root / 'other.db'
        with closing(sqlite3.connect(unrelated)) as conn:
            conn.execute('CREATE TABLE unrelated(id INTEGER)')
        for path, detail in ((corrupt, 'database'), (self.db, '外键'), (future, 'schema'), (unrelated, '缺少 StockMate')):
            with self.subTest(path=path.name):
                before = file_sha256(path)
                assessment = inspect_database_startup(path)
                self.assertEqual(assessment.mode, StartupMode.RECOVERY)
                self.assertIn(detail, str(assessment.error))
                self.assertEqual(file_sha256(path), before)
        before = file_sha256(self.db)
        with patch('src.services.database_service.check_supported_schema', return_value=SCHEMA_VERSION - 1), \
             patch('src.services.database_service.migrate_database', side_effect=DatabaseMigrationError('升级失败')):
            assessment = inspect_database_startup(self.db)
        self.assertEqual(assessment.mode, StartupMode.RECOVERY)
        self.assertEqual(assessment.failed_stage, '数据库迁移')
        self.assertEqual(str(assessment.error), '升级失败')
        self.assertEqual(file_sha256(self.db), before)

    def test_recovery_restore_keeps_guard_and_protects_future_database(self):
        source = self.root / 'clean.db'
        migrate_database(source)
        healthy = inspect_database_startup(source)
        self.assertEqual(healthy.mode, StartupMode.NORMAL)
        with closing(connect(self.db)) as conn:
            conn.execute("PRAGMA foreign_keys=OFF")  # synthetic orphan for recovery classification
            conn.execute("INSERT INTO quotes(batch_id,quote_price_cents,quote_date) VALUES (99999,100,'2026-12-06')")
            conn.commit()
        with restrict_database_writes(self.db):
            self.assertEqual(inspect_database_startup(self.db).mode, StartupMode.RECOVERY)
            restored = restore_database(source, self.db)
            self.assertTrue(restored.safety_backup.path.is_file())
            self.assertEqual(inspect_database_startup(self.db).mode, StartupMode.NORMAL)
            with self.assertRaises(DatabaseWriteBlocked):
                connect(self.db)
        with transaction(self.db) as conn:
            conn.execute(f'PRAGMA user_version={SCHEMA_VERSION + 1}')
        before = file_sha256(self.db)
        with patch('src.services.database_service.create_backup') as backup:
            with self.assertRaisesRegex(DatabaseRestoreError, '目标库版本过高，禁止替换') as ctx:
                restore_database(source, self.db)
            backup.assert_not_called()
        self.assertIsNone(ctx.exception.safety_backup)
        self.assertEqual(file_sha256(self.db), before)

    def test_main_routes_restricted_startup_without_constructing_business_window(self):
        from src import main

        supplier = self._legacy_supplier_missing_balance()
        with patch.object(main, 'QApplication') as application, \
             patch.object(main, 'get_database_path', return_value=self.db), \
             patch.object(main, 'acquire', return_value=lambda: None), \
             patch.object(main.sys, 'excepthook'), patch.object(main.sys, 'argv', ['stockmate']), \
             patch.object(main.diagnostics, 'start'), patch.object(main, 'select_source', return_value=True), \
             patch.object(main, 'MainWindow') as normal, patch.object(main, 'StartupRecoveryWindow') as restricted:
            def run_restricted_event_loop():
                with self.assertRaises(DatabaseWriteBlocked):
                    connect(self.db)
                return 0

            application.return_value.exec.side_effect = run_restricted_event_loop
            self.assertEqual(main.main(), 0)
            normal.assert_not_called()
            assessment = restricted.call_args.args[0]
            self.assertEqual(assessment.mode, StartupMode.READ_ONLY)
            self.assertEqual(assessment.report.issues[0].entity_id, supplier)
            restricted.return_value.show.assert_called_once()

    def test_repeated_restore_and_startup_preserve_audit_and_ledger(self):
        self.stock.receive_batch(
            product_id=self.product, purchase_price_cents=100, quantity=1,
            date=self.day, settlement_mode='paid', account_id=self.account)
        evidence = export_backup_data(self.db)
        for table in ('audit_events', 'operation_logs', 'ledger_entries', 'ledger_lines'):
            self.assertTrue(evidence[table], table)
        source = create_backup(self.db).path
        target = self.root / 'restored' / 'diaohuo.db'
        for _ in range(2):
            restore_database(source, target)
            self.assertTrue(initialize_database(target)[0])
            self.assertEqual(export_backup_data(target), evidence)

    def _corrupt_remaining(self, db, delta=5):
        conn = connect(db)
        try:
            conn.execute('UPDATE batches SET remaining = remaining + ?', (delta,))
            conn.commit()
        finally:
            conn.close()

    def test_dirty_batch_blocks_startup_reconcile(self):
        """前置：正常批次 remaining==流水合计，再手工 +5 破坏守恒。
        操作：initialize_database；断言：抛 DatabaseRestoreError 且 remaining 未被修平。"""
        batch = self.stock.receive_batch(
            product_id=self.product, purchase_price_cents=100, quantity=2,
            date=self.day, settlement_mode='paid', account_id=self.account)
        self._corrupt_remaining(self.db, delta=5)
        before = self._batch_remaining(batch)
        # 启动先走 migrate_database，其 _verify_database 里对 v7 库也复检库存守恒，
        # 因此首道门槛是 DatabaseMigrationError，而非 DatabaseRestoreError。
        with self.assertRaises((DatabaseMigrationError, DatabaseRestoreError)):
            initialize_database(self.db)
        self.assertEqual(self._batch_remaining(batch), before)

    def test_dirty_backup_blocks_restore_and_target_sha_unchanged(self):
        """含脏数据的备份恢复被阻止，原库 SHA 不变。"""
        target = self.root / 'target.db'
        migrate_database(target)
        ProductService(target).create(series='目标产品')
        target_sha = file_sha256(target)

        dirty = self.root / 'dirty.db'
        migrate_database(dirty)
        acct, = FinanceService(dirty).initialize_finance(
            self.day, [dict(name='现金', opening_balance_cents=100)])
        prod = ProductService(dirty).create(series='脏产品')
        InventoryService(dirty).receive_batch(
            product_id=prod, purchase_price_cents=100, quantity=2,
            date=self.day, settlement_mode='paid', account_id=acct)
        self._corrupt_remaining(dirty, delta=5)
        backup = create_backup(dirty).path

        with self.assertRaises(DatabaseRestoreError):
            restore_database(backup, target)
        self.assertEqual(file_sha256(target), target_sha)

    def test_clean_restore_replaces_then_failed_rollback(self):
        """干净备份整库替换成功；注入替换后复核失败，回滚到 pre_restore 内容。"""
        source = self.root / 'source.db'
        migrate_database(source)
        FinanceService(source).initialize_finance(
            self.day, [dict(name='现金', opening_balance_cents=100)])
        ProductService(source).create(series='源产品')
        source_backup = create_backup(source)

        target = self.root / 'target.db'
        migrate_database(target)
        FinanceService(target).initialize_finance(
            self.day, [dict(name='现金', opening_balance_cents=100)])
        ProductService(target).create(series='目标产品')

        restore_database(source_backup.path, target)
        self.assertTrue(self._has_product(target, '源产品'))
        self.assertFalse(self._has_product(target, '目标产品'))

        from src.services import database_service as service
        with prepare_database_restore(source_backup.path, target) as prepared:
            verify = service._require_clean_database

            def fail_after_copy(path):
                if path == target:
                    raise RuntimeError('注入复核失败')
                return verify(path)

            with patch.object(service, '_require_clean_database', side_effect=fail_after_copy), \
                 self.assertRaises(DatabaseRestoreError):
                service.apply_database_restore(prepared, target)
        self.assertTrue(self._has_product(target, '源产品'))


if __name__ == '__main__':
    unittest.main()
