"""v1.16 finance-aware dialogs with cent-accurate amount input."""

from __future__ import annotations

import logging
from src import diagnostics
from src.ui.inputs import MoneyEdit, guard_inputs
from src.ui.diagnostic_dialog import error_dialog
from collections import Counter

from src.ui.controls import DraftDialog
from PyQt6.QtCore import QDate, QSettings, Qt
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDateEdit,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from src.models.finance_queries import (
    get_finance_setup_state,
    list_finance_categories,
    list_financial_accounts,
)
from src.models.inventory_repository import normalize_sn_list
from src.models.queries import list_customers, list_products, list_suppliers
from src.services.finance_service import DEFAULT_ACCOUNT_NAMES
from src.services.exceptions import ServiceError
from src.utils.money import format_yuan
from src.utils.shipment_flow import inspect_sns, parse_sn_input


def _restore_last_account(combo: QComboBox) -> None:
    account_id = QSettings(
        "DiaohuoAssistant",
        "DiaohuoAssistant",
    ).value("finance/last_account_id", 0, type=int)
    index = combo.findData(account_id)
    if index >= 0:
        combo.setCurrentIndex(index)


def _remember_account(combo: QComboBox) -> None:
    account_id = combo.currentData()
    if account_id is not None:
        QSettings(
            "DiaohuoAssistant",
            "DiaohuoAssistant",
        ).setValue("finance/last_account_id", account_id)


def _money_spin(*, allow_negative=False):
    return MoneyEdit(allow_negative=allow_negative)


class AmountDialog(DraftDialog):
    def accept(self):
        for field in self.findChildren(MoneyEdit):
            if not field.check(positive=isinstance(self, (ManualEntryDialog, TransferDialog))):
                return
        super().accept()


SUPPLIER_NAME_ROLE = Qt.ItemDataRole.UserRole + 1


class BatchDialog(DraftDialog):
    def __init__(self, parent=None, *, db_path=None, submit=None, product_id=None):
        super().__init__(parent)
        self.db_path = db_path
        self._submit = submit
        self._saving = False
        self._saved = False
        self._selected_supplier = None
        self.setWindowTitle("新增库存批次")
        self.setMinimumWidth(420)
        layout = QFormLayout(self)
        self.product_combo = None
        if product_id is not None:
            self.product_combo = QComboBox()
            for product in list_products(db_path=db_path):
                description = " ".join(product[k] for k in ("series", "cpu", "ram", "storage", "gpu", "screen")
                                       if product[k])
                self.product_combo.addItem(f"#{product['id']}　{description}", product["id"])
            self.product_combo.setCurrentIndex(self.product_combo.findData(product_id))
            self.product_combo.setPlaceholderText("原机型已不可用，请重新选择")
            layout.addRow("入库机型：", self.product_combo)
            self.product_hint = QLabel()
            layout.addRow(self.product_hint)
            self.product_combo.currentIndexChanged.connect(lambda: self.product_hint.setText(
                "已切换入库机型，请核对进价、数量和序列号。"
                if self.product_combo.currentData() != product_id else ""))
        self.price_spin = _money_spin()
        self.price_spin.setValue(0)
        self.quantity_spin = QSpinBox()
        self.quantity_spin.setRange(1, 9999)
        self.date_edit = QDateEdit(QDate.currentDate())
        self.date_edit.setCalendarPopup(True)
        self.supplier_combo = QComboBox()
        self.supplier_combo.setEditable(True)
        for supplier in list_suppliers(db_path=db_path):
            self.supplier_combo.addItem(supplier["name"], supplier["id"])
        self.supplier_combo.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.supplier_combo.setCurrentIndex(-1)
        self.supplier_combo.lineEdit().setPlaceholderText("输入供应商名称或选择…")
        self.supplier_hint = QLabel()
        name_counts = Counter(self.supplier_combo.itemText(i) for i in range(self.supplier_combo.count()))
        for index in range(self.supplier_combo.count()):
            name = self.supplier_combo.itemText(index)
            if name_counts[name] > 1:
                self.supplier_combo.setItemText(index, f"{name} [ID:{self.supplier_combo.itemData(index)}]")
            self.supplier_combo.setItemData(index, name, SUPPLIER_NAME_ROLE)
        self.supplier_combo.currentIndexChanged.connect(self._select_supplier)
        self.supplier_combo.activated.connect(self._select_supplier)
        self.supplier_combo.editTextChanged.connect(self._edit_supplier)
        self.settlement_combo = QComboBox()
        self.settlement_combo.addItem("赊购", "credit")
        self.settlement_combo.addItem("立即付款", "paid")
        self.account_combo = QComboBox()
        self.account_combo.addItem("—", None)
        for account in list_financial_accounts(db_path=db_path):
            self.account_combo.addItem(account["name"], account["id"])
        _restore_last_account(self.account_combo)
        self.remark_edit = QLineEdit()
        self.sn_edit = QLineEdit()
        layout.addRow("采购单价：", self.price_spin)
        layout.addRow("数量：", self.quantity_spin)
        layout.addRow("入库日期：", self.date_edit)
        layout.addRow("供应商：", self.supplier_combo)
        layout.addRow(self.supplier_hint)
        layout.addRow("结算方式：", self.settlement_combo)
        layout.addRow("付款账户：", self.account_combo)
        layout.addRow("备注：", self.remark_edit)
        layout.addRow("序列号：", self.sn_edit)
        self.sn_hint = QLabel()
        self.sn_hint.setWordWrap(True)
        self.sn_hint.setTextFormat(Qt.TextFormat.PlainText)
        layout.addRow(self.sn_hint)
        self.sn_edit.setPlaceholderText("可留空；填写时须录全，扫码回车继续")
        self.sn_edit.returnPressed.connect(self._next_sn)
        self.sn_edit.textChanged.connect(self._check_sns)
        self.quantity_spin.valueChanged.connect(self._check_sns)
        self._check_sns()
        self.settlement_combo.currentIndexChanged.connect(self._sync_account)
        self._sync_account()
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel
        )
        self.buttons = buttons
        buttons.accepted.connect(self._accept)
        buttons.rejected.connect(self.reject)
        layout.addRow(buttons)
        guard_inputs(self, self.sn_edit)
        self.price_spin.setFocus()
        self.setTabOrder(self.price_spin, self.quantity_spin)
        self.setTabOrder(self.quantity_spin, self.date_edit)
        self.setTabOrder(self.date_edit, self.supplier_combo)

    def _next_sn(self):
        if self.sn_edit.text().strip():
            self.sn_edit.end(False)
            self.sn_edit.insert(",")

    def _check_sns(self):
        values, errors, summary = inspect_sns(self.sn_edit.text(), self.quantity_spin.value(), optional=True)
        self.sn_hint.setText("\n".join([summary, *errors[:3]]))
        self.sn_hint.setToolTip("\n".join(errors))
        return not errors

    def _select_supplier(self, index):
        if index < 0:
            self._selected_supplier = None
            return
        name = self.supplier_combo.itemData(index, SUPPLIER_NAME_ROLE)
        self._selected_supplier = (self.supplier_combo.itemData(index), name)
        self.supplier_combo.setEditText(name)
        self._update_supplier_hint()

    def _edit_supplier(self, text):
        if self._selected_supplier and text.strip() != self._selected_supplier[1]:
            diagnostics.emit("supplier.resolved", "rejected", name_matches=False, error_code="SUPPLIER_NAME_ID_MISMATCH")
            self._selected_supplier = None
        self._update_supplier_hint()

    def _update_supplier_hint(self):
        name = self.supplier_combo.currentText().strip()
        if not name and self.settlement_combo.currentData() == "paid":
            self.supplier_hint.setText("不填供应商可现付入库，但此批次将无法办理采购退货。")
            return
        known = any(self.supplier_combo.itemData(i, SUPPLIER_NAME_ROLE) == name
                    for i in range(self.supplier_combo.count()))
        self.supplier_hint.setText("保存时将新增供应商（以提交校验为准）" if name and not known else "")

    def _sync_account(self):
        paid = self.settlement_combo.currentData() == "paid"
        self.account_combo.setEnabled(paid)
        self._update_supplier_hint()

    def _accept(self):
        if not self.price_spin.check():
            return
        if self.product_combo is not None:
            if self.product_combo.currentData() is None:
                QMessageBox.warning(self, "尚未入库", "请先选择有效的入库机型。")
                return
            if not self.price_spin.value():
                QMessageBox.warning(self, "尚未入库", "目前不支持零成本入库，请核对实际采购单价。")
                self.price_spin.setFocus()
                return
        if not self._check_sns():
            self.sn_edit.setFocus()
            return
        if self._saving or self._saved:
            diagnostics.emit("validation.completed", "ignored")
            return
        if diagnostics.action.get()[0] == "receipt" and diagnostics.outcome.get() in ("failed", "rejected"):
            diagnostics.emit("action.completed", diagnostics.outcome.get())
            diagnostics.action.set(("receipt", diagnostics.uuid.uuid4().hex))
            diagnostics.transaction_state.set(None)
            diagnostics.outcome.set(None)
            diagnostics.emit("action.started", "started", page="BatchDialog")
        if (
            self.settlement_combo.currentData() == "paid"
            and self.account_combo.currentData() is None
        ):
            diagnostics.rejection()
            self.account_combo.setFocus()
            QMessageBox.warning(self, "提示", "立即付款必须选择资金账户")
            return
        if (
            self.settlement_combo.currentData() == "credit"
            and not self.supplier_combo.currentText().strip()
        ):
            diagnostics.rejection()
            self.supplier_combo.setFocus()
            QMessageBox.warning(self, "提示", "赊购必须选择供应商")
            return
        diagnostics.emit("validation.completed", "passed")
        self._saving = True
        self.buttons.setEnabled(False)
        save = self.buttons.button(QDialogButtonBox.StandardButton.Ok)
        normal_text = save.text()
        save.setText("处理中…")
        try:
            data = self.get_data()
            if self._submit is not None:
                if self._submit(data) is False:
                    return
        except ServiceError as exc:
            error_dialog(self, "入库失败", str(exc), diagnostics.handled(exc))
            return
        except Exception as exc:
            error_dialog(self, "入库失败", "保存发生异常，请核查入库记录后再操作。输入已保留。", diagnostics.handled(exc))
            return
        finally:
            self._saving = False
            save.setText(normal_text)
            self.buttons.setEnabled(True)
        diagnostics.outcome.set(None)
        self._saved = True
        if self.settlement_combo.currentData() == "paid":
            # Preference failures must not turn an already committed receipt into a retry.
            try:
                _remember_account(self.account_combo)
            except Exception:
                logging.getLogger(__name__).exception("入库成功，但付款账户偏好保存失败")
        self.accept()

    def get_data(self):
        supplier_name = self.supplier_combo.currentText().strip()
        selection = self._selected_supplier
        if not supplier_name or (selection and selection[1] != supplier_name):
            selection = None
        supplier_id = selection[0] if selection else None
        return {
            "product_id": self.product_combo.currentData() if self.product_combo is not None else None,
            "price": self.price_spin.value(),
            "quantity": self.quantity_spin.value(),
            "date": self.date_edit.date().toString("yyyy-MM-dd"),
            "remark": self.remark_edit.text().strip(),
            "supplier_id": supplier_id,
            "supplier_name": supplier_name,
            "selected_supplier_name": selection[1] if selection else None,
            "sn_list": ",".join(parse_sn_input(self.sn_edit.text(), deduplicate=False)),
            "settlement_mode": self.settlement_combo.currentData(),
            "account_id": self.account_combo.currentData(),
        }


class FinanceSetupDialog(AmountDialog):
    def __init__(self, parent=None, *, db_path=None):
        super().__init__(parent)
        self.setWindowTitle("启用经营记账")
        self.resize(620, 480)
        layout = QVBoxLayout(self)
        state = get_finance_setup_state(db_path)
        layout.addWidget(
            QLabel(
                "启用后，入库、出库和收付款将自动记账。\n"
                f"期初应收：{format_yuan(state['opening_receivable_cents'])}；"
                f"期初应付：{format_yuan(state['opening_payable_cents'])}；"
                f"期初库存：{format_yuan(state['opening_inventory_cents'])}"
            )
        )
        form = QFormLayout()
        self.enabled_date = QDateEdit(QDate.currentDate())
        self.enabled_date.setCalendarPopup(True)
        form.addRow("财务启用日：", self.enabled_date)
        layout.addLayout(form)
        self.accounts_table = QTableWidget(len(DEFAULT_ACCOUNT_NAMES), 2)
        self.accounts_table.setHorizontalHeaderLabels(["账户名称", "期初余额"])
        for row, name in enumerate(DEFAULT_ACCOUNT_NAMES):
            self.accounts_table.setItem(row, 0, QTableWidgetItem(name))
            spin = _money_spin(allow_negative=True)
            spin.setValue(0)
            self.accounts_table.setCellWidget(row, 1, spin)
        layout.addWidget(self.accounts_table)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def get_data(self):
        accounts = []
        for row in range(self.accounts_table.rowCount()):
            item = self.accounts_table.item(row, 0)
            name = item.text().strip() if item else ""
            if name:
                accounts.append(
                    {
                        "name": name,
                        "opening_yuan": self.accounts_table.cellWidget(
                            row, 1
                        ).value(),
                    }
                )
        return {
            "enabled_at": self.enabled_date.date().toString("yyyy-MM-dd"),
            "accounts": accounts,
        }


class ManualEntryDialog(AmountDialog):
    def __init__(self, kind: str, parent=None, *, db_path=None):
        super().__init__(parent)
        self.kind = kind
        self.setWindowTitle("记收入" if kind == "income" else "记费用")
        layout = QFormLayout(self)
        self.amount_spin = _money_spin()
        self.account_combo = QComboBox()
        for row in list_financial_accounts(db_path=db_path):
            self.account_combo.addItem(row["name"], row["id"])
        _restore_last_account(self.account_combo)
        self.category_combo = QComboBox()
        for row in list_finance_categories(kind, db_path=db_path):
            self.category_combo.addItem(row["name"], row["id"])
        self.date_edit = QDateEdit(QDate.currentDate())
        self.date_edit.setCalendarPopup(True)
        self.customer_combo = QComboBox()
        self.customer_combo.addItem("—", None)
        for row in list_customers(db_path=db_path):
            self.customer_combo.addItem(row["name"], row["id"])
        self.supplier_combo = QComboBox()
        self.supplier_combo.addItem("—", None)
        for row in list_suppliers(db_path=db_path):
            self.supplier_combo.addItem(row["name"], row["id"])
        self.quote_spin = QSpinBox()
        self.quote_spin.setRange(0, 999_999_999)
        self.quote_spin.setSpecialValueText("—")
        self.remark_edit = QLineEdit()
        layout.addRow("金额：", self.amount_spin)
        layout.addRow("资金账户：", self.account_combo)
        layout.addRow("分类：", self.category_combo)
        layout.addRow("日期：", self.date_edit)
        layout.addRow("关联客户：", self.customer_combo)
        layout.addRow("关联供应商：", self.supplier_combo)
        layout.addRow("关联报价 ID：", self.quote_spin)
        layout.addRow("备注：", self.remark_edit)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addRow(buttons)

    def get_data(self):
        _remember_account(self.account_combo)
        return {
            "amount": self.amount_spin.value(),
            "account_id": self.account_combo.currentData(),
            "category_id": self.category_combo.currentData(),
            "entry_date": self.date_edit.date().toString("yyyy-MM-dd"),
            "customer_id": self.customer_combo.currentData(),
            "supplier_id": self.supplier_combo.currentData(),
            "quote_id": self.quote_spin.value() or None,
            "remark": self.remark_edit.text().strip(),
        }


class TransferDialog(AmountDialog):
    def __init__(self, parent=None, *, db_path=None):
        super().__init__(parent)
        self.setWindowTitle("账户转账")
        layout = QFormLayout(self)
        accounts = list_financial_accounts(db_path=db_path)
        self.from_combo = QComboBox()
        self.to_combo = QComboBox()
        for row in accounts:
            self.from_combo.addItem(row["name"], row["id"])
            self.to_combo.addItem(row["name"], row["id"])
        _restore_last_account(self.from_combo)
        if self.to_combo.count() > 1:
            self.to_combo.setCurrentIndex(1)
        self.amount_spin = _money_spin()
        self.date_edit = QDateEdit(QDate.currentDate())
        self.date_edit.setCalendarPopup(True)
        self.remark_edit = QLineEdit()
        layout.addRow("转出账户：", self.from_combo)
        layout.addRow("转入账户：", self.to_combo)
        layout.addRow("金额：", self.amount_spin)
        layout.addRow("日期：", self.date_edit)
        layout.addRow("备注：", self.remark_edit)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addRow(buttons)

    def get_data(self):
        _remember_account(self.from_combo)
        return {
            "from_account_id": self.from_combo.currentData(),
            "to_account_id": self.to_combo.currentData(),
            "amount": self.amount_spin.value(),
            "entry_date": self.date_edit.date().toString("yyyy-MM-dd"),
            "remark": self.remark_edit.text().strip(),
        }


class AdjustmentDialog(AmountDialog):
    def __init__(self, parent=None, *, db_path=None, reconcile=False):
        super().__init__(parent)
        self.setWindowTitle("账户核对" if reconcile else "资金调整")
        self.reconcile = reconcile
        layout = QFormLayout(self)
        self.account_combo = QComboBox()
        for row in list_financial_accounts(db_path=db_path):
            self.account_combo.addItem(row["name"], row["id"])
        _restore_last_account(self.account_combo)
        self.amount_spin = _money_spin(allow_negative=True)
        self.amount_spin.setValue(0)
        self.date_edit = QDateEdit(QDate.currentDate())
        self.date_edit.setCalendarPopup(True)
        self.reason_edit = QLineEdit()
        layout.addRow("资金账户：", self.account_combo)
        layout.addRow("实际余额：" if reconcile else "调整金额：", self.amount_spin)
        layout.addRow("日期：", self.date_edit)
        layout.addRow("原因：", self.reason_edit)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self._accept)
        buttons.rejected.connect(self.reject)
        layout.addRow(buttons)

    def _accept(self):
        if not self.reason_edit.text().strip():
            QMessageBox.warning(self, "提示", "必须填写原因")
            return
        self.accept()

    def get_data(self):
        _remember_account(self.account_combo)
        return {
            "account_id": self.account_combo.currentData(),
            "amount": self.amount_spin.value(),
            "entry_date": self.date_edit.date().toString("yyyy-MM-dd"),
            "reason": self.reason_edit.text().strip(),
        }


class ReturnDialog(DraftDialog):
    def __init__(self, title: str, parent=None, *, max_quantity=1, db_path=None,
                 allow_restock=False, allocations=None, original_quantity=None,
                 preview_callback=None, source_date=None, submit=None):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.db_path = db_path
        self.preview_callback = preview_callback
        self._submit = submit
        self._saving = self._saved = False
        self._purchase = not allow_restock
        self.setMinimumWidth(480 if self._purchase else 760)
        self._preview_result = None
        layout = QFormLayout(self)
        total_allocated = sum(item.get("quantity", 0) for item in allocations or [])
        already_returned = sum(item.get("returned_quantity", 0) for item in allocations or [])
        net_returnable = max(total_allocated - already_returned, 0)
        original_quantity = original_quantity if original_quantity is not None else total_allocated
        if self._purchase:
            net_returnable = max_quantity
            self.return_summary = QLabel(f"当前可退 {max_quantity} 台，按原批次采购单价计算")
        else:
            self.return_summary = QLabel(
                f"原出库 {original_quantity} 台｜累计已退 {already_returned} 台｜净可退 {net_returnable} 台"
            )
        layout.addRow(self.return_summary)
        self.quantity_spin = QSpinBox()
        self.quantity_spin.setRange(1, max(1, min(max_quantity, net_returnable)))
        self.date_edit = QDateEdit(QDate.currentDate())
        self.date_edit.setCalendarPopup(True)
        self.restock_check = QCheckBox("退回库存")
        self.restock_check.setChecked(True)
        self.restock_check.setVisible(allow_restock)
        self.refund_spin = _money_spin()
        self.refund_spin.setValue(0)
        self.account_combo = QComboBox()
        self.account_combo.addItem("保留往来余额，不立即退款", None)
        for row in list_financial_accounts(db_path=db_path):
            self.account_combo.addItem(row["name"], row["id"])
        _restore_last_account(self.account_combo)
        self.reason_edit = QLineEdit()
        layout.addRow("退货数量：", self.quantity_spin)
        layout.addRow("日期：", self.date_edit)
        if source_date:
            self.date_hint = QLabel()
            self.date_hint.setTextFormat(Qt.TextFormat.PlainText)
            layout.addRow(self.date_hint)

            def show_source_date(day):
                label = "入库" if self._purchase else "出库"
                text = f"原{label}日 {source_date}"
                if day.toString("yyyy-MM-dd") < source_date:
                    text += f"　退货早于{label}，请核对业务日期和月份。"
                self.date_hint.setText(text)

            self.date_edit.dateChanged.connect(show_source_date)
            show_source_date(self.date_edit.date())
        layout.addRow(self.restock_check)
        layout.addRow("实际退款：", self.refund_spin)
        layout.addRow("退款账户：", self.account_combo)
        layout.addRow("原因：", self.reason_edit)
        self.allocation_rows = []
        if allocations:
            self.auto_sn_edit = QLineEdit()
            self.auto_sn_edit.setPlaceholderText("输入退货SN可自动定位原出库批次；未知SN再手工选择")
            self.auto_sn_edit.editingFinished.connect(self._match_return_sns)
            layout.addRow("退货SN自动匹配：", self.auto_sn_edit)
            self.allocation_table = QTableWidget(len(allocations), 6)
            self.allocation_table.setHorizontalHeaderLabels(
                ["原批次", "原出库", "已退货", "剩余可退", "本次数量", "退货SN"]
            )
            self.allocation_table.horizontalHeader().setStretchLastSection(True)
            self.allocation_table.setMinimumHeight(min(230, 76 + len(allocations) * 36))
            for row, allocation in enumerate(allocations):
                available = allocation.get(
                    "returnable_quantity", max(allocation["quantity"] - allocation.get("returned_quantity", 0), 0)
                )
                for col, value in enumerate((
                    f"#{allocation['batch_id']}", allocation["quantity"],
                    allocation.get("returned_quantity", 0), available,
                )):
                    self.allocation_table.setItem(row, col, QTableWidgetItem(str(value)))
                spin = QSpinBox()
                spin.setRange(0, available)
                sn_edit = QLineEdit()
                sn_edit.setPlaceholderText("回库时：唯一来源可留空，否则必须填写；逗号/空格分隔")
                self.allocation_table.setCellWidget(row, 4, spin)
                self.allocation_table.setCellWidget(row, 5, sn_edit)
                self.allocation_rows.append((allocation, spin, sn_edit))
            layout.addRow("原出库分配：", self.allocation_table)
        self.preview_label = QLabel("预览不会写入数据库；提交时仍会重新校验。")
        self.preview_label.setWordWrap(True)
        self.preview_label.setTextFormat(Qt.TextFormat.PlainText)
        self.preview_label.setMinimumHeight(4 * self.preview_label.fontMetrics().lineSpacing())
        for signal in (self.quantity_spin.valueChanged, self.date_edit.dateChanged,
                       self.refund_spin.textChanged, self.account_combo.currentIndexChanged,
                       self.restock_check.toggled):
            signal.connect(self._invalidate_preview)
        for _, spin, edit in self.allocation_rows:
            spin.valueChanged.connect(self._invalidate_preview)
            edit.textChanged.connect(self._invalidate_preview)
        preview_button = QPushButton("预览退货影响")
        preview_button.setAutoDefault(False)
        preview_button.clicked.connect(self._preview)
        layout.addRow(preview_button)
        layout.addRow("提交预览：", self.preview_label)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self._accept)
        buttons.rejected.connect(self.reject)
        layout.addRow(buttons)
        if self.allocation_rows:
            guard_inputs(self, self.auto_sn_edit, *(row[2] for row in self.allocation_rows))
            self.auto_sn_edit.returnPressed.connect(self._complete_return_scan)
            for _, _, edit in self.allocation_rows:
                edit.returnPressed.connect(lambda e=edit: e.insert(","))
        else:
            guard_inputs(self)

    def _invalidate_preview(self):
        self._preview_result = None
        self.preview_label.setText("请重新预览退货影响。")

    def _accept(self):
        if self._saving or self._saved:
            return
        self._saving = True
        try:
            self._confirm()
        finally:
            self._saving = False

    def _confirm(self):
        if not self.refund_spin.check():
            return
        if self.refund_spin.value() > 0 and self.account_combo.currentData() is None:
            QMessageBox.warning(self, "提示", "实际退款必须选择资金账户")
            return
        if not self.reason_edit.text().strip():
            QMessageBox.warning(self, "提示", "必须填写退货原因")
            return
        if self.allocation_rows:
            scans = parse_sn_input(self.auto_sn_edit.text(), deduplicate=False)
            if len(scans) != len(set(scans)):
                self.auto_sn_edit.setFocus()
                return
            selected = self._return_allocations()
            assigned = [sn for item in selected for sn in normalize_sn_list(item["sn_list"])]
            if len(assigned) != len(set(assigned)) or (scans and set(scans) != set(assigned)):
                self.preview_label.setText("SN 重复或未完全匹配，请核对原出库分配。")
                return
            if sum(item["quantity"] for item in selected) != self.quantity_spin.value():
                QMessageBox.warning(self, "提示", "原出库批次分配合计必须等于退货数量")
                return
            for item in selected:
                sns = [value for value in item["sn_list"].replace(" ", ",").split(",") if value]
                if sns and len(sns) != item["quantity"]:
                    QMessageBox.warning(self, "提示", "填写SN后数量必须与对应批次退货数量一致")
                    return
        prior = self._preview_result
        if not self._preview():
            return
        if prior is not None and prior != self._preview_result:
            self.preview_label.setText("预览已变化，请核对后再次确认。\n" + self.preview_label.text())
            return
        self.funds_args = {}
        if not self._purchase and self.preview_callback and self.refund_spin.value() > 0:
            from src.services.funds import preview_funds
            from src.ui.payment_flow import check_spending
            from src.utils.money import yuan_to_cents
            try:
                impact = preview_funds(self.db_path, self.account_combo.currentData(),
                                       -yuan_to_cents(self.refund_spin.value(), strict=True))
                self.funds_args = check_spending(self, impact)
                if self.funds_args is None:
                    return
            except ServiceError as exc:
                QMessageBox.warning(self, "退款预览失败", str(exc))
                return
        if self._submit:
            try:
                self._submit(self.get_data(), self._preview_result)
            except ServiceError as exc:
                self.preview_label.setText(str(exc))
                diagnostics.handled(exc)
                return
        self._saved = True
        try:
            _remember_account(self.account_combo)
        except Exception:
            logging.getLogger(__name__).exception("退货确认后账户偏好保存失败")
        self.accept()

    def _complete_return_scan(self):
        self._match_return_sns()
        if self.auto_sn_edit.text().strip():
            self.auto_sn_edit.end(False)
            self.auto_sn_edit.insert(",")

    def _match_return_sns(self):
        if not self.allocation_rows:
            return
        sns = parse_sn_input(self.auto_sn_edit.text(), deduplicate=False)
        if len(sns) != len(set(sns)):
            self.preview_label.setText("重复录入：" + "、".join(k for k, v in Counter(sns).items() if v > 1))
            return
        if not sns:
            return
        # A new automatic match replaces every prior automatic choice.  Keeping
        # an old row here could otherwise create a stale cross-batch return.
        for _, spin, sn_edit in self.allocation_rows:
            spin.setValue(0)
            sn_edit.clear()
        matched: dict[int, list[str]] = {}
        unknown = []
        for sn in sns:
            matches = [allocation for allocation, _, _ in self.allocation_rows
                       if sn in normalize_sn_list(allocation.get("sn_list"))
                       and sn not in normalize_sn_list(allocation.get("returned_sn_list"))
                       and sn not in normalize_sn_list(allocation.get("resold_sn_list"))]
            if len(matches) != 1:
                unknown.append(sn)
            else:
                matched.setdefault(matches[0]["id"], []).append(sn)
        for allocation, spin, sn_edit in self.allocation_rows:
            values = matched.get(allocation["id"], [])
            if values:
                spin.setValue(len(values))
                sn_edit.setText(",".join(values))
        if unknown:
            QMessageBox.information(
                self, "SN未完全匹配",
                "以下SN没有完整历史来源，请手工选择原批次：\n" + "、".join(unknown[:10]),
            )

    def _preview(self) -> bool:
        if not self.refund_spin.check():
            return False
        if self.preview_callback is None:
            return True
        try:
            with diagnostics.child_span():
                try:
                    preview = self.preview_callback(self.get_data())
                except Exception as exc:
                    diagnostics.emit("query.completed", "failed", exc=exc)
                    raise
                diagnostics.emit("query.completed", "success")
        except Exception as exc:
            self.preview_label.setText(f"无法预览：{exc}")
            return False
        self._preview_result = preview
        if self._purchase:
            self.preview_label.setText(
                f"退供 {preview['quantity']} 台，退货金额 {format_yuan(preview['amount_cents'])}\n"
                f"最多可收回 {format_yuan(preview['refund_limit_cents'])}\n"
                f"本次账户收回 {format_yuan(preview['cash_refund_cents'])}，"
                f"本次转为预付 {format_yuan(preview['refund_limit_cents'] - preview['cash_refund_cents'])}"
            )
            return True
        batch_text = "；".join(
            f"批次#{item['batch_id']} 回库 {item['return_quantity']} 台"
            for item in preview["selected"]
        ) if self.restock_check.isChecked() else "不回库"
        self.preview_label.setText(
            "预览（未写库）："
            f"{batch_text}；成本冲回 {format_yuan(preview['cost_cents'])}；"
            f"净应收 {format_yuan(preview['net_receivable_before_cents'])} → "
            f"{format_yuan(preview['net_receivable_after_cents'])}；"
            f"现金退款 {format_yuan(preview['cash_refund_cents'])}；"
            f"保留往来余额 {format_yuan(preview['retained_balance_cents'])}"
        )
        return True

    def get_data(self):
        return {
            "quantity": self.quantity_spin.value(),
            "date": self.date_edit.date().toString("yyyy-MM-dd"),
            "restock": self.restock_check.isChecked(),
            "refund": self.refund_spin.value(),
            "account_id": self.account_combo.currentData(),
            "reason": self.reason_edit.text().strip(),
            "restock_allocations": self._return_allocations(),
        }

    def _return_allocations(self):
        result = []
        for allocation, spin, sn_edit in self.allocation_rows:
            quantity = spin.value()
            if quantity:
                sns = parse_sn_input(sn_edit.text(), deduplicate=False)
                result.append({
                    "shipment_allocation_id": allocation["id"],
                    "quantity": quantity,
                    "sn_list": ",".join(sns),
                })
        return result
