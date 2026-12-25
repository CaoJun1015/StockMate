import os
import sqlite3
import tempfile
import unittest
from datetime import date, datetime, timedelta
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from unittest.mock import patch

from openpyxl import load_workbook

from src.models.connection import DatabaseRestoreError, connect, create_backup, file_sha256, transaction
from src.models.finance_queries import get_finance_dashboard
from src.models.migrations import migrate_database
from src.models.queries import quote_page, list_stale_quotes, export_backup_data, list_shipment_allocations, search_quotes
from src.services import database_service
from src.services.database_service import restore_database, reconcile_database
from src.services.finance_service import FinanceService
from src.services.inventory_service import InventoryService
from src.services.order_service import OrderService
from src.services.party_service import CustomerService
from src.services.payment_service import PaymentService
from src.services.product_service import ProductService
from src.services.return_service import ReturnService
from src.utils.excel_export import export_quotes_to_excel
from src.utils.json_export import export_all_to_json, read_json_backup
from src.utils.quote_profit import quote_profit


class QuoteAndBackupTests(unittest.TestCase):
    day = '2026-10-01'

    def setUp(self):
        folder = tempfile.TemporaryDirectory(dir='.')
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        tempdir = patch.object(tempfile, 'tempdir', str(self.root))
        tempdir.start()
        self.addCleanup(tempdir.stop)
        self.db = self.root / 'test.db'
        migrate_database(self.db)
        self.account, = FinanceService(self.db).initialize_finance(
            self.day, [dict(name='现金', opening_balance_cents=2000000)]
        )
        self.stock = InventoryService(self.db)
        self.product = ProductService(self.db).create(series='测试机型')
        self.customer = CustomerService(self.db).create(name='客户')

    def batch(self, price, product=None):
        return self.stock.receive_batch(product_id=product or self.product,
            purchase_price_cents=price, quantity=1, date=self.day,
            settlement_mode='paid', account_id=self.account)

    def shipment(self):
        batches = [self.batch(cost) for cost in (400000, 450000)]
        order = OrderService(self.db).create_quote(batch_id=batches[0],
            customer_id=self.customer, quote_price_cents=500000, quote_quantity=2,
            quote_date=self.day)
        self.stock.ship_quote(order, shipped_date=self.day, allocations=[
            dict(batch_id=batch, quantity=1) for batch in batches])
        return order

    def rows(self):
        return search_quotes(date_to='2026-10-31', db_path=self.db)

    def check_actual(self, sales, cost):
        row, = self.rows()
        self.assertEqual((row['actual_sales_cents'], row['actual_cost_cents']), (sales, cost))
        self.assertEqual(quote_profit(row), ('实际', sales-cost))
        path = export_quotes_to_excel([row], self.root/'quotes.xlsx')
        book = load_workbook(path)
        self.assertEqual(book.active['M2'].value, (sales-cost)/100)
        self.assertEqual(book.active['M3'].value, (sales-cost)/100)
        self.assertEqual(book.active['T2'].value, '实际')
        book.close()

    def return_one(self, order, index, restock):
        allocation = list_shipment_allocations(order, self.db)[index]
        ReturnService(self.db).return_sale(order, quantity=1, return_date='2026-11-01',
            restock=restock, reason='测试退货', restock_allocations=[
                dict(shipment_allocation_id=allocation['id'], quantity=1)])

    def test_paid_then_two_returns(self):
        order = self.shipment()
        self.check_actual(1000000, 850000)
        PaymentService(self.db).receive_customer_payment(self.customer, 1000000,
            self.day, account_id=self.account)
        self.check_actual(1000000, 850000)
        self.return_one(order, 1, True)
        self.check_actual(500000, 400000)
        october = get_finance_dashboard('2026-10-01', '2026-10-31', self.db)
        november = get_finance_dashboard('2026-11-01', '2026-11-30', self.db)
        self.assertEqual(october['gross_profit_cents'], 150000)
        self.assertEqual(november['gross_profit_cents'], -50000)
        self.return_one(order, 0, True)
        self.check_actual(0, 0)

    def test_scrapped_return(self):
        order = self.shipment()
        self.return_one(order, 1, False)
        self.check_actual(500000, 850000)

    def test_estimate_to_actual(self):
        batch = self.batch(400000)
        order = OrderService(self.db).create_quote(batch_id=batch, customer_id=self.customer,
            quote_price_cents=565000, quote_quantity=1, quote_date=self.day,
            tax_rate=.13, quote_tax_inclusive=True)
        self.assertEqual(quote_profit(self.rows()[0]), ('预计', 100000))
        self.stock.ship_quote(order, shipped_date=self.day)
        self.check_actual(565000, 400000)

    def test_mixed_pages_and_workbook(self):
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from PyQt6.QtWidgets import QApplication
        from src.ui.record_tab import RecordTab
        app = QApplication.instance() or QApplication([])
        self.shipment()
        actual, = self.rows()
        orders = OrderService(self.db)
        def new_quote():
            return orders.create_quote(batch_id=actual['batch_id'], customer_id=self.customer,
                quote_price_cents=430000, quote_quantity=2, quote_date=self.day)
        new_quote()
        cancelled = new_quote()
        orders.cancel_quote(cancelled, '测试取消')
        historical = new_quote()
        with transaction(self.db) as conn:
            conn.execute("UPDATE quotes SET status='已出库' WHERE id=?", (historical,))
        rows = sorted(self.rows(), key=lambda row: row['id'])
        tab = RecordTab(None)
        tab._page_size = 1
        from PyQt6.QtCore import QDate
        tab.date_from.blockSignals(True)
        tab.date_from.setDate(QDate(2026, 10, 1))
        tab.date_to.blockSignals(True)
        tab.date_to.setDate(QDate(2026, 10, 31))
        def page_query(*args, **kwargs):
            return quote_page(*args, **kwargs, db_path=self.db)
        with patch('src.ui.record_tab.quote_page', side_effect=page_query) as pages:
            tab.refresh_records()
            summary = tab.stats_label.text()
            self.assertIn('1,500.00', summary)
            self.assertIn('600.00', summary)
            self.assertIn('待核对 1 单', summary)
            self.assertEqual(tab.record_table.item(0,0).text(), str(historical))
            with patch('src.diagnostics.emit') as emit:
                tab._change_page(1)
                tab.refresh_records(skip_if_unchanged=True)
            completed = [call for call in emit.call_args_list if call.args[0] == 'refresh.completed']
            self.assertEqual([call.args[1] for call in completed], ['success', 'skipped'])
            self.assertEqual(completed[0].kwargs['row_count'], 1)
            self.assertEqual(completed[1].kwargs['error_code'], 'UNCHANGED_FILTER')
            self.assertEqual(tab.stats_label.text(), summary)
            self.assertEqual(tab.record_table.item(0,0).text(), str(cancelled))
            self.assertFalse(pages.call_args.kwargs['include_summary'])
            self.assertEqual(pages.call_args.kwargs['offset'], 1)
            tab.status_filter.setCurrentText('已出库')
            self.assertIn('共 2 条', tab.page_label.text())
            self.assertEqual(tab._page, 0)
            export_path = self.root/'filtered.xlsx'
            with patch('src.ui.record_tab.search_quotes',
                       side_effect=lambda *a, **kw: search_quotes(*a, **kw, db_path=self.db)), patch(
                    'src.ui.record_tab.export_quotes_to_excel',
                    side_effect=lambda rows: export_quotes_to_excel(rows, export_path)), patch(
                    'src.ui.record_tab.start_background_task',
                    side_effect=lambda owner, key, task, success, fail: bool(task())):
                tab.on_export_records_excel()
            book = load_workbook(export_path)
            self.assertEqual([book.active[f'T{i}'].value for i in (2,3)], ['待核对','实际'])
            book.close()
        book = load_workbook(export_quotes_to_excel(rows,self.root/'mixed.xlsx'))
        sheet = book.active
        self.assertEqual([sheet[f'T{i}'].value for i in range(2,6)], ['实际','预计','不适用','待核对'])
        self.assertEqual([sheet[f'M{i}'].value for i in range(2,8)], [1500,600,None,None,1500,600])
        book.close()
        tab.close()

    def test_shipment_age(self):
        from PyQt6.QtWidgets import QApplication
        from src.ui.record_tab import RecordTab
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        app = QApplication.instance() or QApplication([])
        tab = RecordTab(None)
        batch = self.batch(400000)
        quote = OrderService(self.db).create_quote(batch_id=batch, customer_id=self.customer,
            quote_date='2026-10-01', quote_price_cents=500000, quote_quantity=1)
        shipped = date(2026, 10, 20)
        self.stock.ship_quote(quote, shipped_date=shipped.isoformat())
        for days in (0, 7, 8):
            today = shipped + timedelta(days=days)
            with patch('src.ui.record_tab.date', wraps=date) as clock, patch(
                'src.ui.record_tab.quote_page', side_effect=lambda *args, **kw:
                    quote_page('', '', '', None, db_path=self.db, **kw)):
                clock.today.return_value = today
                tab.refresh_records()
                color = tab.record_table.item(0,1).foreground().color().name()
                self.assertEqual(color == '#d32f2f', days > 7)
            reminders = list_stale_quotes('已出库',(today-timedelta(days=7)).isoformat(),
                                          today.isoformat(),self.db)
            self.assertEqual([r['days_ago'] for r in reminders], [8] if days == 8 else [])
        tab.close()

    def test_readonly_special_path(self):
        path = self.root/'业务 #1 %23'/'db.sqlite'
        migrate_database(path)
        self.assertEqual(search_quotes(db_path=path), [])
        conn = connect(path, read_only=True)
        try:
            with self.assertRaises(sqlite3.OperationalError):
                conn.execute("INSERT INTO products(series) VALUES ('readonly')")
        finally:
            conn.close()

    def check_restore(self, path, expected):
        target = self.root/'restored.db'
        restore_database(path,target,backup_format='json')
        self.assertTrue(reconcile_database(target).is_clean)
        self.assertEqual(export_backup_data(target),expected)

    def test_failure_after_restore_copy_recovers_original_business_data(self):
        self.shipment()
        snapshot = export_backup_data(self.db)
        sources = {"sqlite": create_backup(self.db).path,
                   "json": export_all_to_json(self.root / "shipment.json", self.db)}
        self.batch(10000)
        before = export_backup_data(self.db)
        self.assertNotEqual(snapshot, before)
        check = database_service._require_clean_database

        def fail_on_target(path):
            if path == self.db:
                self.assertEqual(export_backup_data(path), snapshot)
                raise ValueError("simulated post-copy failure")
            return check(path)

        for fmt, source in sources.items():
            with self.subTest(fmt=fmt), patch.object(database_service, "_require_clean_database", fail_on_target):
                with self.assertRaisesRegex(DatabaseRestoreError, "simulated post-copy failure") as error:
                    restore_database(source, self.db, backup_format=fmt)
                self.assertNotIsInstance(error.exception, database_service.RestoreRollbackError)
                safety = error.exception.safety_backup
                self.assertEqual(file_sha256(safety.path), safety.sha256)
                self.assertEqual(export_backup_data(safety.path), before)
                self.assertEqual(export_backup_data(self.db), before)
                self.assertTrue(reconcile_database(self.db).is_clean)

    def test_default_json_names_do_not_replace_prior_or_concurrent_snapshots(self):
        desktop = self.root / "Desktop"
        desktop.mkdir()
        with patch("src.utils.json_export.os.path.expanduser", return_value=str(self.root)), \
                patch("src.utils.json_export.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 12, 25, 8, 30)
            before = export_backup_data(self.db)
            first = Path(export_all_to_json(db_path=self.db))
            content = first.read_bytes()
            self.batch(400000)
            after = export_backup_data(self.db)
            with ThreadPoolExecutor(4) as pool:
                others = list(pool.map(lambda _: Path(export_all_to_json(db_path=self.db)), range(4)))
        self.assertEqual(len({first, *others}), 5)
        self.assertEqual(set(desktop.iterdir()), {first, *others})
        self.assertEqual(first.read_bytes(), content)
        self.check_restore(first, before)
        for path in others:
            self.assertEqual(read_json_backup(path)["data"], after)
        self.check_restore(others[0], after)

    def test_default_json_publish_failure_keeps_old_file_and_cleans_temporary(self):
        desktop = self.root / "Desktop"
        desktop.mkdir()
        with patch("src.utils.json_export.os.path.expanduser", return_value=str(self.root)), \
                patch("src.utils.json_export.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 12, 25, 8, 30)
            first = Path(export_all_to_json(db_path=self.db))
            content = first.read_bytes()
            publish = "pathlib.Path.rename" if os.name == "nt" else "os.link"
            with patch(publish, side_effect=PermissionError("不可写")), self.assertRaises(PermissionError):
                export_all_to_json(db_path=self.db)
        self.assertEqual(list(desktop.iterdir()), [first])
        self.assertEqual(first.read_bytes(), content)

    def test_snapshot_during_purchase(self):
        baseline = export_backup_data(self.db)
        paused, resume = Event(), Event()
        def reader(*args, **kwargs):
            conn = connect(*args, **kwargs)
            def pause(sql):
                if 'FROM "suppliers"' in sql:
                    paused.set()
                    resume.wait(15)
            conn.set_trace_callback(pause)
            return conn
        output = self.root/'backup.json'
        with ThreadPoolExecutor(1) as pool, patch('src.models.queries.connect', reader):
            export = pool.submit(export_all_to_json,output,self.db)
            try:
                self.assertTrue(paused.wait(5))
                product = ProductService(self.db).create(series='新机型')
                self.batch(400000,product)
            finally:
                resume.set()
            export.result(timeout=10)
        self.check_restore(output,baseline)
        export_all_to_json(output,self.db)
        self.check_restore(output,export_backup_data(self.db))

    def test_retry_after_read_or_write_failure(self):
        output = self.root/'backup.json'
        export_all_to_json(output,self.db)
        original = output.read_bytes()
        def failing_reader(*args, **kwargs):
            conn = connect(*args, **kwargs)
            conn.set_authorizer(lambda op, *args: sqlite3.SQLITE_DENY
                if op == sqlite3.SQLITE_READ else sqlite3.SQLITE_OK)
            return conn
        for failure in (patch('src.models.queries.connect', failing_reader),
                        patch('src.utils.json_export.json.dump', side_effect=OSError)):
            with failure, self.assertRaises((sqlite3.DatabaseError,OSError)):
                export_all_to_json(output,self.db)
            self.assertEqual(output.read_bytes(),original)
            self.assertFalse(list(self.root.glob('*.tmp')))
        self.batch(400000)
        export_all_to_json(output,self.db)
        self.check_restore(output,export_backup_data(self.db))
