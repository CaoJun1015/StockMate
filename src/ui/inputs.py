"""Shared decimal and keyboard behavior for business forms."""
import re
from decimal import Decimal

from PyQt6.QtCore import QEvent, QObject, Qt, QTimer
from PyQt6.QtGui import QPalette
from PyQt6.QtWidgets import (
    QAbstractSpinBox, QComboBox, QLineEdit, QMessageBox, QPushButton,
    QStyle, QStyleOptionFrame, QStylePainter,
)

from src.utils.money import format_yuan, yuan_to_cents


def parse_money_text(text, *, allow_negative=False):
    """Accept a plain amount or complete groups of three, without rounding."""
    raw = text.strip()
    number = r"(?:[0-9]{1,9}|[0-9]{1,3}(?:,[0-9]{3}){1,2})(?:\.[0-9]{1,2})?"
    if not re.fullmatch(("-?" if allow_negative else "") + number, raw):
        raise ValueError("金额整数最多 9 位，小数最多 2 位。可输入 2500 或 2,500，请核对分组和正负号。")
    return Decimal(raw.replace(",", ""))


class MoneyEdit(QLineEdit):
    def __init__(self, *, allow_negative=False):
        super().__init__("0")
        self.allow_negative = allow_negative
        self.setPlaceholderText("金额（元）")
        self.setToolTip("金额以元为单位，例如 2500 或 2,500")

    def setValue(self, value):
        self.setText(str(value))

    def value(self):
        return parse_money_text(self.text(), allow_negative=self.allow_negative)

    def amount_display_text(self):
        # Never replace the actual editor text. It is also used in draft and retry checks.
        raw = self.text()
        if self.hasFocus() or "." not in raw:
            return raw
        try:
            return format_yuan(yuan_to_cents(self.value(), strict=True))
        except ValueError:
            return raw

    def paintEvent(self, event):
        display = self.amount_display_text()
        if display == self.text():
            return super().paintEvent(event)
        option = QStyleOptionFrame()
        self.initStyleOption(option)
        painter = QStylePainter(self)
        painter.drawPrimitive(QStyle.PrimitiveElement.PE_PanelLineEdit, option)
        rect = self.style().subElementRect(QStyle.SubElement.SE_LineEditContents, option, self)
        painter.drawItemText(rect.adjusted(2, 0, -2, 0), self.alignment(), option.palette,
                             self.isEnabled(), display, QPalette.ColorRole.Text)

    def check(self, *, positive=False):
        try:
            value = self.value()
            if positive and value <= 0:
                raise ValueError("请输入大于零的金额。")
            return True
        except ValueError as exc:
            QMessageBox.warning(self, "请核对金额", str(exc))
            self.setFocus()
            self.selectAll()
            return False

    def focusInEvent(self, event):
        super().focusInEvent(event)
        QTimer.singleShot(0, self.selectAll)


def parse_tax_rate(combo):
    """An editable combo can retain the previous item's data after typing."""
    text = combo.currentText().strip().replace("％", "%")
    if text in ("", "无"):
        return None
    number = text.removesuffix("%").strip()
    if not re.fullmatch(r"(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)", number):
        raise ValueError("请填写税率（如 6.5%），或选择“无”。")
    rate = Decimal(number)
    # Preserve unmarked fractional rates (0.065) and whole percentages (6.5).
    if text.endswith("%") or rate > 1:
        rate /= 100
    if rate > 1 or (rate and not float(rate)):
        raise ValueError("请填写 0% 至 100% 之间的有效税率。")
    return float(rate)


class TaxRateCombo(QComboBox):
    def __init__(self):
        super().__init__()
        self.setEditable(True)
        self.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.setCompleter(None)
        self.addItem("无", None)
        self.addItem("8%", 0.08)
        self.addItem("13%", 0.13)
        self.setMinimumContentsLength(7)
        self._automatic = False
        self.currentTextChanged.connect(self._mark_manual)
        self.setToolTip("建议带 % 输入，如 1%、6.5%。不带 % 时，0 到 1 按比例解析，大于 1 按百分数解析。")

    def _mark_manual(self):
        self._automatic = False

    def set_customer_default(self, rate):
        self.set_rate(rate)
        self._automatic = rate is not None

    def clear_customer_default(self):
        if self._automatic:
            self.set_customer_default(None)

    def set_rate(self, rate):
        if rate is None:
            self.setCurrentIndex(0)
            self.setEditText(self.itemText(0))
            return
        percent = Decimal(str(rate)) * 100
        text = f"{percent.normalize():f}%"
        self.setCurrentIndex(self.findText(text))
        self.setEditText(text)

    def check(self):
        try:
            parse_tax_rate(self)
            return True
        except ValueError as exc:
            QMessageBox.warning(self, "请核对税率", str(exc))
            self.setFocus()
            self.lineEdit().selectAll()
            return False


class _InputGuard(QObject):
    def eventFilter(self, obj, event):
        if event.type() == QEvent.Type.Wheel and isinstance(obj, (QComboBox, QAbstractSpinBox)):
            event.ignore()
            return True
        if event.type() == QEvent.Type.KeyPress and event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if obj.property("scanner"):
                obj.returnPressed.emit()
                return True
        return False


def guard_inputs(form, *scanners):
    guard = _InputGuard(form)
    for obj in form.findChildren((QComboBox, QAbstractSpinBox)):
        obj.installEventFilter(guard)
    for button in form.findChildren(QPushButton):
        button.setAutoDefault(False)
        button.setDefault(False)
    for obj in scanners:
        obj.setProperty("scanner", True)
        obj.installEventFilter(guard)


def fill_customers(combo, customers):
    """Keep typed text or stable ID across refreshes without changing the tax selection."""
    from collections import Counter
    names = Counter(row["name"] for row in customers)
    pid, name = selected_customer(combo)
    previous = combo.blockSignals(True)
    try:
        combo.clear()
        for row in customers:
            label = row["name"]
            if names[label] > 1:
                label += f" [ID:{row['id']}]"
            combo.addItem(label, row["id"])
            combo.setItemData(combo.count()-1, row["name"], Qt.ItemDataRole.UserRole + 1)
        combo.setCurrentIndex(combo.findData(pid) if pid is not None else -1)
        if pid is None:
            combo.setEditText(name)
    finally:
        combo.blockSignals(previous)


def selected_customer(combo):
    index = combo.currentIndex()
    name = combo.currentText().strip()
    if index >= 0 and name == combo.itemText(index):
        return combo.currentData(), combo.itemData(index, Qt.ItemDataRole.UserRole + 1) or name
    return None, name
