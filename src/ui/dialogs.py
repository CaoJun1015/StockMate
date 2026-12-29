"""对话框组件"""
import os
import re
from datetime import datetime

from src.ui.document_submission import guarded_action
from src.ui.diagnostic_dialog import refreshed
from src.ui.tables import retire_row_buttons
from src.ui.controls import DraftDialog
from PyQt6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QFormLayout,
    QTableWidget, QTableWidgetItem, QPushButton, QLabel,
    QComboBox, QLineEdit, QTextEdit, QSpinBox, QDoubleSpinBox, QDateEdit,
    QDialogButtonBox, QMessageBox, QAbstractItemView, QHeaderView,
    QCheckBox,
)
from PyQt6.QtCore import Qt, QDate
from PyQt6.QtGui import QColor

from src.models.queries import (
    get_batch_remaining,
    customer_statement_snapshot,
    get_customer_default_tax_rate,
    get_operation_logs,
    list_customers,
    get_batch_detail,
    get_quote_detail,
    get_sn_lifecycle,
)
from src.services.party_service import CustomerService
from src.models.finance_queries import list_financial_accounts
from src.ui.display_labels import format_operation_object
from src.utils.money import cents_to_decimal, cents_to_yuan, format_yuan
from src.utils.quote_profit import quote_profit
from src.utils.shipment_flow import parse_sn_input, validate_sn
from src.models.queries import shipment_sn_index
from src.ui.inputs import MoneyEdit, guard_inputs, fill_customers, selected_customer
from src.ui.inputs import TaxRateCombo, parse_tax_rate as _parse_tax_rate
from src.utils.shipment_flow import inspect_sns
from src.models.inventory_repository import normalize_sn_list


from src.ui.utils import _validate_date, NumericTableWidgetItem, refreshing_table
# Compatibility import: keep a single inventory dialog implementation.
from src.ui.finance_dialogs import BatchDialog


# ============================================================
# 出库对话框
# ============================================================
class ShipmentDialog(DraftDialog):
    def __init__(self, parent=None, quote=None, batches=None, *, db_path=None):
        super().__init__(parent)
        self.quote = quote
        self.batches = batches or []
        self.sn_index, self.occupied = shipment_sn_index(db_path)
        self.db_path = db_path
        self.setWindowTitle("确认出库")
        self.setMinimumWidth(760)
        layout = QFormLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)

        info_text = f"机型: {quote.get('series','')} {quote.get('cpu','')}\n客户: {quote.get('customer_name') or '未选择'} #{quote.get('customer_id') or '—'}\n单价: {format_yuan(quote.get('quote_price_cents', 0), decimals=2)}\n数量: {quote.get('quote_quantity',1)} 台"
        self.info_label = QLabel(info_text)
        self.info_label.setTextFormat(Qt.TextFormat.PlainText)
        self.info_label.setObjectName("dialogInfoLabel")
        layout.addRow(self.info_label)

        self.allocation_table = QTableWidget(len(self.batches), 6)
        self.allocation_table.setHorizontalHeaderLabels(
            ["批次", "日期", "进价", "可用", "出库数量", "该批次SN"]
        )
        self.allocation_table.horizontalHeader().setSectionResizeMode(
            5, QHeaderView.ResizeMode.Stretch
        )
        self.allocation_rows = []
        for row, batch in enumerate(self.batches):
            for col, value in enumerate((
                f"#{batch['id']}", batch.get("date", ""),
                format_yuan(batch["purchase_price_cents"]), batch.get("remaining", 0),
            )):
                item = QTableWidgetItem(str(value))
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                self.allocation_table.setItem(row, col, item)
            quantity_edit = QSpinBox()
            quantity_edit.setRange(0, max(int(batch.get("remaining", 0)), 0))
            sn_edit = QLineEdit()
            sn_edit.setPlaceholderText("逗号/空格分隔；不录可留空")
            quantity_edit.valueChanged.connect(self._update_allocation_summary)
            sn_edit.textChanged.connect(self._sync_quantity_from_sns)
            self.allocation_table.setCellWidget(row, 4, quantity_edit)
            self.allocation_table.setCellWidget(row, 5, sn_edit)
            self.allocation_rows.append((batch, quantity_edit, sn_edit))
        self.allocation_table.setMinimumHeight(min(280, 85 + len(self.batches) * 32))
        layout.addRow("批次分配:", self.allocation_table)

        self.scan_edit = QLineEdit()
        self.scan_edit.setPlaceholderText("扫码后按 Enter 加入；不会提交出库单")
        self.scan_edit.returnPressed.connect(self._consume_scan_input)
        layout.addRow("连续扫码:", self.scan_edit)

        self.paste_edit = QTextEdit()
        self.paste_edit.setPlaceholderText("可粘贴多行 SN，再点“加入扫码”")
        self.paste_edit.setFixedHeight(58)
        paste_row = QHBoxLayout()
        paste_row.addWidget(self.paste_edit)
        paste_button = QPushButton("加入扫码")
        paste_button.setAutoDefault(False)
        paste_button.clicked.connect(self._consume_paste_input)
        paste_row.addWidget(paste_button)
        layout.addRow("批量粘贴:", paste_row)
        self.scan_summary = QLabel("尚未扫码；也可手工指定批次和数量")
        self.scan_summary.setWordWrap(True)
        layout.addRow("扫码提示:", self.scan_summary)

        self.remaining_label = QLabel(
            f"请手工分配，共需 {quote.get('quote_quantity', 1) or 1} 台"
        )
        self.shipped_date_edit = QDateEdit()
        self.shipped_date_edit.setDate(QDate.currentDate())
        self.shipped_date_edit.setCalendarPopup(True)
        self.shipped_date_edit.dateChanged.connect(self._update_allocation_summary)
        layout.addRow("出库日期:", self.shipped_date_edit)
        layout.addRow("分配提示:", self.remaining_label)

        self.remark_edit = QLineEdit()
        self.remark_edit.setPlaceholderText("出库备注（选填）")
        layout.addRow("备注:", self.remark_edit)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText("确认出库")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        buttons.button(QDialogButtonBox.StandardButton.Ok).setAutoDefault(False)
        buttons.accepted.connect(self._validate_and_accept)
        buttons.rejected.connect(self.reject)
        layout.addRow(buttons)

        guard_inputs(self, self.scan_edit, *(row[2] for row in self.allocation_rows))
        self.scan_edit.setFocus()
        clear_scans = QPushButton("清空粘贴框")
        clear_scans.setAutoDefault(False)
        clear_scans.clicked.connect(self.paste_edit.clear)
        paste_row.addWidget(clear_scans)
        self.paste_edit.setTabChangesFocus(True)
        self.setTabOrder(self.scan_edit, self.paste_edit)
        self.setTabOrder(self.paste_edit, paste_button)
        self.scan_summary.setTextFormat(Qt.TextFormat.PlainText)
        self.scan_summary.setText(f"预计 {quote.get('quote_quantity', 1)}　已录入 0　有效 0　重复 0　异常 0")
        for _, _, edit in self.allocation_rows:
            edit.returnPressed.connect(lambda e=edit: e.insert(","))

    def _sync_quantity_from_sns(self):
        # Only update the edited batch. Manual quantities on other rows must survive.
        for _, spin, edit in self.allocation_rows:
            if edit is self.sender():
                spin.setValue(len(parse_sn_input(edit.text(), deduplicate=False)))
        self._update_allocation_summary()
        _, errors, summary = self._inspect_allocations()
        self._feedback(summary, errors)

    def _feedback(self, summary, errors):
        self.scan_summary.setStyleSheet("color:#9A3412" if errors else "color:#166534")
        self.scan_summary.setText("\n".join([summary, *errors[:4]]))
        self.scan_summary.setToolTip("\n".join(errors))

    def _inspect_allocations(self):
        raw = "\n".join(edit.text() for _, _, edit in self.allocation_rows)
        values, errors, summary = inspect_sns(raw, self.quote.get("quote_quantity", 1),
                                              optional=True, legacy=self.sn_index, check_count=False)
        for batch, spin, edit in self.allocation_rows:
            tokens = parse_sn_input(edit.text(), deduplicate=False)
            source = set(normalize_sn_list(batch.get("sn_list")))
            if tokens and len(tokens) != spin.value():
                errors.append(f"批次 #{batch['id']} 的 SN 数量与出库数量不符")
            for sn in tokens:
                if (sn, batch.get("product_id")) in self.occupied:
                    errors.append(f"{sn} 已出库")
                elif sn not in source and (len(source) == batch["quantity"] or sn in self.sn_index):
                    errors.append(f"{sn} 不属于批次 #{batch['id']}")
        return values, errors, summary

    def _update_allocation_summary(self):
        quantity = self.quote.get("quote_quantity", 1) or 1
        assigned = sum(spin.value() for _, spin, _ in self.allocation_rows)
        remaining = quantity - assigned
        text = (
            f"已分配 {assigned} / {quantity} 台；待分配 {max(remaining, 0)} 台"
            if remaining >= 0 else f"已超分配 {-remaining} 台，请调整批次数量"
        )
        day = self.shipped_date_edit.date().toString("yyyy-MM-dd")
        later = [f"#{b['id']}（{b['date']}）" for b, spin, _ in self.allocation_rows
                 if spin.value() and (b.get("date") or "") > day]
        if later:
            text += "\n出库日早于所选批次入库日，请核对业务日期和月份：" + "、".join(later)
        self.remaining_label.setWordWrap(True)
        self.remaining_label.setText(text)

    def _consume_paste_input(self):
        if self._consume_scans(self.paste_edit.toPlainText()):
            self.paste_edit.clear()

    def _consume_scan_input(self):
        raw = self.scan_edit.text()
        if not self._consume_scans(raw) and raw.strip():
            # Keep failed scans editable without swallowing the next barcode.
            existing = self.paste_edit.toPlainText()
            self.paste_edit.setPlainText(existing + ("\n" if existing else "") + raw)
        self.scan_edit.clear()
        self.scan_edit.setFocus()

    def _consume_scans(self, raw):
        tokens, errors, summary = inspect_sns(raw, self.quote.get("quote_quantity", 1),
                                              legacy=self.sn_index, check_count=False)
        rows = {b["id"]: (b, spin, edit) for b, spin, edit in self.allocation_rows}
        assigned = {sn for _, _, edit in self.allocation_rows
                    for sn in parse_sn_input(edit.text(), deduplicate=False)}
        additions = {}
        for sn in tokens:
            ids = self.sn_index.get(sn, set())
            matches = ids & rows.keys()
            if sn in assigned:
                errors.append(f"{sn} 重复扫码")
            elif not matches:
                errors.append(f"{sn} 属于其他机型" if ids else f"{sn} 未知，请手工核对批次")
            elif len(matches) != 1:
                errors.append(f"{sn} 对应多个批次，请手工核对")
            else:
                batch_id, = matches
                batch, spin, edit = rows[batch_id]
                if (sn, batch.get("product_id")) in self.occupied:
                    errors.append(f"{sn} 已出库")
                else:
                    additions.setdefault(batch_id, []).append(sn)
        for bid, sns in additions.items():
            _, spin, edit = rows[bid]
            if len(parse_sn_input(edit.text(), deduplicate=False)) + len(sns) > spin.maximum():
                errors.append(f"批次 #{bid} 库存不足")
        if errors:
            self._feedback(summary + "　本组未加入", errors)
            return False
        for bid, sns in additions.items():
            _, _, edit = rows[bid]
            edit.setText(",".join(filter(None, [edit.text(), *sns])))
        return True

    def _validate_and_accept(self):
        if self.quote.get("id") and (not self.quote.get("customer_id") or self.quote.get("customer_archived_at")):
            self.scan_summary.setText("请在原报价选择有效客户并保存，再重新确认出库。")
            return
        for edit, raw in ((self.scan_edit, self.scan_edit.text()),
                          (self.paste_edit, self.paste_edit.toPlainText())):
            if raw.strip():
                self.scan_summary.setText("仍有未加入的 SN，请核对后加入，或清除未使用的内容。")
                edit.setFocus()
                return
        _, errors, summary = self._inspect_allocations()
        if errors:
            self._feedback(summary, errors)
            return
        quantity = self.quote.get("quote_quantity", 1) or 1
        if sum(item["quantity"] for item in self._allocations()) != quantity:
            QMessageBox.warning(self, "提示", f"批次分配合计必须等于 {quantity} 台")
            return
        for batch, spin, _ in self.allocation_rows:
            if spin.value() and batch["purchase_price_cents"] == 0:
                self.scan_summary.setText(f"批次 #{batch['id']} 成本为零，暂不支持出库，请核对原采购记录。")
                return
        self.accept()

    def _allocations(self):
        result = []
        for batch, quantity_edit, sn_edit in self.allocation_rows:
            quantity = quantity_edit.value()
            if quantity:
                result.append({
                    "batch_id": batch["id"],
                    "quantity": quantity,
                    "sn_list": ",".join(parse_sn_input(sn_edit.text(), deduplicate=False)),
                })
        return result

    def get_data(self):
        return {
            "allocations": self._allocations(),
            "remark": self.remark_edit.text().strip(),
            "shipped_date": self.shipped_date_edit.date().toString("yyyy-MM-dd"),
        }


class SNLifecycleDialog(QDialog):
    """A deliberately read-only view of evidence for one serial number."""
    def __init__(self, parent=None, *, db_path=None):
        super().__init__(parent)
        self.db_path = db_path
        self.setWindowTitle("SN 全生命周期查询")
        self.resize(900, 460)
        layout = QVBoxLayout(self)
        query_row = QHBoxLayout()
        self.sn_edit = QLineEdit()
        self.sn_edit.setPlaceholderText("输入完整 SN")
        self.sn_edit.returnPressed.connect(self._query)
        query_button = QPushButton("查询")
        query_button.clicked.connect(self._query)
        query_row.addWidget(self.sn_edit)
        query_row.addWidget(query_button)
        layout.addLayout(query_row)
        self.status_label = QLabel("输入完整 SN 后查询；查询不会修改库存、账本或历史记录。")
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)
        self.event_table = QTableWidget(0, 8)
        self.event_table.setHorizontalHeaderLabels(
            ["业务日期", "记录时间", "事件", "机型", "客户", "批次", "订单", "证据"]
        )
        self.event_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.event_table.horizontalHeader().setStretchLastSection(True)
        layout.addWidget(self.event_table)
        from src.ui.tables import Browse
        Browse(self.event_table,"sn-events")
        close = QPushButton("关闭")
        close.clicked.connect(self.accept)
        layout.addWidget(close)

    def _show_batch(self, batch_id: int):
        from src.ui.search import show_detail
        show_detail(self, "批次", batch_id, self.db_path)

    def _show_quote(self, quote_id: int):
        from src.ui.search import show_detail
        show_detail(self, "报价", quote_id, self.db_path)

    def _query(self):
        retire_row_buttons(self.event_table)
        self.event_table.setRowCount(0)
        self.status_label.clear()
        try:
            self._load_lifecycle()
        except Exception as exc:
            from src import diagnostics
            diagnostics.handled(exc, "REFRESH_FAILED")
            retire_row_buttons(self.event_table)
            self.event_table.setRowCount(0)
            self.status_label.setText("SN 读取失败，请重新查询。")

    def _load_lifecycle(self):
        lifecycle = get_sn_lifecycle(self.sn_edit.text(), self.db_path)
        if len(lifecycle["choices"]) > 1:
            from PyQt6.QtWidgets import QInputDialog
            options = {h.info:h.number for h in lifecycle["choices"]}
            name, ok = QInputDialog.getItem(self,"选择机型","该 SN 对应多个机型",list(options),0,False)
            if ok:
                lifecycle = get_sn_lifecycle(self.sn_edit.text(), self.db_path, product_id=options[name])
        evidence = "；".join(lifecycle["evidence"]) or "无冲突证据"
        self.status_label.setText(
            f"SN {lifecycle['sn'] or '—'}｜当前可确认状态：{lifecycle['status']}｜证据：{evidence}"
        )
        events = lifecycle["events"]
        from src.diagnostics import emit
        emit("query.completed", "success", row_count=len(events))
        self.event_table.setRowCount(len(events))
        for index, event in enumerate(events):
            values = (
                event["business_date"], event["record_time"] or "—", event["kind"],
                f"{event['series']} {event['cpu']}".strip(), event["customer_name"] or "—",
            )
            for column, value in enumerate(values):
                self.event_table.setItem(index, column, QTableWidgetItem(str(value)))
            batch_button = QPushButton(f"批次#{event['batch_id']}")
            batch_button.clicked.connect(lambda _, value=event["batch_id"]: self._show_batch(value))
            self.event_table.setCellWidget(index, 5, batch_button)
            if event["quote_id"] is not None:
                quote_button = QPushButton(f"订单#{event['quote_id']}")
                quote_button.clicked.connect(lambda _, value=event["quote_id"]: self._show_quote(value))
                self.event_table.setCellWidget(index, 6, quote_button)
            else:
                self.event_table.setItem(index, 6, QTableWidgetItem("—"))
            self.event_table.setItem(index, 7, QTableWidgetItem("已记录事件"))
        self.event_table.browse.prepare()


# ============================================================
# 收款/付款对话框
# ============================================================
class PaymentDialog(QDialog):
    def __init__(self, parent=None, title="收款", pay_type="receivable", quote=None, preview_pending=None):
        super().__init__(parent)
        self.pay_type = pay_type
        self.quote = quote
        self.preview_pending = preview_pending
        self.setWindowTitle(title)
        self.setMinimumWidth(400)
        layout = QFormLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)

        if quote:
            total_cents = quote.get("net_total_cents")
            if total_cents is None:
                total_cents = (quote.get("quote_price_cents", 0) or 0) * (
                    quote.get("quote_quantity", 1) or 1
                )
            received_cents = quote.get("received_amount_cents", 0) or 0
            remaining_cents = total_cents - received_cents
            info = (
                f"客户: {quote.get('customer_name','')} | 总金额: {format_yuan(total_cents)} "
                f"| 已收: {format_yuan(received_cents)} | 待收: {format_yuan(remaining_cents)}"
            )
            info_label = QLabel(info)
            info_label.setObjectName("dialogInfoLabel")
            layout.addRow(info_label)

        if preview_pending:
            info_label = QLabel(f"当前待收金额: ¥{preview_pending:.0f}")
            info_label.setObjectName("dangerSummaryLabel")
            layout.addRow(info_label)

        self.amount_spin = QDoubleSpinBox()
        self.amount_spin.setDecimals(0)
        self.amount_spin.setRange(0, 999999999)
        self.amount_spin.setPrefix("¥ ")
        self.amount_spin.setValue(0)
        layout.addRow("金额:", self.amount_spin)

        self.method_combo = QComboBox()
        self.method_combo.addItems(["微信", "支付宝", "转账", "现金"])
        layout.addRow("方式:", self.method_combo)

        self.date_edit = QDateEdit()
        self.date_edit.setDate(QDate.currentDate())
        self.date_edit.setCalendarPopup(True)
        layout.addRow("日期:", self.date_edit)

        self.remark_edit = QLineEdit()
        self.remark_edit.setPlaceholderText("备注（选填）")
        layout.addRow("备注:", self.remark_edit)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self._validate_and_accept)
        buttons.rejected.connect(self.reject)
        layout.addRow(buttons)

    def _validate_and_accept(self):
        if self.amount_spin.value() <= 0:
            QMessageBox.warning(self, "提示", "金额必须大于0")
            return
        date_str = self.date_edit.date().toString("yyyy-MM-dd")
        valid, msg = _validate_date(date_str)
        if not valid:
            QMessageBox.warning(self, "日期错误", msg)
            return
        self.accept()

    def get_data(self):
        return {
            "amount": self.amount_spin.value(),
            "method": self.method_combo.currentText(),
            "pay_date": self.date_edit.date().toString("yyyy-MM-dd"),
            "remark": self.remark_edit.text().strip(),
        }


# ============================================================
# 收付款记录编辑对话框
# ============================================================
class PaymentEditDialog(QDialog):
    def __init__(self, parent=None, payment=None):
        super().__init__(parent)
        self.payment = payment
        self.setWindowTitle("编辑收付款记录")
        self.setMinimumWidth(400)
        layout = QFormLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)

        # 显示原记录信息
        type_text = "收款" if payment.get("type") == "receivable" else "付款"
        obj_name = payment.get("customer_name", "") or payment.get("supplier_name", "")
        info = f"类型: {type_text} | 关联对象: {obj_name}"
        info_label = QLabel(info)
        info_label.setObjectName("dialogInfoLabel")
        layout.addRow(info_label)

        self.amount_spin = QDoubleSpinBox()
        self.amount_spin.setDecimals(0)
        self.amount_spin.setRange(0, 999999999)
        self.amount_spin.setPrefix("¥ ")
        self.amount_spin.setValue(cents_to_yuan(payment.get("amount_cents", 0)))
        layout.addRow("金额:", self.amount_spin)

        self.method_combo = QComboBox()
        self.method_combo.addItems(["微信", "支付宝", "转账", "现金"])
        # 设置当前方式
        current_method = payment.get("method", "")
        idx = self.method_combo.findText(current_method)
        if idx >= 0:
            self.method_combo.setCurrentIndex(idx)
        layout.addRow("方式:", self.method_combo)

        self.date_edit = QDateEdit()
        if payment.get("pay_date"):
            qdate = QDate.fromString(payment.get("pay_date"), "yyyy-MM-dd")
            if qdate.isValid():
                self.date_edit.setDate(qdate)
        else:
            self.date_edit.setDate(QDate.currentDate())
        self.date_edit.setCalendarPopup(True)
        layout.addRow("日期:", self.date_edit)

        self.remark_edit = QLineEdit()
        self.remark_edit.setText(payment.get("remark", "") or "")
        self.remark_edit.setPlaceholderText("备注（选填）")
        layout.addRow("备注:", self.remark_edit)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addRow(buttons)

    def get_data(self):
        return {
            "amount": self.amount_spin.value(),
            "method": self.method_combo.currentText(),
            "pay_date": self.date_edit.date().toString("yyyy-MM-dd"),
            "remark": self.remark_edit.text().strip(),
        }


# ============================================================
# 客户对账单对话框
# ============================================================
def _statement_margin(row):
    """A selected batch price is never evidence of the cost of a shipment."""
    basis, profit = quote_profit(row)
    if row["status"] not in ("已出库", "已收款", "已全退"):
        return basis, profit, None, None
    net = row["quote_quantity"] - row["returned_quantity"]
    if basis != "实际" or row["actual_sales_cents"] != row["net_total_cents"]:
        return "待核对", None, net, None
    return basis, profit, net, row["actual_cost_cents"]


class StatementDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("客户对账单")
        self.setMinimumSize(800, 550)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)

        top_row = QHBoxLayout()
        top_row.addWidget(QLabel("客户:"))

        self.customer_combo = QComboBox()
        self.customer_combo.setEditable(True)
        self.customer_combo.setPlaceholderText("选择或输入客户...")
        from src.models.finance_queries import list_counterparty_balances
        customers = list_counterparty_balances("customer", include_settled=True)
        for c in customers:
            self.customer_combo.addItem(f"{c['name']} #{c['id']}", c["id"])
        top_row.addWidget(self.customer_combo)

        top_row.addWidget(QLabel("开始:"))
        self.date_from = QDateEdit()
        self.date_from.setCalendarPopup(True)
        self.date_from.setDate(QDate.currentDate().addMonths(-3))
        top_row.addWidget(self.date_from)

        top_row.addWidget(QLabel("结束:"))
        self.date_to = QDateEdit()
        self.date_to.setCalendarPopup(True)
        self.date_to.setDate(QDate.currentDate())
        top_row.addWidget(self.date_to)

        self.query_btn = QPushButton("查询")
        self.query_btn.setObjectName("ghostBtn")
        self.query_btn.clicked.connect(self._query)
        top_row.addWidget(self.query_btn)

        self.customer_export_btn = QPushButton("导出客户版 Excel")
        self.customer_export_btn.setToolTip("仅列出库订单、退货和往来，不含进价、成本、毛利和备注。")
        self.customer_export_btn.setObjectName("successBtn")
        self.customer_export_btn.clicked.connect(self._export_customer)
        top_row.addWidget(self.customer_export_btn)
        self.export_btn = QPushButton("导出内部 Excel")
        self.export_btn.setToolTip("包含进价、成本、毛利和内部备注，请勿直接发给客户。")
        self.export_btn.setObjectName("ghostBtn")
        self.export_btn.clicked.connect(self._export_excel)
        top_row.addWidget(self.export_btn)

        layout.addLayout(top_row)

        self.summary_label = QLabel()
        self.summary_label.setTextFormat(Qt.TextFormat.PlainText)
        self.summary_label.setObjectName("summaryLabel")
        layout.addWidget(self.summary_label)

        self.statement_table = QTableWidget()
        self.statement_table.setAlternatingRowColors(True)
        self.statement_table.setColumnCount(14)
        self.statement_table.setHorizontalHeaderLabels(
            ["日期", "机型", "CPU", "报价数量", "报价批次进价", "报价", "订单毛利", "状态", "已分配", "订单未结",
             "备注", "已退数量", "净出库数量", "实际成本"]
        )
        self.statement_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.statement_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.statement_table.horizontalHeader().setStretchLastSection(True)
        layout.addWidget(self.statement_table)
        from src.ui.tables import Browse, dates
        dates(top_row, self.date_from, self.date_to, self._query)
        Browse(self.statement_table, "statement", self._open_quote)
        self.customer_combo.currentIndexChanged.connect(self._invalidate)
        self.customer_combo.currentTextChanged.connect(self._invalidate)
        self.date_from.dateChanged.connect(self._invalidate)
        self.date_to.dateChanged.connect(self._invalidate)
        self._invalidate()

    def _selection(self):
        return (self.customer_combo.currentData(), self.customer_combo.currentText(),
                self.date_from.date().toString("yyyy-MM-dd"), self.date_to.date().toString("yyyy-MM-dd"))

    def _update_action_states(self):
        self.export_btn.setEnabled(self._queried == self._selection())
        self.customer_export_btn.setEnabled(self.export_btn.isEnabled())

    def _invalidate(self):
        self._queried = None
        self._records = self._balance = None
        self._party = self._current = self._range = ""
        self.statement_table.setRowCount(0)
        self.summary_label.setText("请选择客户和日期后查询。对外核账请选择客户版，内部版含进价、成本、毛利和备注。")
        self._update_action_states()

    def _open_quote(self):
        from src.ui.tables import key_at
        from src.ui.search import show_detail
        if key_at(self.statement_table):
            show_detail(self, "报价", int(key_at(self.statement_table)))

    def _query(self):
        self._invalidate()
        customer_name = self.customer_combo.currentText().strip()
        customer_id = self.customer_combo.currentData()
        if customer_name != self.customer_combo.itemText(self.customer_combo.currentIndex()):
            matched = [c for c in list_customers(customer_name) if c["name"] == customer_name]
            if len(matched) != 1:
                QMessageBox.warning(self, "提示", "请从列表选择唯一客户并核对 ID")
                return
            customer_id = matched[0]["id"]
            index = self.customer_combo.findData(customer_id)
            if index < 0:
                QMessageBox.warning(self, "提示", "客户列表已变化，请重新打开对账单。")
                return
            self.customer_combo.setCurrentIndex(index)
            self.customer_combo.setEditText(self.customer_combo.itemText(index))
        if not customer_id:
            QMessageBox.warning(self, "提示", "请选择客户")
            return

        date_from = self.date_from.date().toString("yyyy-MM-dd")
        date_to = self.date_to.date().toString("yyyy-MM-dd")
        from src.ui.utils import party_summary
        if date_from > date_to:
            QMessageBox.warning(self, "日期错误", "开始日期不能晚于结束日期")
            self.date_from.setFocus()
            return
        try:
            self._records, self._balance = customer_statement_snapshot(customer_id, date_from, date_to)
        except Exception as exc:
            QMessageBox.warning(self, "查询失败", str(exc))
            return
        if not self._balance:
            QMessageBox.warning(self, "提示", "当前客户不存在，请重新选择。")
            return
        self._party = f"{self._balance['name']} #{customer_id}"
        self._current = party_summary(self._balance)
        self._range = f"按报价日 {date_from} 至 {date_to}，仅汇总已出库订单（含已收款、已全退）"
        self.summary_label.setWordWrap(True)

        self.statement_table.setRowCount(len(self._records))
        total_sale = 0
        total_received = 0
        for i, r in enumerate(self._records):
            purchase_price = r.get("purchase_price_cents", 0) or 0
            quote_price = r.get("quote_price_cents", 0) or 0
            quantity = r.get("quote_quantity", 1) or 1
            received = r.get("received_amount_cents", 0) or 0
            total_amount = r.get("net_total_cents", quote_price * quantity) or 0
            basis, profit, net_quantity, cost = _statement_margin(r)

            self.statement_table.setItem(i, 0, QTableWidgetItem(r.get("quote_date", "")))
            self.statement_table.item(i, 0).setData(Qt.ItemDataRole.UserRole, r["id"])
            self.statement_table.setItem(i, 1, QTableWidgetItem(r.get("series", "")))
            self.statement_table.setItem(i, 2, QTableWidgetItem(r.get("cpu", "")))
            self.statement_table.setItem(i, 3, QTableWidgetItem(str(quantity)))
            self.statement_table.setItem(i, 4, QTableWidgetItem(format_yuan(purchase_price)))
            self.statement_table.setItem(i, 5, QTableWidgetItem(format_yuan(quote_price)))
            profit_item = QTableWidgetItem(basis)
            if profit is not None:
                profit_item = NumericTableWidgetItem(f"{basis} {format_yuan(profit, decimals=2)}", profit)
                profit_item.setForeground(QColor("#388E3C") if profit >= 0 else QColor("#D32F2F"))
            self.statement_table.setItem(i, 6, profit_item)
            self.statement_table.setItem(i, 7, QTableWidgetItem(r.get("status", "")))
            self.statement_table.setItem(i, 8, QTableWidgetItem(format_yuan(received)))
            due = _statement_due(r, total_amount, received, format_yuan)
            self.statement_table.setItem(i, 9, QTableWidgetItem(due))
            merged_remark = " | ".join(filter(None, [r.get("batch_remark", "") or "", r.get("remark", "") or ""]))
            self.statement_table.setItem(i, 10, QTableWidgetItem(merged_remark))
            self.statement_table.setItem(i, 11, QTableWidgetItem(str(r["returned_quantity"])))
            if net_quantity is not None:
                self.statement_table.setItem(i, 12, QTableWidgetItem(str(net_quantity)))
                self.statement_table.setItem(i, 13, QTableWidgetItem(format_yuan(cost) if cost is not None else "待核对"))
                total_sale += total_amount
                total_received += received
            else:
                self.statement_table.setItem(i, 12, QTableWidgetItem("—"))
                self.statement_table.setItem(i, 13, QTableWidgetItem("—"))

        self.statement_table.browse.prepare()

        total_pending = total_sale - total_received
        self.summary_label.setText(
            f"{self._party}　{self._current}\n{self._range}\n"
            f"订单净额 {format_yuan(total_sale, decimals=2)}　已分配 {format_yuan(total_received, decimals=2)}　"
            f"订单未结 {format_yuan(total_pending, decimals=2)}"
        )
        self._queried = self._selection()
        self._update_action_states()

    @guarded_action
    def _export_excel(self):
        self._export_statement(customer_copy=False)

    @guarded_action
    def _export_customer(self):
        self._export_statement(customer_copy=True)

    def _export_statement(self, *, customer_copy):
        if self._queried != self._selection():
            self._invalidate()
            QMessageBox.warning(self, "提示", "请先查询并核对当前客户和日期。")
            return
        customer_id, _, date_from, date_to = self._queried
        try:
            current = customer_statement_snapshot(customer_id, date_from, date_to)
        except Exception as exc:
            self._invalidate()
            QMessageBox.warning(self, "对账单复核失败", str(exc))
            return
        if current != (self._records, self._balance):
            self._invalidate()
            QMessageBox.warning(self, "对账单已变化", "客户或账目已变化，请重新查询，核对后再导出。")
            return
        from src.utils.excel_export import export_customer_statement
        export = export_customer_statement if customer_copy else export_statement_to_excel
        try:
            output = export(self._records, self._party, self._current, self._range)
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, "导出失败", str(exc))
            return
        notice = "客户版已导出，请核对收件人和金额。" if customer_copy else "内部版含进价、成本、毛利和备注，请勿外发。"
        QMessageBox.information(self, "导出成功", f"{notice}\n{output}")


def _statement_due(record, total, received, money):
    if record.get("status") not in ("已出库", "已收款") or not total:
        return "—"
    if not 0 <= received <= total:
        return "待核对"
    return money(total - received) if total > received else "已结清"


def export_statement_to_excel(records, customer_name, current="", period=""):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from src.utils.excel_export import excel_yuan, save_workbook_atomically

    desktop = os.path.join(os.path.expanduser("~"), "Desktop")
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    safe_name = re.sub(r'[\\/:*?"<>|]', "_", customer_name)
    output_path = os.path.join(desktop, f"内部对账单_{safe_name}_{timestamp}.xlsx")

    wb = Workbook()
    ws = wb.active
    ws.title = "内部对账单"

    headers = ["日期", "机型", "CPU", "报价数量", "报价批次进价", "报价", "净金额", "订单毛利", "状态",
               "已分配", "订单未结", "内部备注", "已退数量", "净出库数量", "实际成本", "毛利口径", "报价单号"]
    header_font = Font(bold=True, size=11, color="FFFFFF")
    header_fill = PatternFill(start_color="4472C4", end_color="4472C4", fill_type="solid")
    header_alignment = Alignment(horizontal="center", vertical="center")
    thin_border = Border(
        left=Side(style="thin"), right=Side(style="thin"),
        top=Side(style="thin"), bottom=Side(style="thin"),
    )
    data_alignment = Alignment(vertical="center")
    alt_fill = PatternFill(start_color="D9E2F3", end_color="D9E2F3", fill_type="solid")

    for col_idx, header in enumerate(headers, 1):
        cell = ws.cell(row=1, column=col_idx, value=header)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = header_alignment
        cell.border = thin_border

    total_cost = 0
    total_quantity = total_returned = 0
    total_sale = 0
    total_received = 0
    for row_idx, r in enumerate(records, 2):
        purchase_price = r.get("purchase_price_cents", 0) or 0
        quote_price = r.get("quote_price_cents", 0) or 0
        quantity = r.get("quote_quantity", 1) or 1
        received = r.get("received_amount_cents", 0) or 0
        total_amount = r.get("net_total_cents", quote_price * quantity) or 0
        basis, profit, net_quantity, cost = _statement_margin(r)
        merged_remark = " | ".join(filter(None, [r.get("batch_remark", "") or "", r.get("remark", "") or ""]))

        row_data = [
            r.get("quote_date", ""), r.get("series", ""), r.get("cpu", ""),
            quantity, excel_yuan(purchase_price), excel_yuan(quote_price),
            excel_yuan(total_amount), excel_yuan(profit) if profit is not None else basis, r["status"],
            excel_yuan(received), _statement_due(r, total_amount, received, excel_yuan),
            merged_remark, r["returned_quantity"], net_quantity,
            excel_yuan(cost) if net_quantity is not None else None, basis, r["id"],
        ]
        for col_idx, val in enumerate(row_data, 1):
            cell = ws.cell(row=row_idx, column=col_idx, value=val)
            cell.font = Font(size=10)
            cell.alignment = data_alignment
            cell.border = thin_border
            if row_idx % 2 == 0:
                cell.fill = alt_fill

        if net_quantity is not None:
            total_cost = total_cost + cost if total_cost is not None and cost is not None else None
            total_quantity += quantity
            total_returned += r["returned_quantity"]
            total_sale += total_amount
            total_received += received

    summary_row = len(records) + 2
    summary_data = [
        "出库合计", "", "", total_quantity,
        "", "", excel_yuan(total_sale),
        excel_yuan(total_sale - total_cost) if total_cost is not None else "待核对", "",
        excel_yuan(total_received), excel_yuan(total_sale - total_received), "",
        total_returned, total_quantity - total_returned, excel_yuan(total_cost),
        "实际" if total_cost is not None else "待核对", "",
    ]
    for col_idx, val in enumerate(summary_data, 1):
        cell = ws.cell(row=summary_row, column=col_idx, value=val)
        cell.font = Font(bold=True, size=10)
        cell.border = thin_border

    col_widths = [12, 16, 14, 12, 24, 24, 24, 24, 10, 24, 24, 20, 12, 14, 24, 12, 12]
    for i, w in enumerate(col_widths, 1):
        ws.column_dimensions[chr(64 + i)].width = w

    for n, text in enumerate((customer_name, period, current), summary_row + 2):
        ws.merge_cells(start_row=n, start_column=1, end_row=n, end_column=len(headers))
        ws.cell(n, 1, text)
    ws.freeze_panes = "A2"
    return save_workbook_atomically(wb, output_path)


# ============================================================
# 编辑机型对话框
# ============================================================
class ProductEditDialog(DraftDialog):
    def __init__(self, parent=None, product=None):
        super().__init__(parent)
        self.product = product  # dict or None
        self.setWindowTitle("编辑机型" if product else "新增机型")
        self.setMinimumWidth(450)
        layout = QFormLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)

        self.series_edit = QLineEdit()
        self.cpu_edit = QLineEdit()
        self.ram_edit = QLineEdit()
        self.storage_edit = QLineEdit()
        self.gpu_edit = QLineEdit()
        self.screen_edit = QLineEdit()
        self.note_edit = QLineEdit()

        if product:
            self.series_edit.setText(product.get("series", ""))
            self.cpu_edit.setText(product.get("cpu", ""))
            self.ram_edit.setText(product.get("ram", ""))
            self.storage_edit.setText(product.get("storage", ""))
            self.gpu_edit.setText(product.get("gpu", ""))
            self.screen_edit.setText(product.get("screen", ""))
            self.note_edit.setText(product.get("note", ""))

        layout.addRow("系列:", self.series_edit)
        layout.addRow("CPU:", self.cpu_edit)
        layout.addRow("内存:", self.ram_edit)
        layout.addRow("硬盘:", self.storage_edit)
        layout.addRow("显卡:", self.gpu_edit)
        layout.addRow("屏幕:", self.screen_edit)
        layout.addRow("备注:", self.note_edit)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self._validate_and_accept)
        buttons.rejected.connect(self.reject)
        layout.addRow(buttons)

    def _validate_and_accept(self):
        if not self.series_edit.text().strip():
            QMessageBox.warning(self, "提示", "系列不能为空")
            return
        self.accept()

    def get_data(self):
        return {
            "series": self.series_edit.text().strip(),
            "cpu": self.cpu_edit.text().strip(),
            "ram": self.ram_edit.text().strip(),
            "storage": self.storage_edit.text().strip(),
            "gpu": self.gpu_edit.text().strip(),
            "screen": self.screen_edit.text().strip(),
            "note": self.note_edit.text().strip(),
        }


# ============================================================
# 新增批次库存对话框
# ============================================================

# ============================================================
# 客户编辑对话框
# ============================================================
class CustomerDialog(DraftDialog):
    def __init__(self, parent=None, customer=None):
        super().__init__(parent)
        self.customer = customer
        self.setWindowTitle("编辑客户" if customer else "新增客户")
        self.setMinimumWidth(350)
        layout = QFormLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)

        self.name_edit = QLineEdit()
        self.wechat_edit = QLineEdit()
        self.qq_edit = QLineEdit()
        self.phone_edit = QLineEdit()
        self.note_edit = QLineEdit()

        self.tax_combo = TaxRateCombo()

        if customer:
            self.name_edit.setText(customer.get("name", ""))
            self.wechat_edit.setText(customer.get("wechat", ""))
            self.qq_edit.setText(customer.get("qq", ""))
            self.phone_edit.setText(customer.get("phone", ""))
            self.note_edit.setText(customer.get("note", ""))
            self.tax_combo.set_rate(customer.get("default_tax_rate"))

        layout.addRow("名称:", self.name_edit)
        layout.addRow("微信:", self.wechat_edit)
        layout.addRow("QQ:", self.qq_edit)
        layout.addRow("电话:", self.phone_edit)
        layout.addRow("备注:", self.note_edit)

        tax_layout = QHBoxLayout()
        tax_layout.addWidget(QLabel("默认税率:"))
        tax_layout.addWidget(self.tax_combo)
        tax_layout.addStretch()
        layout.addRow(tax_layout)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addRow(buttons)

    def accept(self):
        if self.tax_combo.check():
            super().accept()

    def get_data(self):
        return {
            "name": self.name_edit.text().strip(),
            "wechat": self.wechat_edit.text().strip(),
            "qq": self.qq_edit.text().strip(),
            "phone": self.phone_edit.text().strip(),
            "note": self.note_edit.text().strip(),
            "default_tax_rate": _parse_tax_rate(self.tax_combo),
        }


# ============================================================
# 报价记录编辑对话框
# ============================================================
class QuoteEditDialog(DraftDialog):
    def __init__(self, parent=None, quote=None, batch_id=None, customer_id=None):
        super().__init__(parent)
        self.quote = quote
        self.setWindowTitle("编辑报价记录" if quote else "新增报价记录")
        self.setMinimumWidth(400)
        layout = QFormLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)

        self.price_spin = MoneyEdit()
        customer_id = quote.get("customer_id") if quote else customer_id
        self.date_edit = QDateEdit()
        self.date_edit.setDate(QDate.currentDate())
        self.date_edit.setCalendarPopup(True)

        self.customer_combo = QComboBox()
        self.customer_combo.setEditable(True)
        self.customer_combo.setPlaceholderText("输入客户名称或选择...")
        self._load_customers()
        if customer_id:
            idx = self.customer_combo.findData(customer_id)
            if idx >= 0:
                self.customer_combo.setCurrentIndex(idx)

        self.remark_edit = QLineEdit()

        self.sn_edit = QLineEdit()
        self.sn_edit.setPlaceholderText("序列号，多台用逗号分隔（选填）")

        self.quantity_spin = QSpinBox()
        self.quantity_spin.setRange(1, 9999)
        self.quantity_spin.setValue(1)

        self.paid_combo = QComboBox()
        self.paid_combo.addItems(["否", "是"])

        # 价税覆盖层
        self.tax_combo = TaxRateCombo()
        self.purchase_tax_check = QCheckBox("进价含税")
        self.quote_tax_check = QCheckBox("售价含税")

        if quote:
            self.price_spin.setValue(
                cents_to_decimal(quote.get("quote_price_cents", 0))
            )
            self.quantity_spin.setValue(quote.get("quote_quantity", 1))
            if quote.get("quote_date"):
                qdate = QDate.fromString(quote.get("quote_date"), "yyyy-MM-dd")
                if qdate.isValid():
                    self.date_edit.setDate(qdate)
            self.remark_edit.setText(quote.get("remark", ""))
            self.sn_edit.setText(quote.get("sn_list", "") or quote.get("batch_sn_list", ""))
            paid_value = quote.get("paid", "否")
            idx = self.paid_combo.findText(paid_value)
            if idx >= 0:
                self.paid_combo.setCurrentIndex(idx)
            self.tax_combo.set_rate(quote.get("tax_rate"))
            self.purchase_tax_check.setChecked(quote.get("purchase_tax_inclusive", 0) == 1)
            self.quote_tax_check.setChecked(quote.get("quote_tax_inclusive", 0) == 1)
        else:
            self.customer_combo.currentIndexChanged.connect(self._load_customer_tax)
            self.customer_combo.lineEdit().textEdited.connect(self.tax_combo.clear_customer_default)
            self._load_customer_tax()

        layout.addRow("对外报价:", self.price_spin)
        layout.addRow("数量:", self.quantity_spin)
        layout.addRow("报价日期:", self.date_edit)
        layout.addRow("客户:", self.customer_combo)
        layout.addRow("备注:", self.remark_edit)
        layout.addRow("序列号:", self.sn_edit)
        layout.addRow("是否打款:", self.paid_combo)

        tax_layout = QHBoxLayout()
        tax_layout.addWidget(QLabel("税率:"))
        tax_layout.addWidget(self.tax_combo)
        tax_layout.addWidget(self.purchase_tax_check)
        tax_layout.addWidget(self.quote_tax_check)
        tax_layout.addStretch()
        layout.addRow(tax_layout)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self._validate_and_accept)
        buttons.rejected.connect(self.reject)
        layout.addRow(buttons)

        guard_inputs(self, self.sn_edit)
        self.price_spin.setFocus()

    def _load_customers(self):
        fill_customers(self.customer_combo, list_customers())

    def _load_customer_tax(self):
        customer_id, _ = selected_customer(self.customer_combo)
        self.tax_combo.set_customer_default(get_customer_default_tax_rate(customer_id) if customer_id else None)

    def _validate_and_accept(self):
        if not self.price_spin.check() or not self.tax_combo.check():
            return
        date_str = self.date_edit.date().toString("yyyy-MM-dd")
        valid, msg = _validate_date(date_str)
        if not valid:
            QMessageBox.warning(self, "日期错误", msg)
            return
        self.accept()

    def get_data(self):
        customer_id, customer_name = selected_customer(self.customer_combo)
        return {
            "customer_name": customer_name,
            "quote_price": self.price_spin.value(),
            "quote_quantity": self.quantity_spin.value(),
            "quote_date": self.date_edit.date().toString("yyyy-MM-dd"),
            "customer_id": customer_id,
            "remark": self.remark_edit.text().strip(),
            "sn_list": self.sn_edit.text().strip(),
            "paid": self.paid_combo.currentText(),
            "batch_id": self.quote.get("batch_id") if self.quote else None,
            "tax_rate": _parse_tax_rate(self.tax_combo),
            "purchase_tax_inclusive": 1 if self.purchase_tax_check.isChecked() else 0,
            "quote_tax_inclusive": 1 if self.quote_tax_check.isChecked() else 0,
        }


# ============================================================
# 操作日志对话框
# ============================================================
class OperationLogDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("最近操作记录")
        self.setMinimumSize(700, 400)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)

        self.table = QTableWidget()
        self.table.setAlternatingRowColors(True)
        self.table.setColumnCount(4)
        self.table.setHorizontalHeaderLabels(["记录时间（本地）", "操作", "对象", "描述"])
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.horizontalHeader().setStretchLastSection(True)
        from src.ui.tables import Browse
        Browse(self.table,"log")

        layout.addWidget(self.table)

        btn_row = QHBoxLayout()
        btn_row.addStretch()
        self.read_error = QLabel("操作记录读取失败，请点击刷新重试。")
        self.read_error.hide()
        btn_row.addWidget(self.read_error)
        refresh_btn = QPushButton("刷新")
        refresh_btn.setObjectName("ghostBtn")
        refresh_btn.clicked.connect(self.load_logs)
        btn_row.addWidget(refresh_btn)
        close_btn = QPushButton("关闭")
        close_btn.setObjectName("ghostBtn")
        close_btn.clicked.connect(self.close)
        btn_row.addWidget(close_btn)
        layout.addLayout(btn_row)

        self.load_logs()

    def invalidate_refresh(self):
        self.table.setRowCount(0)
        self.read_error.show()

    @refreshed
    def load_logs(self):
        self.read_error.hide()
        self.table.setRowCount(0)
        logs = get_operation_logs(limit=50)
        with refreshing_table(self.table):
            self.table.setRowCount(len(logs))
            for i, log in enumerate(logs):
                stamp = QTableWidgetItem(log["recorded_local"] or "时间待核对")
                stamp.setToolTip(f"原始记录时间（UTC） {log['created_at'] or '缺失'}")
                self.table.setItem(i, 0, stamp)
                self.table.setItem(i, 1, QTableWidgetItem(log["operation"]))
                subject = format_operation_object(log["table_name"], log["record_id"])
                self.table.setItem(i, 2, QTableWidgetItem(subject))
                self.table.setItem(i, 3, QTableWidgetItem(log["description"] or ""))
