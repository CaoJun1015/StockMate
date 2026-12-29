"""Desktop consistency with two unrelated customers and suppliers in disposable databases."""
from datetime import date
import os
from unittest.mock import patch

from PyQt6.QtCore import QEvent, QPoint, QSettings, Qt
from PyQt6.QtGui import QContextMenuEvent
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QMenu, QMessageBox, QPushButton

from src.models import finance_queries
from src.models.queries import export_backup_data
from src.models.search_queries import Hit
from src.services.party_service import CustomerService
from src.services.product_service import ProductService
from src.services.reconciliation_service import ReconciliationService
from src.ui.daily_flow import DailyFlow
from src.ui.payment_flow import PaymentDialog
from src.ui.search import SearchWindow
from src.ui.tables import key_at
from src.utils.money import format_yuan
from test_pending_regressions import _Base


class LinkedViews(_Base):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        from src.main import MainWindow
        self.day = date.today().isoformat()
        super().setUp()
        self.enterContext(patch.dict(os.environ, DIAOHUO_DATA_DIR=str(self.root)))
        self.enterContext(patch("src.models.connection.get_database_path", return_value=self.db))
        self.enterContext(patch("src.main.get_database_path", return_value=self.db))
        settings = QSettings(str(self.root / "settings.ini"), QSettings.Format.IniFormat)
        for module in ("tables", "finance_dialogs"):
            self.enterContext(patch(f"src.ui.{module}.QSettings", return_value=settings))
        self.other = CustomerService(self.db).create(name="客户", phone="123456")
        self.supplier = self.parties.create(name="供应商")
        self.other_supplier = self.parties.create(name="供应商", phone="123456")
        self.product2 = ProductService(self.db).create(series="不同机型")
        self.batches, self.quotes = [], []
        for pid, sid, cid, cost, price in (
            (self.product, self.supplier, self.customer, 80000, 100000),
            (self.product2, self.other_supplier, self.other, 35000, 50000),
        ):
            bid = self.stock.receive_batch(product_id=pid, quantity=2, purchase_price_cents=cost,
                                           supplier_id=sid, date=self.day)
            qid = self.order.create_quote(batch_id=bid, customer_id=cid, quote_quantity=1,
                                          quote_price_cents=price, quote_date=self.day)
            self.stock.ship_quote(qid, shipped_date=self.day)
            self.batches.append(bid)
            self.quotes.append(qid)
        self.w = MainWindow(startup_message="隔离验证")
        self.w.resize(1450, 900)
        self.w.show()
        self.app.processEvents()
        self.addCleanup(self.dispose, self.w)

    def dispose(self, widget):
        widget.deleteLater()
        self.app.sendPostedEvents(widget, QEvent.Type.DeferredDelete)

    def row(self, table, key):
        return next(i for i in range(table.rowCount()) if str(key_at(table, i)) == str(key))

    def click(self, table, key, right=False):
        row = self.row(table, key)
        point = table.visualItemRect(table.item(row, 1)).center()
        button = Qt.MouseButton.RightButton if right else Qt.MouseButton.LeftButton
        QTest.mouseClick(table.viewport(), button, pos=point)
        if right:
            with patch.object(QMenu, "exec", return_value=None) as menu:
                QApplication.sendEvent(table.viewport(), QContextMenuEvent(
                    QContextMenuEvent.Reason.Mouse, point, table.viewport().mapToGlobal(point)))
                self.assertTrue(menu.called)
        self.app.processEvents()

    def header(self, table, key):
        row = self.row(table, key)
        head = table.verticalHeader()
        point = QPoint(head.width() // 2, head.sectionViewportPosition(row) + head.sectionSize(row) // 2)
        QTest.mouseClick(head.viewport(), Qt.MouseButton.LeftButton, pos=point)
        self.app.processEvents()

    def arrow(self, table):
        QTest.keyClick(table, Qt.Key.Key_Up if table.currentRow() else Qt.Key.Key_Down)
        self.app.processEvents()

    def party_tables(self):
        for index, kind, ids, amounts in (
            (1, "customer", self.quotes, ["¥1,000", "¥500"]),
            (2, "supplier", self.batches, ["¥1,600", "¥700"]),
        ):
            self.w.tabs.setCurrentIndex(index)
            tab = getattr(self.w, kind + "_tab")
            yield tab, getattr(tab, kind + "_table"), getattr(tab, kind + "_stats_label"), \
                getattr(tab, kind + "_history_table"), ids, amounts

    def test_same_name_header_menu_arrows_sort_clear_and_reload(self):
        before = export_backup_data(self.db)
        for tab, table, label, history, ids, amounts in self.party_tables():
            def check(key):
                self.assertEqual(key_at(table), str(key))
                self.assertIn(f"#{key}", label.text())
                self.assertIn(amounts[key-1], label.text())
                self.assertEqual(history.rowCount(), 1)
                self.assertEqual(key_at(history, 0), ids[key-1])
            self.click(table, 1)
            check(1)
            self.header(table, 2)
            check(2)
            self.click(table, 1, right=True)
            check(1)
            self.arrow(table)
            check(2)
            table.browse.clicked(4)
            tab.refresh_button.click()
            check(2)
            table.clearSelection()
            self.assertIsNone(key_at(table))
            self.assertEqual(history.rowCount(), 0)
            self.assertNotIn("¥", label.text())
            self.click(table, 1)
            search = getattr(tab, tab.history.kind + "_search")
            search.setText("123456")
            tab.refresh_button.click()
            self.assertEqual(table.rowCount(), 1)
            self.assertEqual(history.rowCount(), 0)
            self.click(table, 2)
            check(2)
        self.assertEqual(before, export_backup_data(self.db))

    def test_failed_lookup_drops_previous_party_and_refresh_retries(self):
        for tab, table, label, history, ids, amounts in self.party_tables():
            self.click(table, 1)
            with patch("src.ui.party_history.party_history_snapshot", side_effect=OSError):
                self.arrow(table)
                self.assertIn("读取失败", label.text())
                self.assertNotIn(amounts[0], label.text())
                self.assertFalse(history.rowCount())
            tab.refresh_button.click()
            self.assertIn(amounts[1], label.text())
            self.assertEqual(key_at(history, 0), ids[1])
            table.setFocus()
            QTest.keyClick(table, Qt.Key.Key_F5)
            self.assertEqual(key_at(history, 0), ids[1])

    def finance(self):
        self.w.tabs.setCurrentIndex(4)
        f = self.w.finance_tab
        f.section_tabs.setCurrentIndex(2)
        return f

    def balances(self, f, funds, ar, ap):
        self.assertTrue(f.refresh_error.isHidden())
        self.assertEqual(f.accounts_table.item(0, 1).sort_value, funds)
        self.assertEqual(f.receivable_table.item(self.row(f.receivable_table, 1), 3).sort_value, ar)
        self.assertEqual(f.payable_table.item(self.row(f.payable_table, 1), 3).sort_value, ap)
        self.assertEqual(f.dashboard_cards["funds"].text(), format_yuan(funds))
        self.assertTrue(all(b.isEnabled() for b in f._requires_data))

    def unavailable(self, f):
        self.assertTrue(f.refresh_error.isVisible())
        for table in (f.accounts_table, f.daily_table, f.receivable_table,
                      f.payable_table, f.profit_table, f.audit_table):
            self.assertEqual(table.rowCount(), 0)
        for table in (f.receivable_table, f.payable_table):
            for button in table.viewport().findChildren(QPushButton):
                self.assertTrue(button.isHidden())
                self.assertFalse(button.isEnabled())
        self.assertFalse(f.profit_summary.text())
        self.assertFalse(any(b.isEnabled() for b in f._requires_data))
        self.assertEqual({l.text() for l in f.dashboard_cards.values()}, {"—"})

    def receive(self):
        self.payments.receive_customer_payment(self.customer, 60001, self.day, account_id=self.account)

    def test_single_snapshot_when_payment_commits_during_refresh(self):
        f = self.finance()
        original = finance_queries.list_financial_accounts

        def interleave(**kwargs):
            self.receive()
            return original(**kwargs)

        with patch.object(finance_queries, "list_financial_accounts", side_effect=interleave):
            f.refresh_receivable_btn.click()
        self.balances(f, 10000000, 100000, 160000)
        before = export_backup_data(self.db)
        f.refresh_receivable_btn.click()
        self.balances(f, 10060001, 39999, 160000)
        self.assertEqual(before, export_backup_data(self.db))

    def test_interrupted_read_or_render_clears_all_views_then_retry(self):
        f = self.finance()
        self.receive()
        self.payments.record_supplier_payment(self.supplier, 14880, self.day, account_id=self.account)
        before = export_backup_data(self.db)
        f.audit_keyword.setText("客户")
        for owner, method in ((finance_queries, "list_financial_accounts"),
                              (finance_queries, "list_counterparty_balances"), (f, "_show_profit")):
            with patch.object(owner, method, side_effect=OSError):
                f.refresh_receivable_btn.click()
                self.unavailable(f)
            f.refresh_receivable_btn.click()
            self.balances(f, 10045121, 39999, 145120)
            self.assertEqual(f.audit_keyword.text(), "客户")
        self.assertEqual(before, export_backup_data(self.db))

    def test_saved_payment_close_then_refresh_never_posts_again(self):
        f = self.finance()

        def submit(dialog):
            dialog.amount.setText("600.01")
            self.assertFalse(hasattr(dialog, "account"))
            dialog.check.click()
            dialog.submit.click()
            return dialog.result()

        with patch.object(PaymentDialog, "exec", submit), patch("src.ui.payment_flow.show_receipt"), \
                patch.object(finance_queries, "list_counterparty_balances", side_effect=OSError), \
                patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.Close) as msg:
            f.receivable_table.cellWidget(self.row(f.receivable_table, self.customer), 8).click()
            self.assertEqual(msg.call_args.args[1], "记录已保存")
        self.unavailable(f)
        f.refresh_error.click()
        self.balances(f, 10000000, 39999, 160000)
        self.assertEqual(f.dashboard_cards["cash_change"].text(), format_yuan(60001))
        self.assertEqual(self._count("payments"), 1)
        self.assertTrue(ReconciliationService(self.db).run().is_clean)


    def test_batch_prices_sort_on_cents_even_after_layout_reset_and_refresh(self):
        batch_ids = []
        for cost in (370049, 369950):
            batch_ids.append(self.stock.receive_batch(product_id=self.product, quantity=1,
                purchase_price_cents=cost, supplier_id=self.supplier, date=self.day))
        before = export_backup_data(self.db)
        self.click(self.w.product_tab.product_table, self.product)
        panel = self.w.quote_panel
        table = panel.batch_table
        self.click(table, batch_ids[0])
        for _ in range(2):
            table.browse.clicked(0)
            panel.refresh_batch_btn.click()
            self.assertEqual([table.item(i, 0).text() for i in range(3)], ["¥800", "¥3,700", "¥3,700"])
            self.assertEqual([table.item(i, 0).sort_value for i in range(3)], [80000, 369950, 370049])
            self.assertEqual([key_at(table, i) for i in range(3)], [self.batches[0], *reversed(batch_ids)])
            self.assertEqual(key_at(table), batch_ids[0])
            table.browse.reset()
            table.browse.clicked(0)
            self.assertEqual([table.item(i, 0).sort_value for i in range(3)], [80000, 369950, 370049])
            table.browse.reset()
            self.click(table, batch_ids[0])
        self.assertEqual(before, export_backup_data(self.db))

    def saved_quote(self):
        self.click(self.w.product_tab.product_table, self.product)
        panel = self.w.quote_panel
        self.click(panel.batch_table, self.batches[0])
        panel.customer_combo.setCurrentIndex(panel.customer_combo.findData(self.customer))
        panel.quote_price_spin.setText("3899.99")
        panel.save_btn.click()
        self.assertFalse(panel.has_unsaved_quote())
        return panel, panel._saved_quote[1]

    def test_edited_price_and_same_name_customer_refresh_and_recopy_without_resaving(self):
        panel, number = self.saved_quote()
        self.w.tabs.setCurrentIndex(3)
        self.order.update_quote(number, batch_id=self.batches[0], customer_id=self.other,
            quote_price_cents=369950, quote_quantity=1, quote_date=self.day, remark="价格已调整",
            tax_rate=0.08, quote_tax_inclusive=True)
        before = export_backup_data(self.db)
        self.w.tabs.setCurrentIndex(0)
        for _ in range(2):
            self.assertEqual(panel.quote_price_spin.amount_display_text(), "¥3,700")
            self.assertEqual(panel.quote_price_spin.value() * 100, 369950)
            self.assertEqual(panel.customer_combo.currentData(), self.other)
            self.assertEqual(panel.quote_remark_edit.text(), "价格已调整")
            self.assertTrue(panel.quote_tax_check.isChecked())
            self.assertFalse(panel.has_unsaved_quote())
            panel.refresh_batch_btn.click()
        panel.quote_copy_btn.click()
        self.assertIn("报价: ¥3,700", QApplication.clipboard().text().splitlines())
        self.assertEqual(before, export_backup_data(self.db))

    def test_saved_price_failure_retry_and_draft_protection(self):
        panel, number = self.saved_quote()
        self.order.update_quote(number, batch_id=self.batches[0], customer_id=self.customer,
                                quote_price_cents=369949, quote_quantity=1, quote_date=self.day)
        with patch("src.ui.quote_panel.get_quote_detail", side_effect=OSError):
            panel.refresh_batch_btn.click()
            self.assertTrue(panel.quote_group.isHidden())
            self.assertFalse(panel.quote_copy_btn.isEnabled())
        panel.refresh_batch_btn.click()
        self.assertTrue(panel.quote_group.isVisible())
        self.assertEqual(panel.quote_price_spin.value() * 100, 369949)
        panel.quote_price_spin.setText("3699.48")
        self.assertTrue(panel.has_unsaved_quote())
        panel.refresh_batch_btn.click()
        self.assertEqual(panel.quote_price_spin.text(), "3699.48")
        self.assertTrue(panel.has_unsaved_quote())
        panel.quote_price_spin.setText("3699.49")
        self.order.delete_quote(number, "删除未确认报价")
        panel.refresh_batch_btn.click()
        self.assertIsNone(panel._saved_quote)
        self.assertEqual(panel.quote_price_spin.value(), 0)
        self.assertTrue(panel.ship_btn.isHidden())

    def test_product_switch_draft_and_batch_refresh(self):
        t, panel = self.w.product_tab, self.w.quote_panel
        table = t.product_table
        self.click(table, self.product)
        self.header(table, self.product2)
        self.assertEqual(panel.current_product_id, self.product2)
        self.assertEqual(key_at(panel.batch_table, 0), self.batches[1])
        self.arrow(table)
        self.assertEqual(panel.current_product_id, self.product)
        self.click(panel.batch_table, self.batches[0])
        panel.quote_remark_edit.setText("保留的输入")
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.No):
            for move in (self.click, self.header, lambda widget, _: self.arrow(widget)):
                move(table, self.product2)
                self.assertEqual(key_at(table), str(self.product))
                self.assertEqual({i.row() for i in table.selectedItems()}, {self.row(table, self.product)})
                self.assertEqual(panel.current_product_id, self.product)
                self.assertEqual(key_at(panel.batch_table), self.batches[0])
        self.stock.receive_batch(product_id=self.product, quantity=3, purchase_price_cents=100,
                                 supplier_id=self.supplier, date=self.day)
        with patch("src.ui.product_tab.product_list_snapshot", side_effect=OSError):
            panel.refresh_batch_btn.click()
            self.assertFalse(table.rowCount())
            self.assertFalse(panel.batch_table.rowCount())
            self.assertFalse(panel.add_batch_btn.isEnabled())
            self.assertFalse(panel.save_btn.isEnabled())
        panel.refresh_batch_btn.click()
        self.assertEqual(table.item(self.row(table, self.product), 8).sort_value, 4)
        self.assertEqual(panel.batch_table.rowCount(), 2)
        self.assertEqual(key_at(panel.batch_table), self.batches[0])
        self.assertEqual(panel.quote_remark_edit.text(), "保留的输入")
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
            self.click(table, self.product2)
        self.assertEqual(panel.quote_remark_edit.text(), "")
        self.assertEqual(key_at(panel.batch_table, 0), self.batches[1])

    def test_order_and_daily_ledger_keyboard_header_and_failure(self):
        self.w.tabs.setCurrentIndex(3)
        tab = self.w.record_tab
        table = tab.record_table
        self.click(table, self.quotes[0])
        self.header(table, self.quotes[1])
        self.assertIn(f"#{self.quotes[1]} ", tab.selection_label.text())
        self.arrow(table)
        self.assertIn(f"#{self.quotes[0]} ", tab.selection_label.text())
        with patch("src.ui.record_tab.quote_page", side_effect=OSError):
            tab.refresh_records_btn.click()
            self.assertFalse(table.rowCount())
            self.assertFalse(tab.receive_btn.isEnabled())
            self.assertNotIn("#", tab.selection_label.text())
        tab.refresh_records_btn.click()
        self.assertEqual(table.rowCount(), 2)
        dlg = DailyFlow(self.w, self.db)
        self.addCleanup(self.dispose, dlg)
        dlg.show()
        self.app.processEvents()
        for mouse in (False, True):
            self.assertGreater(dlg.summary.rowCount(), 1)
            if mouse:
                self.click(dlg.summary, key_at(dlg.summary, 1))
            else:
                self.arrow(dlg.summary)
            QTest.qWait(10)
            self.assertTrue(dlg.kind.currentData())
            self.assertEqual({r["kind"] for r in dlg.report.records}, {dlg.kind.currentData()})
            dlg.reset()
        with patch("src.ui.daily_flow.load_range", side_effect=OSError):
            dlg.refresh_here()
        self.assertFalse(dlg.export.isEnabled())
        self.assertFalse(dlg.summary.rowCount())
        self.assertFalse(dlg.table.rowCount())
        dlg.refresh_here()
        self.assertTrue(dlg.table.rowCount())

    def test_search_same_row_reload_and_errors_drop_stale_actions(self):
        s = SearchWindow(self.w, self.db, dispatch=lambda *args: None)
        self.addCleanup(self.dispose, s)
        s.show()
        s.edit.setText("客户")
        s.timer.stop()
        s.items = [Hit("客户", number, "客户") for number in (self.customer, self.other)]
        s.render()
        self.app.processEvents()
        self.assertEqual(s.current.number, self.customer)
        self.arrow(s.results)
        self.assertEqual(s.current.number, self.other)
        self.click(s.results, s.items[0].key)
        self.assertEqual(s.current.number, self.customer)
        self.receive()
        s.render()
        self.assertEqual(s.current.number, self.customer)
        self.assertIn("¥400", s.text.toPlainText())
        with patch("src.ui.search.read_detail", side_effect=OSError):
            self.arrow(s.results)
            self.assertFalse(s.actions)
            self.assertFalse(s.links.rowCount())
            self.assertIn("无法读取详情", s.text.toPlainText())
        with patch("src.ui.search.search", side_effect=OSError):
            s.query()
            for _ in range(200):
                QTest.qWait(10)
                if not s.running and not getattr(self.w, '_background_tasks', {}):
                    break
        self.assertFalse(s.running)
        self.assertIn("查询失败", s.feedback.text())
        self.assertIsNone(s.current)
        self.assertFalse(s.results.rowCount())
        self.assertFalse(s.actions)

    def test_payment_actions_fit_small_window_and_respect_custom_layout(self):
        self.w.resize(1100, 700)
        f = self.finance()
        self.app.processEvents()
        for table in (f.receivable_table, f.payable_table):
            header = table.horizontalHeader()
            self.assertEqual(header.visualIndex(8), 1)
            self.assertEqual(table.horizontalScrollBar().value(), 0)
            for row in range(2):
                self.assertTrue(table.viewport().rect().contains(table.cellWidget(row, 8).geometry()))
            header.moveSection(1, 3)
            f.refresh_receivable_btn.click()
            self.assertEqual(header.visualIndex(8), 3)
            table.browse.reset()
            self.assertEqual(header.visualIndex(8), 1)

    def test_sorted_payment_buttons_and_selection_use_same_id(self):
        f = self.finance()
        before = export_backup_data(self.db)
        with patch("src.ui.finance_tab.run_payment") as run:
            for table, customer in ((f.receivable_table, True), (f.payable_table, False)):
                for _ in range(2):
                    table.browse.clicked(3)
                    f.refresh_receivable_btn.click()
                    for row in range(2):
                        table.setCurrentCell(1 - row, 0)
                        expected = key_at(table, row)
                        button = table.cellWidget(row, 8)
                        QTest.mouseClick(button, Qt.MouseButton.LeftButton)
                        self.assertEqual(run.call_args.kwargs["owner_id"], expected)
                        self.assertEqual(run.call_args.kwargs["customer"], customer)
                        self.assertEqual(key_at(table), expected)
                        run.reset_mock()
                    table.clearSelection()
                    self.assertIsNone(key_at(table))
        self.assertEqual(before, export_backup_data(self.db))

    def test_sn_and_log_failures_do_not_show_previous_query(self):
        from src.ui.dialogs import SNLifecycleDialog, OperationLogDialog
        sn = SNLifecycleDialog(self.w, db_path=self.db)
        self.addCleanup(self.dispose, sn)
        sn.sn_edit.setText("SN0001")
        sn._query()
        self.assertIn("SN0001", sn.status_label.text())
        with patch("src.ui.dialogs.get_sn_lifecycle", side_effect=OSError):
            sn.sn_edit.setText("SN0002")
            sn._query()
            self.assertIn("读取失败", sn.status_label.text())
            self.assertNotIn("SN0001", sn.status_label.text())
            self.assertFalse(sn.event_table.rowCount())
        log = OperationLogDialog(self.w)
        self.addCleanup(self.dispose, log)
        self.assertTrue(log.table.rowCount())
        with patch("src.ui.dialogs.get_operation_logs", side_effect=OSError):
            log.load_logs()
            self.assertFalse(log.table.rowCount())
            self.assertFalse(log.read_error.isHidden())
        log.load_logs()
        self.assertTrue(log.table.rowCount())
        self.assertTrue(log.read_error.isHidden())
