"""Shared decimal and keyboard behavior for business forms."""
import re
from decimal import Decimal

from PyQt6.QtCore import QEvent, QObject, Qt, QTimer
from PyQt6.QtWidgets import QAbstractSpinBox, QComboBox, QLineEdit, QMessageBox, QPushButton


class MoneyEdit(QLineEdit):
    def __init__(self, *, allow_negative=False):
        super().__init__("0")
        self.allow_negative = allow_negative
        self.setPlaceholderText("金额（元）")
        self.setToolTip("以元为单位，最多两位小数")

    def setValue(self, value):
        self.setText(str(value))

    def value(self):
        raw = self.text().strip()
        pattern = r"[0-9]{1,9}(?:\.[0-9]{1,2})?"
        if not re.fullmatch(("-?" if self.allow_negative else "") + pattern, raw):
            raise ValueError("金额整数部分最多 9 位，小数最多 2 位，请核对正负号。")
        return Decimal(raw)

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
