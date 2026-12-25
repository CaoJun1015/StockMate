"""Quote tax input, persistence and display, using disposable business records."""
from unittest.mock import patch

from test_maintenance_185 import Sample
from openpyxl import load_workbook
from PyQt6.QtCore import Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QMessageBox

from src.models.queries import get_customer, get_quote_detail, search_quotes
from src.services.party_service import CustomerService
from src.ui.dialogs import CustomerDialog, QuoteEditDialog
from src.ui.inputs import parse_tax_rate
from src.ui.quote_panel import QuotePanel
from src.utils.excel_export import export_quotes_to_excel
from src.utils.quote_profit import quote_profit


class QuoteTaxTests(Sample):
    def panel(self):
        self.batch()
        panel = QuotePanel()
        self.addCleanup(panel.close)
        panel.load_product(self.product, "样机", "", "", "", "", "", "")
        panel.batch_table.selectRow(0)
        panel.quote_price_spin.setText("300.01")
        panel.customer_combo.setCurrentIndex(panel.customer_combo.findData(self.customer))
        panel.quote_tax_check.setChecked(True)
        panel.show()
        self.app.processEvents()
        return panel

    def test_edit_preset_save_reopen_and_export(self):
        panel = self.panel()
        before = self.state()
        for index in (0, 1, 2):
            with self.subTest(index=index):
                panel.tax_combo.setCurrentIndex(index)
                edit = panel.tax_combo.lineEdit()
                edit.setFocus()
                edit.selectAll()
                QTest.keyClicks(edit, "6.5%")
                QTest.mouseClick(panel.save_btn, Qt.MouseButton.LeftButton)
                self.app.processEvents()
                self.assertEqual(panel.tax_combo.currentText(), "6.5%")
                quotes = self.state()["quotes"]
                self.assertEqual(len(quotes), index + 1)
                quote = get_quote_detail(quotes[-1]["id"], self.db)
                self.assertEqual(quote["tax_rate"], 0.065)
                self.assertEqual(quote_profit(quote), ("预计", 18170))
                dialog = QuoteEditDialog(quote=quote)
                self.assertEqual(dialog.tax_combo.currentText(), "6.5%")
                self.assertEqual(dialog.get_data()["tax_rate"], 0.065)
                dialog.tax_combo.setCurrentIndex(2)
                dialog.tax_combo.setEditText("1%")
                dialog._validate_and_accept()
                self.assertTrue(dialog.result())
                self.assertEqual(dialog.get_data()["tax_rate"], 0.01)
                panel.new_like_btn.click()
        after = self.state()
        for table in ("batches", "inventory_movements", "ledger_entries", "ledger_lines"):
            self.assertEqual(before[table], after[table])
        rows = search_quotes(db_path=self.db)
        book = load_workbook(export_quotes_to_excel(rows, self.root / "quotes.xlsx"))
        self.addCleanup(book.close)
        for i in range(2, 5):
            self.assertEqual(book.active[f"M{i}"].value, 181.70)
            self.assertEqual(book.active[f"T{i}"].value, "预计")

    def test_customer_default_switch_and_refresh(self):
        dialog = CustomerDialog()
        dialog.name_edit.setText("有税率的客户")
        dialog.tax_combo.setCurrentIndex(1)
        dialog.tax_combo.setEditText("6.5%")
        dialog.accept()
        number = CustomerService(self.db).create(**dialog.get_data())
        customer = get_customer(number, self.db)
        self.assertEqual(customer["default_tax_rate"], 0.065)
        reopened = CustomerDialog(customer=customer)
        self.assertEqual(reopened.tax_combo.currentText(), "6.5%")
        self.assertEqual(reopened.get_data()["default_tax_rate"], 0.065)
        new = QuoteEditDialog(customer_id=number)
        self.assertEqual(new.get_data()["tax_rate"], 0.065)
        panel = self.panel()
        panel.customer_combo.setCurrentIndex(panel.customer_combo.findData(number))
        self.assertEqual(panel.tax_combo.currentText(), "6.5%")
        panel.tax_combo.setEditText("1%")
        panel.refresh()
        panel.save_btn.click()
        quote, = self.state()["quotes"]
        self.assertEqual(quote["tax_rate"], 0.01)
        saved = QuoteEditDialog(quote=quote)
        self.assertEqual(saved.tax_combo.currentText(), "1%")
        panel.customer_combo.setCurrentIndex(panel.customer_combo.findData(self.customer))
        self.assertIsNone(parse_tax_rate(panel.tax_combo))

    def test_percent_sign_and_unmarked_legacy_inputs(self):
        combo = self.panel().tax_combo
        for text, expected in [("1%", .01), ("0.5％", .005), ("0%", 0), ("100%", 1),
                               (" 6.25 % ", .0625), ("6.5", .065), ("0.065", .065),
                               ("8%", .08), ("13%", .13), ("无", None), ("", None)]:
            with self.subTest(text=text):
                combo.setCurrentIndex(2)
                combo.setEditText(text)
                self.assertEqual(parse_tax_rate(combo), expected)
                combo.set_rate(expected)
                self.assertEqual(parse_tax_rate(combo), expected)

    def test_invalid_input_never_saves_or_discards_the_form(self):
        panel = self.panel()
        customer = CustomerDialog()
        edit = QuoteEditDialog()
        with patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.Ok):
            for text in ("1%%", "abc", "NaN", "-3%", "101%"):
                for form in (panel, customer, edit):
                    form.tax_combo.setEditText(text)
                panel.save_btn.click()
                customer.accept()
                edit._validate_and_accept()
                self.assertFalse(customer.result())
                self.assertFalse(edit.result())
                self.assertEqual(panel.tax_combo.currentText(), text)
                self.assertTrue(panel.save_btn.isEnabled())
        self.assertFalse(self.state()["quotes"])
        panel.tax_combo.setEditText("1%")
        panel.save_btn.click()
        self.assertEqual(self.state()["quotes"][0]["tax_rate"], .01)
