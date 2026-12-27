"""Synthetic audit cases. No implicit application path or user preferences."""
from contextlib import closing
from dataclasses import replace
import json
from unittest.mock import patch

from test_pending_regressions import _Base
from src.models import queries as q, finance_queries as f, repositories
from src.models.connection import connect, copy_database, DatabaseRestoreError, transaction
from src.services import database_service as db
from src.services.exceptions import DataConflictError, ValidationError, NotFoundError
from src.services.finance_service import FinanceService
from src.services.funds import preview_funds
from src.services.historical_repair_service import HistoricalRepairService
from src.services.inventory_service import shipment_confirmation
from src.services.party_service import CustomerService
from src.utils.json_export import export_all_to_json, read_json_backup


class AuditControls(_Base):
    def setUp(self):
        super().setUp()
        self.finance = FinanceService(self.db)
        self.bank = self.finance.create_account("银行")
        self.supplier = self.parties.create(name="上游")
        self.batch = self.receive(8701, 4)

    def receive(self, price, n):
        return self.stock.receive_batch(product_id=self.product, purchase_price_cents=price,
                                        date=self.day, quantity=n, supplier_id=self.supplier)

    def quote(self, price=30001, n=1, customer=1):
        return self.order.create_quote(batch_id=self.batch, customer_id=customer, quote_price_cents=price,
                                       quote_date=self.day, quote_quantity=n)

    def pay(self, amount=21009, **kwargs):
        return self.payments.receive_customer_payment(self.customer, amount, self.day,
                                                      account_id=self.bank, **kwargs).payment_id

    def states(self):
        return q.export_backup_data(self.db)

    def bad_copy(self, sql):
        path = self.root / "bad.db"
        copy_database(self.db, path)
        with closing(connect(path)) as conn, conn:
            conn.executescript(sql)
        return path

    def blocked(self, sql, code="POSTING_LINK"):
        before = self.states()
        bad = self.bad_copy(sql)
        result = db.inspect_database_startup(bad)
        self.assertEqual(result.mode, db.StartupMode.READ_ONLY, result.error)
        self.assertIn(code, result.report.format_text())
        document = export_all_to_json(self.root / "bad.json", bad)
        for kind, source in (("sqlite", bad), ("json", document)):
            with self.subTest(kind=kind), self.assertRaisesRegex(DatabaseRestoreError, code):
                db.restore_database(source, self.db, backup_format=kind)
            self.assertEqual(self.states(), before)
        return result.report

    def test_A1_A2_balanced_swaps_headers_and_orphans(self):
        self.pay()
        self.payments.receive_customer_payment(self.customer, 21009, self.day, account_id=self.account)
        self.payments.record_supplier_payment(self.supplier, 21009, self.day, account_id=self.account)
        a, b = self.account, self.bank
        for sql in (
            f"UPDATE ledger_lines SET account_id={a} WHERE account_id={b}",
            f"UPDATE ledger_lines SET account_id={b} WHERE supplier_id=1 AND account_id={a}",
            f"UPDATE ledger_lines SET account_id={a+b}-account_id WHERE customer_id=1 AND account_id IN ({a},{b})",
            "UPDATE ledger_entries SET source_id='01' WHERE source_type='payment' AND source_id='1'",
            "UPDATE ledger_entries SET source_id='2' WHERE source_type='payment' AND source_id='1'",
            "UPDATE ledger_entries SET entry_date='2026-12-07' WHERE source_type='payment'",
            f"UPDATE ledger_lines SET customer_id=NULL WHERE account_id={b}",
            "UPDATE ledger_lines SET debit_cents=credit_cents,credit_cents=debit_cents WHERE customer_id=1",
            f"UPDATE ledger_lines SET debit_cents=21008 WHERE account_id={b};"
            f"INSERT INTO ledger_lines(entry_id,account_id,debit_cents,customer_id) "
            f"SELECT entry_id,{b},1,1 FROM ledger_lines WHERE account_id={b}",
        ):
            with self.subTest(sql=sql):
                self.blocked(sql)

    def test_A3_correction_and_second_reversal(self):
        pid = self.pay()
        new = self.payments.correct_payment(pid, amount_cents=16000, pay_date=self.day, reason="核对",
                                            remark="更正", account_id=self.account)
        self.payments.void_payment(new, "作废", reversal_date=self.day)
        self.finance.update_account(self.bank, name="银行", is_active=False)
        self.assertTrue(db.reconcile_database(self.db).is_clean)
        self.blocked(f"UPDATE ledger_lines SET account_id={self.account} WHERE account_id={self.bank} "
                     "AND entry_id IN (SELECT id FROM ledger_entries WHERE source_type='payment_reversal')")
        self.blocked("UPDATE ledger_entries SET reversal_of_id=1 WHERE source_type='payment_reversal'")
        before = self.states()
        with self.assertRaises(ValidationError):
            self.payments.receive_customer_payment(1, 100, self.day, account_id=self.account, supersedes_id=pid)
        self.assertEqual(self.states(), before)

    def test_B1_X4_no_partial_repair(self):
        for value in (43333, 22111):
            self.stock.ship_quote(self.quote(value), shipped_date=self.day)
        self.pay()
        self.quote(11023)
        profits = f.get_profit_report(date_from=self.day, date_to=self.day, db_path=self.db)
        self.assertEqual({r["group_key"]: r["sales_cents"]-r["cogs_cents"] for r in profits},
                         {1: 34632, 2: 13410})
        report = self.blocked(f"""
            UPDATE ledger_lines SET quote_id=2 WHERE quote_id=1 AND account_id=4;
            UPDATE ledger_lines SET account_id={self.account} WHERE account_id={self.bank};
            UPDATE quotes SET quote_price_cents=0 WHERE id=3;
            UPDATE audit_events SET after_json=json_remove(after_json,'$.quote_price_cents')
                WHERE entity_type='quotes' AND entity_id=3 AND action='create';
            UPDATE batches SET remaining=0;
        """)
        self.assertTrue({"INVENTORY_BALANCE","PRICE_AUDIT","POSTING_LINK"} <= {i.code for i in report.issues})
        self.assertIn("11023", report.format_text())
        self.assertGreaterEqual(sum(i.code == "POSTING_LINK" for i in report.issues), 2)
        plan = HistoricalRepairService(self.root / "bad.db").audit()
        self.assertTrue(plan.blocked)
        self.assertFalse(plan.repairable)

    def test_B2_B3_mixed_batches_and_refund(self):
        a, b = self.receive(1200, 2), self.receive(1700, 2)
        for restock in (True, False):
            order = self.quote(2500, 2)
            self.stock.ship_quote(order, shipped_date=self.day,
                                  allocations=[dict(batch_id=i, quantity=1) for i in (a, b)])
            self.pay(5000)
            allocation = q.list_shipment_allocations(order, self.db)[1]
            self.returns.return_sale(order, quantity=1, return_date="2027-01-02", restock=restock,
                reason="退第二批", refund_account_id=self.account, cash_refund_cents=2500,
                restock_allocations=[dict(shipment_allocation_id=allocation["id"], quantity=1)])
        self.assertEqual((self._batch_remaining(a), self._batch_remaining(b)), (0, 1))
        report = db.reconcile_database(self.db)
        self.assertTrue(report.is_clean, report.format_text())
        profits = f.get_profit_report(date_from=self.day, date_to="2027-01-31", db_path=self.db)
        self.assertEqual({r["group_key"]: r["sales_cents"]-r["cogs_cents"] for r in profits},
                         {1: 1300, 2: -400})
        self.blocked("UPDATE ledger_lines SET quote_id=3-quote_id WHERE account_id=4 AND credit_cents>0")
        self.blocked(f"UPDATE ledger_lines SET batch_id={a+b}-batch_id WHERE account_id=5")
        self.blocked("UPDATE ledger_lines SET quote_id=2 WHERE account_id=4 AND debit_cents>0 AND quote_id=1")
        self.blocked(f"UPDATE ledger_lines SET account_id={self.bank} WHERE account_id={self.account} AND quote_id=1")

    def test_C1_C2_C3_partial_or_untrustworthy_price_evidence(self):
        self.quote(1801, 2)
        for value in ("0", "3603", "null", "true", "3602.0", '3601,"total_cents":3602'):
            with self.subTest(value=value):
                report = self.blocked("UPDATE audit_events SET after_json='{" + '"total_cents":' + value +
                                      "}' WHERE entity_type='quotes'", "PRICE_AUDIT")
                self.assertIn("审计 #", report.format_text())
        self.blocked("UPDATE batches SET purchase_price_cents=0; UPDATE audit_events SET "
                     "after_json=json_remove(after_json,'$.purchase_price_cents') WHERE entity_type='batches'",
                     "PRICE_AUDIT")
        self.order.update_quote(1, batch_id=self.batch, customer_id=1, quote_price_cents=0,
                                quote_quantity=2, quote_date=self.day)
        self.order.transition(1, "已报价")
        with transaction(self.db) as conn:
            conn.execute("UPDATE audit_events SET after_json=json_remove(after_json,'$.total_cents') "
                         "WHERE entity_type='quotes' AND action='update'")
        result = db.reconcile_database(self.db)
        self.assertTrue(result.is_clean)
        self.assertTrue(result.notices and result.zero_prices)

    def test_D1_D2_strict_shape_nullable_draft(self):
        self.quote(customer=None)
        self.pay(request_key="id")
        order = self.quote(5000, 2)
        self.stock.ship_quote(order, shipped_date=self.day, sn_list="SIM001 SIM002")
        self.payments.record_supplier_payment(self.supplier, 34804, self.day, account_id=self.account)
        self.returns.return_sale(order, quantity=1, return_date=self.day, reason="模拟",
            restock=True, cash_refund_cents=1200, refund_account_id=self.bank,
            restock_allocations=[dict(shipment_allocation_id=1, quantity=1, sn_list="SIM001")])
        self.returns.return_purchase(1, quantity=1, return_date=self.day, reason="模拟",
                                     cash_refund_cents=100, refund_account_id=self.bank)
        with transaction(self.db) as conn:
            repositories.insert_price_snapshot(conn, self.day, [dict(series="测试", norm_key="test")])
            conn.execute("INSERT INTO sn_attribution_reviews(sn,product_id,shipment_allocation_id,"
                         "attribution_kind,basis,impact_scope,return_rule) "
                         "VALUES ('SIM002',1,1,'legacy_split','模拟原单','原批次','原单退货')")
        path = self.root / "record.json"
        export_all_to_json(path, self.db)
        doc = read_json_backup(path)
        self.assertTrue(all(doc["data"].values()))
        self.assertEqual(sum(len(rows[0]) for rows in doc["data"].values()), 244)
        target = self.root / "all.db"
        for _ in range(2):
            db.restore_database(path, target, backup_format="json")
            self.assertEqual(self.states(), q.export_backup_data(target))
        self.assertIsNone(doc["data"]["quotes"][0]["customer_id"])
        for table, records in doc["data"].items():
            if not records:
                continue
            row = records[0]
            for key in list(row):
                value = row.pop(key)
                path.write_text(json.dumps(doc), encoding="utf8")
                with self.subTest(table=table, key=key), self.assertRaises(ValueError):
                    read_json_backup(path)
                row[key] = value
        for key, value in (("customer_id", True), ("id", False), ("unknown", 0)):
            row = doc["data"]["quotes"][0]
            path.write_text(json.dumps(doc).replace(json.dumps(row), json.dumps(dict(row, **{key:value}))),
                            encoding="utf8")
            with self.assertRaises(ValueError):
                read_json_backup(path)

    def test_D3_copy_and_import_must_preserve_non_money_facts(self):
        self.quote()
        before = self.states()
        path = export_all_to_json(self.root / "record.json", self.db)
        def lose_field(conn, table, record):
            if table == "quotes":
                record = dict(record, customer_id=None)
            return repositories.import_record(conn, table, record)
        with patch("src.utils.json_export.import_record", lose_field), self.assertRaisesRegex(
                DatabaseRestoreError, "customer_id 恢复前后不一致"):
            db.restore_database(path, self.db, backup_format="json")
        self.assertEqual(self.states(), before)
        def lose_remark(source, target):
            copy_database(source, target)
            if target == self.db and source.name == "prepared.db":
                with transaction(target) as conn:
                    conn.execute("UPDATE ledger_entries SET remark='丢失'")
        with patch.object(db, "copy_database", lose_remark), self.assertRaisesRegex(
                DatabaseRestoreError, "已还原恢复前状态"):
            db.restore_database(path, self.db, backup_format="json")
        self.assertEqual(self.states(), before)

    def test_E3_confirmed_identity_and_remaining_are_rechecked(self):
        order = self.quote()
        others = CustomerService(self.db).create(name="其他")
        items = [dict(batch_id=1, quantity=1)]
        def confirmation():
            return shipment_confirmation(q.get_quote_detail(order, self.db), q.list_batches(self.product, self.db), items)
        def submit(snapshot):
            return self.stock.ship_quote(order, shipped_date=self.day, allocations=items,
                                         expected_shipment=snapshot, request_key="ship")
        snapshot = confirmation()
        self.order.update_quote(order, batch_id=self.batch, customer_id=others, quote_price_cents=30001,
                                quote_quantity=1, quote_date=self.day)
        before = self.states()
        with self.assertRaises(DataConflictError):
            submit(snapshot)
        self.assertEqual(self.states(), before)
        fresh = confirmation()
        self.stock.ship_quote(self.quote(), shipped_date=self.day)
        with self.assertRaises(DataConflictError):
            submit(fresh)
        result = submit(confirmation())
        before = self.states()
        self.assertEqual(result, submit(snapshot))
        self.assertEqual(self.states(), before)

    def test_F2_archived_history_never_disappears(self):
        self.stock.ship_quote(self.quote(29962), shipped_date=self.day)
        for _ in range(7):
            self.quote()
        with transaction(self.db) as conn:
            for table in ("customers", "suppliers"):
                conn.execute(f"UPDATE {table} SET deleted_at=CURRENT_TIMESTAMP WHERE id=1")
        self.assertEqual(len(q.search_quotes(customer_id=1, db_path=self.db)), 8)
        self.assertIn("已归档", q.get_quote_detail(1, self.db)["customer_name"])
        self.assertIn("已归档", q.list_batches(self.product, self.db)[0]["supplier_name"])
        self.assertFalse(q.list_customers(db_path=self.db) or q.list_suppliers(db_path=self.db))
        summary = f.get_finance_dashboard(self.day, self.day, self.db)
        self.assertEqual((summary["receivable_cents"], summary["payable_cents"]), (29962, 34804))

    def test_G1_G2_G3_reconciliation_types_limits_and_staleness(self):
        def settle(value, **kwargs):
            return self.finance.reconcile_account(account_id=self.account, actual_balance_cents=value,
                                                  entry_date=self.day, reason="实盘", **kwargs)
        for value in (17031, 0, 1, 100000000, -31):
            self.assertIsNotNone(settle(value))
            before = self.states()
            self.assertIsNone(settle(value))
            for invalid in (True, False, 1.0, "1", None, 2**63, -2**63-1):
                with self.subTest(invalid=invalid), self.assertRaises(ValidationError):
                    settle(invalid)
            with self.assertRaises(ValidationError):
                preview_funds(self.db, True, value, actual=True)
            expected = preview_funds(self.db, self.account, 1, actual=True)
            with self.assertRaises(ValidationError):
                settle(1, expected_funds=replace(expected, after_cents=True))
            self.assertEqual(before, self.states())
        self.payments.receive_customer_payment(1, 100, self.day, account_id=self.account)
        before = self.states()
        with self.assertRaises(DataConflictError):
            settle(1, expected_funds=expected)
        with self.assertRaises(ValidationError):
            settle(-2**63)
        with patch("src.services.finance_service.audit", side_effect=RuntimeError), self.assertRaises(RuntimeError):
            settle(200)
        self.assertEqual(self.states(), before)

    def test_X5_corruption_inside_transaction_leaves_no_success(self):
        from src.models.finance_repository import insert_ledger_line
        def wrong_account(conn, **line):
            if line["account_id"] == self.bank:
                line["account_id"] = self.account
            return insert_ledger_line(conn, **line)
        before = self.states()
        with patch("src.services.ledger_posting_service.insert_ledger_line", wrong_account), self.assertRaises(
                DataConflictError):
            self.pay(request_key="same")
        self.assertEqual(before, self.states())
        pid = self.pay(request_key="same")
        self.assertEqual(pid, self.pay(request_key="same"))

    def test_X2_sales_and_purchase_have_distinct_limits(self):
        batch = self.receive(500000, 2)
        vendor = self.parties.create(name="独立供货方")
        credit = self.stock.receive_batch(product_id=self.product, purchase_price_cents=500000,
                                          date=self.day, quantity=2, supplier_id=vendor)
        order = self.order.create_quote(batch_id=batch, quote_price_cents=500000,
            quote_quantity=2, customer_id=self.customer, quote_date=self.day)
        self.stock.ship_quote(order, shipped_date=self.day)
        pid = self.pay(600000)
        sid = self.payments.record_supplier_payment(vendor, 600000, self.day, account_id=self.bank)
        sale = dict(quote_id=order, quantity=1, restock=True, return_date=self.day,
                    reason="销售退货", refund_account_id=self.account)
        purchase = dict(batch_id=credit, quantity=1, return_date=self.day,
                        reason="采购退货", refund_account_id=self.account)
        before = self.states()
        with self.assertRaises(ValidationError):
            self.returns.return_sale(**sale, cash_refund_cents=100001)
        with self.assertRaises(ValidationError):
            self.returns.return_purchase(**purchase, cash_refund_cents=500001)
        self.assertEqual(before, self.states())
        self.returns.return_sale(**sale, cash_refund_cents=60000)
        self.returns.return_purchase(**purchase, cash_refund_cents=500000)
        state = self.states()
        self.assertEqual([(r["payment_id"], r["amount_cents"]) for r in state["payment_refund_allocations"]],
                         [(pid, 60000), (sid, 500000)])
        self.assertEqual(state["quotes"][0]["received_amount_cents"], 500000)
        customer, = f.list_counterparty_balances("customer", self.db)
        self.assertEqual((customer["advance_cents"], customer["balance_cents"]), (40000, -40000))
        self.assertTrue(db.reconcile_database(self.db).is_clean)

    def test_X5_interruption_and_lost_response(self):
        order = self.quote()
        before = self.states()
        for point in ("src.services.inventory_service.set_quote_status",
                      "src.services.ledger_posting_service.insert_ledger_line",
                      "src.services.inventory_service.insert_inventory_movement",
                      "src.services.inventory_service.log_operation",
                      "src.services.business_request.insert_business_request"):
            with self.subTest(point=point), patch(point, side_effect=RuntimeError), self.assertRaises(RuntimeError):
                self.stock.ship_quote(order, shipped_date=self.day, request_key="one")
            self.assertEqual(self.states(), before)
        def lost(event):
            if event == "committed":
                raise RuntimeError("提交后断线")
        with patch("src.models.connection.transaction_event", lost), self.assertRaises(RuntimeError):
            self.stock.ship_quote(order, shipped_date=self.day, request_key="one")
        after = self.states()
        self.assertEqual(len(after["shipment_snapshots"]), 1)
        self.stock.ship_quote(order, shipped_date=self.day, request_key="one")
        self.assertEqual(self.states(), after)

    def test_X6_rollback_preserves_read_only_state_and_detects_double_failure(self):
        self.pay()
        target = self.bad_copy(f"UPDATE ledger_lines SET account_id={self.account} WHERE account_id={self.bank}")
        old = q.export_backup_data(target)
        with db.prepare_database_restore(self.db, target) as prepared:
            original = db._require_clean_database
            def fail_after_copy(path):
                if path == target:
                    raise RuntimeError("替换后故障")
                return original(path)
            with patch.object(db, "_require_clean_database", fail_after_copy), self.assertRaisesRegex(
                    DatabaseRestoreError, "已还原恢复前状态"):
                db.apply_database_restore(prepared, target)
        self.assertEqual(q.export_backup_data(target), old)
        self.assertEqual(db.inspect_database_startup(target).mode, db.StartupMode.READ_ONLY)
        absent = self.root / "absent.db"
        with db.prepare_database_restore(self.db, absent) as prepared:
            with patch.object(db, "copy_database", side_effect=OSError("模拟中断")), self.assertRaisesRegex(
                    DatabaseRestoreError, "原目标不存在"):
                db.apply_database_restore(prepared, absent)
        self.assertFalse(absent.exists())
        def damage_copy(source, destination):
            copy_database(source, destination)
            if destination == target:
                with transaction(target) as conn:
                    conn.execute("UPDATE products SET note='副本异常'")
        with db.prepare_database_restore(self.db, target) as prepared:
            with patch.object(db, "copy_database", damage_copy), self.assertRaises(db.RestoreRollbackError) as failure:
                db.apply_database_restore(prepared, target)
        self.assertEqual(q.export_backup_data(failure.exception.safety_backup.path), old)
        self.assertEqual(q.export_backup_data(prepared.staged), self.states())
        self.assertIn(str(prepared.staged), str(failure.exception))
        with self.assertRaises(PermissionError):
            connect(target)

    def test_X6_committed_wal_and_unowned_sidecar(self):
        target = self.root / "wal-target.db"
        orphan = self.root / "wal-target.db-wal"
        orphan.write_bytes(b"unowned")
        with self.assertRaisesRegex(DatabaseRestoreError, "关联文件"):
            db.restore_database(self.db, target)
        self.assertEqual(orphan.read_bytes(), b"unowned")
        self.assertFalse(target.exists())

        target = self.root / "fresh.db"
        with closing(connect(self.db)) as keep_open:
            keep_open.execute("PRAGMA wal_autocheckpoint=0")
            keep_open.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            self.pay(request_key="wal")
            self.assertTrue(db.file_state(self.db).wal)
            db.restore_database(self.db, target)
            self.assertEqual(q.export_backup_data(target), self.states())
            with db.prepare_database_restore(self.db, target) as prepared:
                self.pay(request_key="later")
                with self.assertRaisesRegex(DatabaseRestoreError, "变化"):
                    db.apply_database_restore(prepared, target)
            self.assertEqual(len(q.export_backup_data(target)["payments"]), 1)

    def test_A4_supplier_advances_and_cash_receipts(self):
        vendor = self.parties.create(name="预付")
        self.payments.record_supplier_payment(vendor, 1500, self.day, account_id=self.account)
        def paid(supplier):
            return self.stock.receive_batch(product_id=self.product, purchase_price_cents=1000,
                quantity=1, date=self.day, supplier_id=supplier, settlement_mode="paid", account_id=self.bank)
        paid(vendor)
        self.assertEqual(self._count("payments"), 1)
        partial = paid(vendor)
        paid(None)
        self.assertEqual([r["amount_cents"] for r in self.states()["payments"]], [1500, 500])
        self.finance.transfer(from_account_id=self.account, to_account_id=self.bank,
                              amount_cents=1800, entry_date=self.day)
        self.assertTrue(db.reconcile_database(self.db).is_clean)
        self.blocked(f"UPDATE ledger_lines SET account_id={self.account} WHERE batch_id={partial} "
                     f"AND account_id={self.bank}")
        self.blocked(f"UPDATE audit_events SET after_json=json_set(after_json,'$.advance_applied_cents',null) "
                     f"WHERE entity_type='batches' AND entity_id={partial}")

    def test_G3_adjustment_requires_equity_and_audit(self):
        from src.models.finance_repository import insert_ledger_line
        def wrong_equity(conn, **line):
            if line["account_id"] != self.bank:
                line["account_id"] = self.account
            return insert_ledger_line(conn, **line)
        before = self.states()
        for point, effect in (("src.services.ledger_posting_service.insert_ledger_line", wrong_equity),
                              ("src.services.finance_service.audit", lambda *a, **kw: None)):
            with patch(point, effect), self.assertRaises(DataConflictError):
                self.finance.reconcile_account(account_id=self.bank, entry_date=self.day,
                                               actual_balance_cents=1, reason="实盘")
            self.assertEqual(self.states(), before)

    def test_X3_writer_contention_cannot_overwrite_receipt(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event
        acquired, competing = Event(), Event()
        preview = preview_funds(self.db, self.bank, 17031, actual=True)
        def start(event):
            if event == "started" and not acquired.is_set():
                acquired.set()
                self.assertTrue(competing.wait(5))
        def connection(*args, **kwargs):
            conn = connect(*args, **kwargs)
            if acquired.is_set():
                competing.set()
            return conn
        with patch("src.models.connection.transaction_event", start), patch(
                "src.models.connection.connect", connection), ThreadPoolExecutor(2) as pool:
            first = pool.submit(self.pay, request_key="race")
            self.assertTrue(acquired.wait(5))
            second = pool.submit(self.finance.reconcile_account, account_id=self.bank,
                actual_balance_cents=17031, entry_date=self.day, reason="实盘", expected_funds=preview)
            pid = first.result(timeout=10)
            with self.assertRaises(DataConflictError):
                second.result(timeout=10)
        self.assertEqual(pid, self.pay(request_key="race"))
        self.assertEqual(preview_funds(self.db, self.bank, 0).before_cents, 21009)
        self.assertEqual(self._count("payments"), 1)
        self.assertTrue(db.reconcile_database(self.db).is_clean)

    def test_E1_E2_customer_mandatory_only_for_shipment(self):
        order = self.quote(customer=None)
        for step in range(2):
            if step:
                self.order.transition(order, "已报价")
            before = self.states()
            with self.assertRaisesRegex(ValidationError, "客户"):
                self.stock.ship_quote(order, shipped_date=self.day, request_key="from-draft")
            self.assertEqual(self.states(), before)
        self.order.update_quote(order, batch_id=1, customer_id=1, quote_price_cents=30001,
                                quote_quantity=1, quote_date=self.day)
        self.stock.ship_quote(order, shipped_date=self.day, request_key="from-draft")
        result = self.payments.receive_customer_payment(1, 30001, self.day, account_id=self.bank)
        self.assertEqual((result.allocated_cents, result.unapplied_cents), (30001, 0))
        self.assertEqual(self._quote_status(order), "已收款")
        self.blocked("UPDATE quotes SET customer_id=NULL WHERE id=1", "SALE_OWNER")
        self.returns.return_sale(order, quantity=1, return_date=self.day, restock=True, reason="退回")
        self.blocked("UPDATE quotes SET customer_id=NULL WHERE id=1", "SALE_OWNER")

    def test_F1_net_zero_and_pending_are_not_settled(self):
        customers = CustomerService(self.db)
        order = self.quote(500)
        with self.assertRaisesRegex(ValidationError, "待履行"):
            customers.delete(1)
        self.stock.ship_quote(order, shipped_date=self.day)
        with self.assertRaisesRegex(ValidationError, "500"):
            customers.delete(1)
        self.pay(500)
        self.payments.record_supplier_payment(1, 34804, self.day, account_id=self.bank)
        with transaction(self.db) as conn:
            conn.execute("UPDATE quotes SET status='已出库',received_amount_cents=0,paid=0 WHERE id=1")
            conn.execute("INSERT INTO payment_allocations(payment_id,quote_id,amount_cents) VALUES(1,1,-500)")
            conn.execute("INSERT INTO supplier_payment_allocations(payment_id,batch_id,amount_cents) VALUES(2,1,-500)")
        before = self.states()
        for party in (customers, self.parties):
            with self.assertRaisesRegex(ValidationError, "未结 500 分，可用款 500 分，账本净额 0 分"):
                party.delete(1)
        self.assertEqual(self.states(), before)

    def test_F2_restore_obligations_to_same_id_with_namesake(self):
        customers = CustomerService(self.db)
        self.stock.ship_quote(self.quote(29962), shipped_date=self.day)
        for _ in range(7):
            self.quote()
        with transaction(self.db) as conn:
            for table in ("customers", "suppliers"):
                repositories.soft_delete(conn, table, 1, "模拟旧版归档")
        second = customers.create(name="客户")
        supplier = self.parties.create(name="上游")
        report = db.reconcile_database(self.db)
        self.assertTrue(report.is_clean, report.format_text())
        self.assertIn("29962", report.format_text())
        with self.assertRaises(NotFoundError):
            self.stock.ship_quote(2, shipped_date=self.day)
        with self.assertRaises(NotFoundError):
            self.pay(29962)
        before = self.states()
        for party, other in ((customers, second), (self.parties, supplier)):
            preview = party.preview_restore(1)
            self.assertEqual(preview.namesakes, (other,))
            with patch("src.services.party_service.log_operation", side_effect=RuntimeError), self.assertRaises(RuntimeError):
                party.restore(preview, reason="测试")
            self.assertEqual(party.preview_restore(1), preview)
            self.assertEqual(party.restore(preview, reason="核实合同"), 1)
            with self.assertRaises(DataConflictError):
                party.restore(preview, reason="重复")
        after = self.states()
        for table in before.keys() - {"customers", "suppliers", "audit_events", "operation_logs"}:
            self.assertEqual(before[table], after[table], table)
        self.assertEqual([e["action"] for e in after["audit_events"][-2:]], ["restore_party"]*2)
        self.assertEqual(len(q.search_quotes(customer_id=1, db_path=self.db)), 8)
        self.pay(29962)
        self.assertEqual(self._quote_status(1), "已收款")
        self.assertEqual(self.states()["payments"][-1]["customer_id"], 1)

    def test_F3_same_second_rearchive_and_original_dependencies(self):
        customers = CustomerService(self.db)
        self.stock.ship_quote(self.quote(), shipped_date=self.day, request_key="first")
        pid = self.pay(30001, request_key="paid")
        sid = self.payments.record_supplier_payment(1, 34804, self.day, account_id=self.account)
        for party in (customers, self.parties):
            party.delete(1, reason="已清")
            original = party.preview_restore(1)
            party.restore(original, reason="复查")
            party.delete(1, reason="已清")
            with self.assertRaises(DataConflictError):
                party.restore(original, reason="过期")
        before = self.states()
        self.stock.ship_quote(1, shipped_date=self.day, request_key="first")
        self.assertEqual(pid, self.pay(30001, request_key="paid"))
        for number in (pid, sid):
            with self.assertRaises(NotFoundError):
                self.payments.void_payment(number, "原单", reversal_date=self.day)
            with self.assertRaises(NotFoundError):
                self.payments.correct_payment(number, amount_cents=123, pay_date=self.day, remark="", reason="原单")
        with self.assertRaises(NotFoundError):
            self.returns.return_sale(1, quantity=1, return_date=self.day, restock=True, reason="原单")
        with self.assertRaises(NotFoundError):
            self.returns.return_purchase(1, quantity=1, return_date=self.day, reason="原单")
        self.assertEqual(self.states(), before)

    def test_X1_X7_restore_each_stage(self):
        customers = CustomerService(self.db)
        def roundtrip():
            before = self.states()
            path = export_all_to_json(self.root / "stage.json", self.db)
            via_json = self.root / "next.db"
            db.restore_database(path, via_json, backup_format="json")
            db.restore_database(via_json, self.db)
            self.assertEqual(before, self.states())
        second = self.receive(1700, 2)
        order = self.quote(30001, n=2, customer=None)
        roundtrip()
        self.order.update_quote(order, batch_id=1, customer_id=1, quote_price_cents=30001,
                                quote_quantity=2, quote_date=self.day)
        self.pay(10000, request_key="advance")
        roundtrip()
        self.stock.ship_quote(order, shipped_date=self.day, request_key="ship", allocations=[
            dict(batch_id=1, quantity=1, sn_list="MODEL001"),
            dict(batch_id=second, quantity=1, sn_list="MODEL002")])
        self.assertEqual(self.states()["quotes"][0]["received_amount_cents"], 10000)
        roundtrip()
        self.payments.receive_customer_payment(1, 50002, "2027-01-02", account_id=self.bank, request_key="tail")
        customers.delete(1)
        roundtrip()
        customers.restore(customers.preview_restore(1), reason="核对原单后退货")
        self.returns.return_sale(order, quantity=1, restock=True, return_date="2027-01-03",
            reason="退第二批", refund_account_id=self.account, cash_refund_cents=30001,
            restock_allocations=[dict(shipment_allocation_id=2, quantity=1, sn_list="MODEL002")])
        roundtrip()
        self.assertEqual((self._batch_remaining(1), self._batch_remaining(second)), (3, 2))
        self.assertEqual(f.get_finance_dashboard(self.day,self.day,self.db)["sales_cents"], 60002)
        self.assertEqual(f.get_finance_dashboard("2027-01-01","2027-01-31",self.db)["sales_cents"], -30001)
        self.assertTrue(db.reconcile_database(self.db).is_clean)

    def test_003_cost_every_source(self):
        self.stock.ship_quote(self.quote(), shipped_date=self.day)
        self.returns.return_sale(1, quantity=1, restock=True, return_date=self.day, reason="退回")
        self.returns.return_purchase(1, quantity=1, return_date=self.day, reason="退货")
        self.assertEqual(self._count("inventory_movements"), 4)
        for number in range(1, 5):
            self.blocked(f"UPDATE inventory_movements SET total_cost_cents=777 WHERE id={number}",
                         "MOVEMENT_COST")

    def test_F4_archived_opening_must_be_restored_before_finance(self):
        from src.models.migrations import migrate_database
        from src.services.party_service import SupplierService
        path = self.root / "opening.db"
        migrate_database(path)
        service = SupplierService(path)
        number = service.create(name="旧版供应商")
        with transaction(path) as conn:
            conn.execute("INSERT INTO products(series) VALUES('旧机型')")
            conn.execute("INSERT INTO batches(product_id,supplier_id,date,quantity,remaining,purchase_price_cents)"
                         " VALUES(1,1,'2025-01-01',1,1,89932)")
            conn.execute("INSERT INTO inventory_movements(movement_date,movement_type,product_id,batch_id,"
                         "quantity_delta,unit_cost_cents,total_cost_cents,source_type,source_id,idempotency_key)"
                         " VALUES('2025-01-01','purchase_receipt',1,1,1,89932,89932,'batch','1','batch:1:receipt')")
            conn.execute("UPDATE suppliers SET balance_cents=89932 WHERE id=1")
            repositories.soft_delete(conn, "suppliers", number, "模拟旧版归档")
        before = q.export_backup_data(path)
        finance = FinanceService(path)
        with self.assertRaisesRegex(ValidationError, "恢复"):
            finance.initialize_finance(self.day, [dict(name="现金")])
        self.assertEqual(before, q.export_backup_data(path))
        service.restore(service.preview_restore(number), reason="已查验旧批次")
        finance.initialize_finance(self.day, [dict(name="现金")])
        self.assertEqual(f.list_counterparty_balances("supplier", path)[0]["balance_cents"], 89932)
        report = db.reconcile_database(path)
        self.assertTrue(report.is_clean, report.format_text())
        with self.assertRaisesRegex(ValidationError, "89932"):
            service.delete(number)

    def test_X3_archive_races_use_locked_balances(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        customers = CustomerService(self.db)
        for case in ("receipt", "ship", "same"):
            number = customers.create(name=case)
            order = self.quote(customer=number) if case == "ship" else None
            barrier = Barrier(2)
            def submit(archive):
                barrier.wait(timeout=5)
                try:
                    if archive:
                        customers.delete(number)
                        return "archived"
                    if order:
                        self.stock.ship_quote(order, shipped_date=self.day, request_key=case)
                        return "shipped"
                    result = self.payments.receive_customer_payment(number, 500, self.day,
                        account_id=self.bank, request_key=case)
                    return result.payment_id
                except (NotFoundError, ValidationError):
                    return "rejected"
            with ThreadPoolExecutor(2) as pool:
                first, second = list(pool.map(submit, (case != "same", False)))
            if case == "ship":
                self.assertEqual((first, second), ("rejected", "shipped"))
            elif case == "same":
                self.assertEqual(first, second)
                self.assertIs(type(first), int)
            else:
                self.assertTrue((first == "archived" and second == "rejected")
                                or (first == "rejected" and type(second) is int))
            self.assertTrue(db.reconcile_database(self.db).is_clean)

    def test_X8_all_writer_guards_and_tampered_definition(self):
        import sqlite3
        from src.models.backup_contract import business_columns
        before = self.states()
        with closing(sqlite3.connect(self.db)) as old:
            self.assertEqual(old.execute("SELECT count(*) FROM sqlite_master WHERE type='trigger'").fetchone()[0], 78)
            for table in business_columns():
                for sql in (f'INSERT INTO "{table}" DEFAULT VALUES', f'UPDATE "{table}" SET id=id',
                            f'DELETE FROM "{table}"'):
                    with self.subTest(sql=sql), self.assertRaisesRegex(sqlite3.OperationalError, "stockmate_writer_v10"):
                        old.execute(sql)
            self.assertEqual(old.execute("SELECT count(*) FROM batches").fetchone()[0], 1)
        self.assertEqual(self.states(), before)
        bad = self.bad_copy("DROP TRIGGER stockmate_v10_products_insert; CREATE TRIGGER "
                            "stockmate_v10_products_insert BEFORE INSERT ON products BEGIN SELECT 1; END")
        result = db.inspect_database_startup(bad)
        self.assertEqual(result.mode, db.StartupMode.RECOVERY)
        self.assertIn("写入保护", str(result.error))
        with self.assertRaisesRegex(DatabaseRestoreError, "写入保护"):
            db.restore_database(bad, self.db)
        self.assertEqual(self.states(), before)
