"""New master data must be visible after a successful desktop save."""
import os
from unittest.mock import patch

from PyQt6.QtCore import QEvent, QSettings, QTimer, Qt
from PyQt6.QtWidgets import QApplication, QDialogButtonBox, QMessageBox

from src.models.connection import copy_database
from src.ui.tables import key_at
from test_pending_regressions import _Base


class CreatedRecords(_Base):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        super().setUp()
        from src.main import MainWindow
        self.parties.create(name="上游")
        copy_database(self.db, self.root / "diaohuo.db")
        self.db = self.root / "diaohuo.db"
        self.enterContext(patch.dict(os.environ, {"DIAOHUO_DATA_DIR": str(self.root)}))
        settings = QSettings(str(self.root / "tables.ini"), QSettings.Format.IniFormat)
        self.enterContext(patch("src.ui.tables.QSettings", return_value=settings))
        self.enterContext(patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes))
        self.window = MainWindow()
        self.addCleanup(self.close_window)

    def close_window(self):
        self.window.close()
        self.window.deleteLater()
        self.app.sendPostedEvents(self.window, QEvent.Type.DeferredDelete)

    def create(self, kind, keyword, name):
        tab = getattr(self.window, kind + "_tab")
        table = getattr(tab, kind + "_table")
        table.sortItems(1, Qt.SortOrder.DescendingOrder)
        search = self.window.search_edit if kind == "product" else getattr(tab, kind + "_search")
        search.setText(keyword)

        def fill():
            dlg = self.app.activeModalWidget()
            (dlg.series_edit if kind == "product" else dlg.name_edit).setText(name)
            dlg.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Ok).click()

        QTimer.singleShot(0, fill)
        getattr(tab, "on_add_" + kind)()
        self.assertFalse(tab._search_timer.isActive())
        return table, search.text()

    def test_select_saved_id_after_sort_only_clear_excluding_filter(self):
        for kind, old in (("product", "机型"), ("customer", "客户"), ("supplier", "上游")):
            with self.subTest(kind=kind):
                table, keyword = self.create(kind, old, "一号店")
                self.assertEqual(keyword, "")
                self.assertEqual(key_at(table), "2")
                table, keyword = self.create(kind, "号店", "二号店")
                self.assertEqual(keyword, "号店")
                self.assertEqual(key_at(table), "3")
                self.assertEqual(table.item(table.currentRow(), 1).text(), "二号店")
                self.assertFalse(table.isRowHidden(table.currentRow()))
                if kind == "product":
                    self.assertEqual(self.window.quote_panel.current_product_id, 3)
                else:
                    tab = getattr(self.window, kind + "_tab")
                    self.assertIn("二号店", getattr(tab, kind + "_stats_label").text())

    def test_product_save_preserves_unsaved_quote(self):
        panel = self.window.quote_panel
        self.window.product_tab.product_table.setCurrentCell(0, 1)
        panel.quote_remark_edit.setText("保留报价")
        with patch.object(panel, "allow_discard", side_effect=AssertionError):
            table, keyword = self.create("product", "测试", "其他")
        self.assertEqual(keyword, "")
        self.assertEqual(table.rowCount(), 2)
        self.assertEqual(key_at(table), str(self.product))
        self.assertEqual(panel.current_product_id, self.product)
        self.assertEqual(panel.quote_remark_edit.text(), "保留报价")

    def test_retry_only_reloads_committed_customer(self):
        tab = self.window.customer_tab
        original = tab.refresh_customer_list
        failures = [True]

        def refresh():
            if failures:
                failures.pop()
                raise OSError()
            original()

        with patch.object(tab, "refresh_customer_list", side_effect=refresh), \
                patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.Retry) as warn:
            table, _ = self.create("customer", "", "新建")
            self.assertEqual(key_at(table), "2")
        self.assertEqual(warn.call_args.args[1], "记录已保存")
        self.assertEqual(self._count("customers"), 2)
