"""报价面板（批次管理 + 快速报价）"""
from datetime import datetime
import sqlite3

from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QGridLayout,
    QTableWidget, QTableWidgetItem, QPushButton, QLabel,
    QComboBox, QLineEdit, QSpinBox, QGroupBox,
    QMessageBox, QApplication, QAbstractItemView,
    QCheckBox, QDialog,
)
from PyQt6.QtCore import QSignalBlocker, Qt

from uuid import uuid4

from src import diagnostics
from src.ui.document_submission import guarded_action, refresh_saved_document, submit_document
from src.ui.diagnostic_dialog import tracked, refreshed, error_dialog
from src.models.queries import (
    get_batch_detail,
    get_quote_detail,
    get_batch_remaining,
    get_customer_default_tax_rate,
    list_batches,
    list_customers,
    list_inventory_movements,
)
from src.utils.money import cents_to_decimal, format_yuan, yuan_to_cents
from src.services.exceptions import ServiceError
from src.services.inventory_service import InventoryService
from src.services.order_service import OrderService
from src.services.return_service import ReturnService
from src.ui.finance_dialogs import BatchDialog, ReturnDialog
from src.ui.inputs import MoneyEdit, TaxRateCombo, guard_inputs, selected_customer, fill_customers, parse_tax_rate
from src.ui.utils import MoneyItem, NumericTableWidgetItem, refreshing_table, table_item
from src.ui.tables import bind_current_row, key_at, restore_key


QUOTE_SIGNATURE = "济南众诺伟业 18953180609"


class QuotePanel(QWidget):
    """报价操作面板，显示选中机型的批次详情并进行报价"""
    
    def __init__(self, parent=None):
        super().__init__(parent)
        self.current_product_id = None
        self._inventory_failed = False
        self._retry_batch = None
        self.inventory_service = InventoryService()
        self.order_service = OrderService()
        self.return_service = ReturnService()
        self.setup_ui()
        guard_inputs(self)
        self.setTabOrder(self.quote_price_spin, self.quote_quantity_spin)
        self.setTabOrder(self.quote_quantity_spin, self.customer_combo)
        self.setTabOrder(self.customer_combo, self.quote_remark_edit)
        for signal in (self.quote_price_spin.textChanged, self.quote_quantity_spin.valueChanged,
                       self.customer_combo.currentTextChanged, self.quote_remark_edit.textChanged,
                       self.tax_combo.currentTextChanged, self.purchase_tax_check.toggled,
                       self.quote_tax_check.toggled):
            signal.connect(self._update_quote_actions)
        bind_current_row(self.batch_table, self._update_quote_actions)

    def setup_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)

        # 机型信息
        self.product_label = QLabel("未选择机型")
        self.product_label.setObjectName("sectionTitleBlue")
        layout.addWidget(self.product_label)

        # 批次表格
        self.batch_table = QTableWidget()
        self.batch_table.setAlternatingRowColors(True)
        self.batch_table.setColumnCount(7)
        self.batch_table.setHorizontalHeaderLabels(["购入价", "进货数量", "剩余", "入库日期", "上游", "备注", "序列号"])
        self.batch_table.horizontalHeader().setStretchLastSection(True)
        self.batch_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.batch_table.setMinimumHeight(120)
        layout.addWidget(QLabel("库存批次:"))
        layout.addWidget(self.batch_table)

        # 批次操作按钮行
        btn_row1 = QHBoxLayout()
        self.add_batch_btn = QPushButton("+ 新增批次")
        self.add_batch_btn.setObjectName("primaryBtn")
        self.add_batch_btn.clicked.connect(self.on_add_batch)
        self.del_batch_btn = QPushButton("删除批次")
        self.del_batch_btn.setObjectName("dangerBtn")
        self.del_batch_btn.clicked.connect(self.on_delete_batch)
        self.return_batch_btn = QPushButton("采购退货")
        self.return_batch_btn.setObjectName("warningBtn")
        self.return_batch_btn.clicked.connect(self.on_return_batch)
        self.refresh_batch_btn = QPushButton("刷新")
        self.refresh_batch_btn.setObjectName("ghostBtn")
        self.refresh_batch_btn.clicked.connect(self.refresh_inventory)
        self.movement_btn = QPushButton("库存流水")
        self.movement_btn.setObjectName("ghostBtn")
        self.movement_btn.clicked.connect(self.on_view_movements)
        btn_row1.addWidget(self.add_batch_btn)
        btn_row1.addWidget(self.del_batch_btn)
        btn_row1.addWidget(self.return_batch_btn)
        btn_row1.addWidget(self.movement_btn)
        btn_row1.addWidget(self.refresh_batch_btn)
        btn_row1.addStretch()
        layout.addLayout(btn_row1)

        # 报价操作区
        self.quote_group = group = QGroupBox("报价操作")
        # Leave room for the saved-quote actions even at the minimum window height.
        group.setStyleSheet("""
            QGroupBox { padding: 8px 4px 2px; }
            QLineEdit, QSpinBox, QComboBox { padding: 2px 6px; }
            QPushButton { padding: 3px 8px; }
        """)
        glayout = QGridLayout(group)
        glayout.setVerticalSpacing(4)
        glayout.setContentsMargins(8, 6, 8, 6)

        self.quote_price_spin = MoneyEdit()
        self._saved_quote = None
        self._saving_quote = False
        self._unknown_quote = False
        self._shipped_quotes = set()
        self._saved_customer_id = None

        self.quote_quantity_spin = QSpinBox()
        self.quote_quantity_spin.setRange(1, 9999)
        self.quote_quantity_spin.setValue(1)

        self.customer_combo = QComboBox()
        self.customer_combo.setEditable(True)
        self.customer_combo.setPlaceholderText("输入客户名称或选择...")
        self.customer_combo.setMinimumWidth(150)
        self.customer_combo.currentIndexChanged.connect(self._on_customer_changed)

        self.quote_remark_edit = QLineEdit()
        self.quote_remark_edit.setPlaceholderText("备注（选填）")

        glayout.addWidget(QLabel("对外报价:"), 0, 0)
        glayout.addWidget(self.quote_price_spin, 0, 1)
        glayout.addWidget(QLabel("报价数量:"), 0, 2)
        glayout.addWidget(self.quote_quantity_spin, 0, 3)
        glayout.addWidget(QLabel("客户:"), 1, 0)
        glayout.addWidget(self.customer_combo, 1, 1)
        glayout.addWidget(QLabel("备注:"), 2, 0)
        glayout.addWidget(self.quote_remark_edit, 2, 1, 1, 3)

        btn_row2 = QHBoxLayout()
        self.quote_copy_btn = QPushButton("报价并复制文本")
        self.quote_copy_btn.setObjectName("primaryBtn")
        self.quote_copy_btn.clicked.connect(self.on_quote_and_copy)
        btn_row2.addWidget(self.quote_copy_btn)
        self.new_like_btn = QPushButton("新建同款")
        self.new_like_btn.clicked.connect(self._new_quote)
        self.new_like_btn.hide()
        self.view_quote_btn = QPushButton("查看报价")
        self.view_quote_btn.clicked.connect(self._show_saved_quote)
        self.view_quote_btn.hide()
        self.save_btn = QPushButton("保存报价")
        self.save_btn.clicked.connect(lambda: self._save_quote(copy_text=False))
        btn_row2.insertWidget(0, self.save_btn)
        self.ship_btn = QPushButton("办理出库")
        self.ship_btn.setObjectName("primaryBtn")
        self.ship_btn.clicked.connect(self.ship_saved)
        self.ship_btn.hide()
        next_row = QHBoxLayout()
        for button in (self.view_quote_btn, self.new_like_btn, self.ship_btn):
            next_row.addWidget(button)
        next_row.addStretch()
        glayout.addLayout(next_row,5,0,1,4)
        self.quote_result = QLabel()
        self.quote_result.setWordWrap(True)
        self.quote_result.setTextFormat(Qt.TextFormat.PlainText)
        glayout.addWidget(self.quote_result, 4, 0, 1, 4)
        btn_row2.addStretch()
        glayout.addLayout(btn_row2, 3, 0, 1, 4)

        layout.addWidget(group)

        # 价税覆盖层（独立行，右对齐）
        tax_row = QHBoxLayout()
        tax_row.addWidget(QLabel("税率:"))
        self.tax_combo = TaxRateCombo()
        self.customer_combo.lineEdit().textEdited.connect(self.tax_combo.clear_customer_default)
        tax_row.addWidget(self.tax_combo)
        self.purchase_tax_check = QCheckBox("进价含税")
        tax_row.addWidget(self.purchase_tax_check)
        self.quote_tax_check = QCheckBox("售价含税")
        tax_row.addWidget(self.quote_tax_check)
        tax_row.addStretch()
        layout.addLayout(tax_row)

        layout.addStretch()

    def _showing_saved(self):
        if not self._saved_quote or self._unknown_quote:
            return False
        signature = self._signature()
        if signature[1] is None and self._retry_batch and self._retry_batch[0] == self.current_product_id:
            signature = (*self._retry_batch, *signature[2:])
        return self._saved_quote[0] == signature

    def has_unsaved_quote(self):
        if self._showing_saved():
            return False
        return bool(self._unknown_quote or self.quote_price_spin.text() not in ("","0")
                or self.quote_quantity_spin.value()!=1 or self.quote_remark_edit.text()
                or self.customer_combo.currentText() or self.tax_combo.currentText().strip() not in ("", "无")
                or self.purchase_tax_check.isChecked() or self.quote_tax_check.isChecked())

    def allow_discard(self):
        if self._saving_quote:
            return False
        if not self.has_unsaved_quote():
            return True
        prompt = ("保存结果待确认，已核对原单并放弃当前输入？" if self._unknown_quote else "报价尚未保存，放弃当前输入？")
        return QMessageBox.question(self,"请核对报价",prompt,QMessageBox.StandardButton.Yes |
                    QMessageBox.StandardButton.No,QMessageBox.StandardButton.No)==QMessageBox.StandardButton.Yes

    def reset_form(self):
        self.quote_group.show()
        self._saved_quote = None
        self._unknown_quote = False
        self.customer_combo.setCurrentIndex(-1)
        self.customer_combo.clearEditText()
        self.quote_price_spin.setValue(0)
        self.quote_quantity_spin.setValue(1)
        self.quote_remark_edit.clear()
        self.tax_combo.set_rate(None)
        self.purchase_tax_check.setChecked(False)
        self.quote_tax_check.setChecked(False)
        self.quote_result.clear()
        self._update_quote_actions()

    def refresh_inventory(self):
        products = getattr(self.window(), "product_tab", None)
        if products is not None:
            products.refresh_product_list()
        else:
            self.refresh()

    def invalidate_refresh(self):
        if self._showing_saved():
            self.quote_group.hide()
        batch = key_at(self.batch_table)
        if batch is not None:
            self._retry_batch = (self.current_product_id, batch)
        self.batch_table.setRowCount(0)
        self.refresh_pending = True
        self.product_label.setText("库存读取失败，请点击刷新。")
        self._inventory_failed = True
        self.add_batch_btn.setEnabled(False)
        self._update_quote_actions()

    def clear_product(self):
        if self.current_product_id is not None:
            self.reset_form()
        self._retry_batch = None
        self.refresh_pending = False
        self._inventory_failed = False
        self.add_batch_btn.setEnabled(True)
        self.current_product_id = None
        self.product_label.setText("未选择机型")
        self.batch_table.setRowCount(0)
        self._update_quote_actions()

    def load_product(self, product_id, series, cpu, ram, storage, gpu, screen, note, *, detail=None):
        if product_id != self.current_product_id:
            self._retry_batch = None
            self.batch_table.setCurrentCell(-1, -1)
        self.current_product_id = product_id
        self.product_specs = {
            "series": series, "cpu": cpu, "ram": ram,
            "storage": storage, "gpu": gpu, "screen": screen, "note": note,
        }
        parts = [series]
        if cpu: parts.append(cpu)
        if ram: parts.append(ram)
        if storage: parts.append(storage)
        if gpu: parts.append(gpu)
        self._product_title = "  ".join(parts)
        self.refresh(detail=detail)

    @refreshed
    def refresh(self, *, detail=None):
        if not self.current_product_id:
            diagnostics.refresh_details.set({"error_code": "NO_SELECTION"})
            return
        
        if detail is None:
            detail = list_batches(self.current_product_id), list_customers()
        batches, customers = detail
        if any(b["product_id"] != self.current_product_id for b in batches):
            raise ValueError("机型与库存批次不一致")
        diagnostics.refresh_details.set({"row_count": len(batches)})

        # Test the original selection before reloading batches and customer labels.
        reload_saved = self._showing_saved()
        with refreshing_table(self.batch_table, key_column=0):
            self.batch_table.setRowCount(len(batches))
            for i, b in enumerate(batches):
                price_item = MoneyItem(b["purchase_price_cents"])
                price_item.setData(Qt.ItemDataRole.UserRole, b["id"])
                self.batch_table.setItem(i, 0, price_item)
                self.batch_table.setItem(i, 1, NumericTableWidgetItem(b['quantity'], b['quantity']))
                self.batch_table.setItem(i, 2, NumericTableWidgetItem(b['remaining'], b['remaining']))
                self.batch_table.setItem(i, 3, QTableWidgetItem(b['date']))
                supplier_name = b.get('supplier_name') or ''
                self.batch_table.setItem(i, 4, QTableWidgetItem(supplier_name))
                self.batch_table.setItem(i, 5, QTableWidgetItem(b.get('remark', '')))
                self.batch_table.setItem(i, 6, QTableWidgetItem(b.get('sn_list', '')))
            if not hasattr(self.batch_table,"browse") and not getattr(self, "_sized", False) and batches:
                self.batch_table.resizeColumnsToContents()
                self.batch_table.setColumnWidth(6, 220)
                self._sized = True

        if self._retry_batch and self._retry_batch[0] == self.current_product_id:
            restore_key(self.batch_table, self._retry_batch[1])
        self._retry_batch = None
        fill_customers(self.customer_combo, customers)
        if reload_saved:
            self.sync_saved()
        self.quote_group.show()
        self.product_label.setText(self._product_title)
        self._inventory_failed = False
        self.add_batch_btn.setEnabled(True)
        self._update_quote_actions()

    @tracked("shipment",query=False)
    @guarded_action
    def ship_saved(self):
        if not self._saved_quote or self._signature() != self._saved_quote[0]:
            return
        number = self._saved_quote[1]
        row = get_quote_detail(number,self.order_service.db_path)
        if not row or row["customer_id"] != self._saved_customer_id or row["batch_id"] != self._signature()[1] or (
                row["quote_price_cents"] != yuan_to_cents(self._saved_quote[3],strict=True)
                or row["quote_quantity"] != self._saved_quote[4]):
            QMessageBox.warning(self,"报价已变化","请到报价记录核对原单后再办理出库。")
            return
        self.window().record_tab.ship_by_id(number)
        if self._showing_saved():
            self.sync_saved()
        self._update_quote_actions()

    def sync_saved(self):
        """Reload a saved quote by ID, without touching edits for a new quote."""
        if not self._saved_quote:
            return
        number = self._saved_quote[1]
        quote = get_quote_detail(number, self.order_service.db_path)
        if (not quote or quote["status"] == "已取消"
                or quote["batch_id"] != key_at(self.batch_table)
                or not 0 < quote["quote_quantity"] <= self.quote_quantity_spin.maximum()):
            self.reset_form()
            return

        customer = quote["customer_id"]
        index = self.customer_combo.findData(customer) if customer is not None else -1
        if customer is not None and index < 0:
            self.reset_form()
            return
        if quote["status"] not in ("待确认", "已报价"):
            self._shipped_quotes.add(number)

        # Keep the fields and the repeat-copy payload on the same saved version.
        price = cents_to_decimal(quote["quote_price_cents"])
        quantity = quote["quote_quantity"]
        with QSignalBlocker(self.customer_combo):
            self.customer_combo.setCurrentIndex(index)
            if index < 0:
                self.customer_combo.clearEditText()
        self.quote_price_spin.setValue(price)
        self.quote_quantity_spin.setValue(quantity)
        self.quote_remark_edit.setText(quote["remark"] or "")
        self.tax_combo.set_rate(quote["tax_rate"])
        self.purchase_tax_check.setChecked(bool(quote["purchase_tax_inclusive"]))
        self.quote_tax_check.setChecked(bool(quote["quote_tax_inclusive"]))
        self._saved_customer_id = customer
        self._saved_quote = (self._signature(), number, dict(self.product_specs),
                             price, quantity, quote["customer_name"] or "")
        self.quote_result.setText(f"报价 #{number} 已保存，可重复复制。")

    def _show_saved_quote(self):
        if not self._saved_quote:
            return
        number = self._saved_quote[1]
        row = get_quote_detail(number, self.order_service.db_path)
        if not row:
            QMessageBox.warning(self, "报价不可用", "原报价已不可见，请核对报价记录。")
            return
        QMessageBox.information(self, f"报价 #{number}",
            f"{row['series']}　{row['customer_name'] or '未指定客户'}\n"
            f"{row['quote_date']}　{row['status']}\n"
            f"{format_yuan(row['quote_price_cents'])} × {row['quote_quantity']} 台")

    def _new_quote(self):
        if self._unknown_quote and QMessageBox.question(
                self, "核对报价记录", "上一笔保存结果不明。已核对记录，确定开始新单？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
            return
        self._unknown_quote = False
        self._saved_quote = None
        self.quote_result.clear()
        self._update_quote_actions()
        self.quote_price_spin.setFocus()

    def _signature(self):
        item = self.batch_table.item(self.batch_table.currentRow(), 0)
        return (self.current_product_id, item.data(Qt.ItemDataRole.UserRole) if item else None,
                self.quote_price_spin.text().strip(), self.quote_quantity_spin.value(),
                selected_customer(self.customer_combo), self.quote_remark_edit.text().strip(),
                self.tax_combo.currentText(), self.purchase_tax_check.isChecked(),
                self.quote_tax_check.isChecked())

    def _update_quote_actions(self):
        reuse = self._saved_quote and self._saved_quote[0] == self._signature()
        self.quote_copy_btn.setText("再次复制" if reuse else "报价并复制文本")
        self.view_quote_btn.setVisible(bool(reuse))
        self.save_btn.setVisible(not reuse)
        ready = not (self._inventory_failed or self._saving_quote or self._unknown_quote)
        self.save_btn.setEnabled(ready)
        self.ship_btn.setVisible(bool(reuse and not self._saving_quote and self._saved_quote[1] not in self._shipped_quotes))
        self.new_like_btn.setVisible(bool(reuse or self._unknown_quote))
        self.quote_copy_btn.setEnabled(ready)
        if not reuse and not self._unknown_quote:
            self.quote_result.clear()

    def _on_customer_changed(self):
        """客户切换时自动填充默认税率"""
        customer_id, _ = selected_customer(self.customer_combo)
        self.tax_combo.set_customer_default(get_customer_default_tax_rate(customer_id) if customer_id else None)

    @tracked("receipt", query=False)
    @guarded_action
    def on_add_batch(self):
        if self._inventory_failed:
            self.refresh_batch_btn.setFocus()
            return
        if not self.current_product_id:
            diagnostics.rejection("NO_SELECTION")
            QMessageBox.warning(self, "提示", "请先选择机型")
            return
        self.receive_for(self.current_product_id)

    def receive_for(self, product_id, supplier_id=None):
        while True:
            saved = self._receive_once(product_id, supplier_id)
            if not saved:
                return
            from src.ui.workflow import after_receipt
            batch_id, paid, product_id = saved
            again, supplier_id = after_receipt(self, (batch_id, paid))
            if not again:
                return

    def _receive_once(self, product_id, supplier_id):
        request_key = uuid4().hex

        def submit(data):
            funds = {}
            if data["settlement_mode"] == "paid":
                from src.ui.payment_flow import check_spending
                impact = self.inventory_service.preview_receipt_funds(
                    account_id=data["account_id"], purchase_price_cents=yuan_to_cents(data["price"], strict=True),
                    quantity=data["quantity"], supplier_id=data["supplier_id"],
                    supplier_name=data["supplier_name"], selected_supplier_name=data["selected_supplier_name"])
                funds = check_spending(dlg, impact)
                if funds is None:
                    return False
            dlg.saved_batch = submit_document(self, self.inventory_service.receive_batch,
                request_key=request_key, **funds,
                product_id=data["product_id"],
                purchase_price_cents=yuan_to_cents(data["price"], strict=True),
                quantity=data["quantity"], date=data["date"], remark=data["remark"],
                supplier_id=data["supplier_id"], supplier_name=data["supplier_name"],
                selected_supplier_name=data["selected_supplier_name"],
                sn_list=data["sn_list"], settlement_mode=data["settlement_mode"],
                account_id=data["account_id"],
            )

        dlg = BatchDialog(self, db_path=self.inventory_service.db_path, submit=submit, product_id=product_id)
        if supplier_id is not None:
            index = dlg.supplier_combo.findData(supplier_id)
            if index < 0:
                QMessageBox.warning(self,"资料已变化","供应商已不可用，请重新选择。")
                return
            dlg.supplier_combo.setCurrentIndex(index)
        if dlg.exec():
            refresh_saved_document(self, self.window().refresh_after_write)
            return dlg.saved_batch, dlg.settlement_combo.currentData() == "paid", dlg.product_combo.currentData()

    @tracked("purchase_return", query=False)
    @guarded_action
    def on_return_batch(self):
        row = self.batch_table.currentRow()
        if row < 0:
            diagnostics.rejection("NO_SELECTION")
            QMessageBox.warning(self, "提示", "请先选择要退货的批次")
            return
        item = self.batch_table.item(row, 0)
        if not item:
            return
        batch_id = item.data(Qt.ItemDataRole.UserRole)
        batch = get_batch_detail(batch_id, self.return_service.db_path)
        if not batch or batch["remaining"] <= 0:
            QMessageBox.warning(self, "无法退供", "批次不可用或已无可退库存，请刷新批次列表。")
            return
        if batch["supplier_id"] is None:
            QMessageBox.warning(self, "无法退供", f"批次 #{batch_id} 入库时未指定供应商，无法办理采购退货。")
            return
        operation_id = uuid4().hex

        def details(data):
            refund = yuan_to_cents(data["refund"], strict=True)
            return dict(quantity=data["quantity"], return_date=data["date"],
                        cash_refund_cents=refund, refund_account_id=data["account_id"] if refund else None)

        def submit(data, preview):
            submit_document(dialog, self.return_service.return_purchase, batch_id, operation_id=operation_id,
                            reason=data["reason"], expected_preview=preview, **details(data))

        dialog = ReturnDialog(
            f"采购退货 · 批次 #{batch_id} · 供应商 #{batch['supplier_id']}",
            self,
            db_path=self.return_service.db_path, max_quantity=batch["remaining"],
            source_date=batch["date"], submit=submit,
            preview_callback=lambda data: self.return_service.preview_purchase_return(batch_id, **details(data)),
        )
        if not dialog.exec():
            return
        QMessageBox.information(self, "成功", "采购退货已记录")
        refresh_saved_document(self, self.window().refresh_after_write)

    def on_delete_batch(self):
        row = self.batch_table.currentRow()
        if row < 0:
            QMessageBox.warning(self, "提示", "请先选择要删除的批次")
            return
        price_item = self.batch_table.item(row, 0)
        if not price_item:
            return
        batch_id = price_item.data(Qt.ItemDataRole.UserRole)
        if batch_id is None:
            return
        reply = QMessageBox.question(
            self, "确认删除", "确定删除此批次？关联的草稿报价也会从工作列表隐藏。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
        )
        if reply == QMessageBox.StandardButton.Yes:
            try:
                self.inventory_service.delete_batch(batch_id)
            except ServiceError as exc:
                QMessageBox.warning(self, "删除失败", str(exc))
                return
            self.refresh_inventory()

    def on_view_movements(self):
        row = self.batch_table.currentRow()
        item = self.batch_table.item(row, 0) if row >= 0 else None
        if not item:
            QMessageBox.warning(self, "提示", "请先选择库存批次")
            return
        batch_id = item.data(Qt.ItemDataRole.UserRole)
        movements = list_inventory_movements(batch_id)
        dialog = QDialog(self)
        dialog.setWindowTitle(f"批次#{batch_id} 库存流水")
        dialog.resize(860, 420)
        layout = QVBoxLayout(dialog)
        table = QTableWidget(len(movements), 7)
        table.setHorizontalHeaderLabels(
            ["日期", "类型", "数量变化", "单位成本", "总成本", "来源", "SN"]
        )
        labels = {
            "purchase_receipt": "采购入库", "sales_shipment": "销售出库",
            "sales_return": "销售退货", "purchase_return": "采购退货",
            "migration_adjustment": "历史迁移调整",
        }
        for r, movement in enumerate(movements):
            values = (
                movement["movement_date"], labels.get(movement["movement_type"], movement["movement_type"]),
                movement["quantity_delta"], MoneyItem(movement["unit_cost_cents"]),
                MoneyItem(movement["total_cost_cents"]),
                f"{movement['source_type']}#{movement.get('source_id') or ''}",
                movement.get("sn_list", ""),
            )
            for col, value in enumerate(values):
                table.setItem(r, col, table_item(value))
        table.horizontalHeader().setStretchLastSection(True)
        from src.ui.tables import Browse
        Browse(table, "movements")
        layout.addWidget(table)
        close = QPushButton("关闭")
        close.clicked.connect(dialog.accept)
        layout.addWidget(close)
        dialog.exec()

    def on_quote_and_copy(self):
        self._save_quote(copy_text=True)

    def _save_quote(self, *, copy_text):
        if self._saving_quote or self._unknown_quote:
            return
        self._saving_quote = True
        self._update_quote_actions()
        if copy_text:
            self.quote_copy_btn.setText("处理中…")
        try:
            if self._saved_quote and self._saved_quote[0] == self._signature():
                _, number, specs, price, quantity, name = self._saved_quote
                row = get_quote_detail(number, self.order_service.db_path)
                if (not row or row["customer_id"] != self._saved_customer_id or row["status"] == "已取消" or row["batch_id"] != self._signature()[1]
                        or row["quote_price_cents"] != yuan_to_cents(price, strict=True)
                        or row["quote_quantity"] != quantity or (row["customer_name"] or "") != name
                        or (row["remark"] or "") != self._signature()[5]):
                    self.quote_result.setText("原报价已变更或不可用，请查看报价记录后再新建。")
                    return
            else:
                if not self._validate_quote():
                    return
                _, batch, _, quantity, party, remark, _, purchase_tax, quote_tax = self._signature()
                customer_id, name = party
                price = self.quote_price_spin.value()
                specs = dict(self.product_specs)
                try:
                    number = self.order_service.create_quote(
                        batch_id=batch, customer_id=customer_id, customer_name=name,
                        quote_price_cents=yuan_to_cents(price, strict=True), quote_quantity=quantity,
                        quote_date=datetime.now().date().isoformat(), remark=remark,
                        tax_rate=parse_tax_rate(self.tax_combo), purchase_tax_inclusive=purchase_tax,
                        quote_tax_inclusive=quote_tax)
                except ServiceError as exc:
                    QMessageBox.warning(self, "报价未保存", str(exc))
                    return
                except Exception as exc:
                    diagnostics.handled(exc)
                    code = getattr(exc, "sqlite_errorcode", 0) & 255
                    if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_FULL):
                        reason = "磁盘空间不足" if code == sqlite3.SQLITE_FULL else "数据库正在使用"
                        QMessageBox.warning(self, "报价未保存", reason + "，请处理后重试。输入已保留。")
                        return
                    self._unknown_quote = True
                    self.quote_result.setText("保存结果待确认，请先核对报价记录。")
                    return
                self._saved_quote = (self._signature(), number, specs, price, quantity, name)
                self._saved_customer_id = customer_id
                if name and customer_id is None:
                    try:
                        self._saved_customer_id = get_quote_detail(number,self.order_service.db_path)["customer_id"]
                    except Exception as exc:
                        diagnostics.handled(exc)
                        self.quote_result.setText(f"报价 #{number} 已保存，请先核对关联客户。")
                        return
            self.quote_result.setText(f"报价 #{number} 已保存，可重复复制。")
            if hasattr(self.window(), "refresh_after_write"):
                self.window().record_tab.refresh_records(defer_refresh=True)
            if not copy_text:
                return
            try:
                QApplication.clipboard().setText(self._format_quote_text(specs, price, name, quantity))
                if hasattr(self.window(), "statusBar"):
                    self.window().statusBar().showMessage("报价已复制", 2500)
            except Exception as exc:
                diagnostics.handled(exc)
                self.quote_result.setText(f"报价 #{number} 已保存，输出失败。可直接重试输出。")
        finally:
            self._saving_quote = False
            self._update_quote_actions()

    def _validate_quote(self):
        if not self.current_product_id:
            QMessageBox.warning(self, "提示", "请先在左侧选择机型")
            return False
        if not self.quote_price_spin.check(positive=True) or not self.tax_combo.check():
            return False
        row = self.batch_table.currentRow()
        if row < 0:
            QMessageBox.warning(self, "提示", "请选择一个库存批次")
            return False
        
        # 从表格行的 UserRole 中获取 batch_id
        price_item = self.batch_table.item(row, 0)
        if not price_item:
            return False
        batch_id = price_item.data(Qt.ItemDataRole.UserRole)
        if batch_id is None:
            return False
        
        quote_quantity = self.quote_quantity_spin.value()
        remaining = get_batch_remaining(batch_id)
        
        if remaining < quote_quantity:
            self.quote_quantity_spin.setFocus()
            self.quote_quantity_spin.selectAll()
            QMessageBox.warning(
                self, "库存不足", 
                f"库存不足！\n\n当前批次剩余: {remaining} 台\n本次报价数量: {quote_quantity} 台"
            )
            return False
        
        return True

    def _format_quote_text(self, product, quote_price, customer_name, quote_quantity=1):
        parts = [product.get("series", "")]
        if product.get("cpu"): parts.append(product["cpu"])
        if product.get("ram"): parts.append(product["ram"])
        if product.get("storage"): parts.append(product["storage"])
        if product.get("gpu"): parts.append(product["gpu"])
        if product.get("screen"): parts.append(product["screen"])
        if product.get("note"): parts.append(product["note"])

        spec = " ".join(parts)
        cents = yuan_to_cents(quote_price, strict=True)
        price_text = f"报价: {format_yuan(cents)}"
        if quote_quantity > 1:
            # An approximate unit price need not multiply to the displayed total.
            joiner = " 台，合计 " if cents % 100 else " = "
            price_text += f" × {quote_quantity}{joiner}{format_yuan(cents * quote_quantity)}"
        text = f"{spec}\n{price_text}"
        if customer_name:
            text = f"{customer_name}\n{text}"
        text += f"\n{QUOTE_SIGNATURE}"
        return text
