from decimal import Decimal
from unittest import TestCase

from PyQt6.QtWidgets import QApplication

from src.services.exceptions import ValidationError
from src.ui.inputs import MoneyEdit
from src.ui.payment_flow import parse_amount


class MoneyInputTests(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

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
