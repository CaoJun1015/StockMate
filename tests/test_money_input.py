from decimal import Decimal
from unittest import TestCase

from PyQt6.QtTest import QSignalSpy
from PyQt6.QtWidgets import QApplication, QLineEdit, QVBoxLayout, QWidget

from src.services.exceptions import ValidationError
from src.ui.inputs import MoneyEdit
from src.ui.payment_flow import parse_amount
from src.utils.money import format_yuan


class MoneyInputTests(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_whole_yuan_half_up_without_float_or_negative_zero(self):
        for cents, display in (
            (None, "¥0"), (0, "¥0"), (1, "¥0"), (49, "¥0"), (50, "¥1"),
            (369900, "¥3,699"), (369949, "¥3,699"), (369950, "¥3,700"),
            (369999, "¥3,700"), (-49, "¥0"), (-50, "¥-1"), (-150, "¥-2"),
            (-250, "¥-3"), (9007199254741049, "¥90,071,992,547,410"),
            (9007199254741050, "¥90,071,992,547,411"),
        ):
            with self.subTest(cents=cents):
                self.assertEqual(format_yuan(cents), display)

    def test_focus_only_changes_the_display_and_never_rewrites_a_draft(self):
        form = QWidget()
        self.addCleanup(form.close)
        layout = QVBoxLayout(form)
        amount, other = MoneyEdit(), QLineEdit()
        layout.addWidget(amount)
        layout.addWidget(other)
        form.show()
        amount.setText("3,699.50")
        changed = QSignalSpy(amount.textChanged)
        for field, display in ((other, "¥3,700"), (amount, "3,699.50"), (other, "¥3,700")):
            field.setFocus()
            self.app.processEvents()
            self.assertEqual(amount.amount_display_text(), display)
            self.assertEqual(amount.value(), Decimal("3699.50"))
            self.assertEqual(parse_amount(amount.text()), 369950)
        self.assertEqual(len(changed), 0)
        amount.setText("3699.00")
        self.assertEqual(amount.amount_display_text(), "¥3,699")
        amount.setText("3699.501")
        self.assertEqual(amount.amount_display_text(), "3699.501")

    def test_two_forms_share_exact_grouping(self):
        field = MoneyEdit()
        for raw, expected in [(" 2,500.09 ", 250009), ("999,999,999.99", 99999999999), ("2500", 250000)]:
            field.setText(raw)
            self.assertEqual(field.value() * 100, expected)
            self.assertEqual(parse_amount(raw), expected)
            self.assertEqual(field.text(), raw)
        signed = MoneyEdit(allow_negative=True)
        signed.setText("-1,000.20")
        self.assertEqual(signed.value(), Decimal("-1000.20"))

    def test_invalid_input_stays_visible_and_never_becomes_an_amount(self):
        field = MoneyEdit()
        for raw in ["1,23", "1,2,500", "1,,000", "2,500.009", "1,000,000,000",
                    "1000,000", "1 000", "1，000", "2,500.", "-2,500", "+2,500", "1e3"]:
            field.setText(raw)
            with self.assertRaises(ValueError):
                field.value()
            with self.assertRaises(ValidationError):
                parse_amount(raw)
            self.assertEqual(field.text(), raw)
