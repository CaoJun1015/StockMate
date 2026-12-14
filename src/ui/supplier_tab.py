"""供应商管理 Tab"""
from PyQt6.QtWidgets import QWidget, QTableWidgetItem, QMessageBox
from PyQt6.QtCore import QTimer, Qt

from src.models.queries import (
    get_supplier,
    get_supplier_purchase_history,
    get_supplier_reference_counts,
    list_suppliers,
)
from src.services.exceptions import ServiceError
from src.services.party_service import SupplierService
from src.ui.dialogs import CustomerDialog
from src.ui.party_tables import build_party_tables, fill_contacts
from src.ui.utils import refreshing_table
from src.utils.money import format_yuan


class SupplierTab(QWidget):
    """供应商管理 Tab，嵌入 MainWindow"""

    def __init__(self, main_window, parent=None):
        super().__init__(parent)
        self.main = main_window
        self.supplier_table = None
        self.supplier_search = None
        self.supplier_stats_label = None
        self.supplier_history_table = None
        self.supplier_service = SupplierService()
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(250)
        self._search_timer.timeout.connect(self.refresh_supplier_list)
        self._build_ui()

    def _build_ui(self):
        (self.supplier_search, self.supplier_table,
         self.supplier_stats_label, self.supplier_history_table) = build_party_tables(
            self, "上游", "采购历史",
            ['入库日期', '机型', 'CPU', '数量', '购入价', '总金额', '备注'],
            add=self.on_add_supplier, delete=self.on_delete_supplier,
            clicked=self.on_supplier_cell_clicked, timer=self._search_timer,
        )

    def on_supplier_cell_clicked(self, row, col):
        if row < 0:
            self.supplier_stats_label.setText("请选择上游查看采购历史")
            self.supplier_history_table.setRowCount(0)
            return

        sid = int(self.supplier_table.item(row, 0).text())
        supplier_name = self.supplier_table.item(row, 1).text()

        from src.models.finance_queries import list_counterparty_balances
        from src.ui.utils import party_summary
        balance = list_counterparty_balances("supplier", party_id=sid, include_settled=True)
        self.supplier_stats_label.setWordWrap(True)
        rows = get_supplier_purchase_history(sid)

        total_amount = 0
        with refreshing_table(self.supplier_history_table, 0):
            self.supplier_history_table.setRowCount(len(rows))
            for i, r in enumerate(rows):
                price = r.get("purchase_price_cents", 0) or 0
                quantity = r.get("quantity", 0) or 0
                total_amount += price * quantity
                self.supplier_history_table.setItem(i, 0, QTableWidgetItem(r.get("date") or ""))
                self.supplier_history_table.item(i,0).setData(Qt.ItemDataRole.UserRole, rows[i]["id"])
                self.supplier_history_table.setItem(i, 1, QTableWidgetItem(r.get("series") or ""))
                self.supplier_history_table.setItem(i, 2, QTableWidgetItem(r.get("cpu") or ""))
                self.supplier_history_table.setItem(i, 3, QTableWidgetItem(str(quantity)))
                self.supplier_history_table.setItem(i, 4, QTableWidgetItem(format_yuan(price)))
                self.supplier_history_table.setItem(i, 5, QTableWidgetItem(format_yuan(price * quantity)))
                self.supplier_history_table.setItem(i, 6, QTableWidgetItem(r.get("remark") or ""))
            if not hasattr(self.supplier_history_table, "browse"):
                self.supplier_history_table.resizeColumnsToContents()

        self.supplier_stats_label.setText(
            f"上游: {supplier_name} | 总批次数: {len(rows)} | "
            f"总金额: {format_yuan(total_amount)}\n" + party_summary(balance[0] if balance else None, False)
        )

    def refresh_supplier_list(self):
        keyword = self.supplier_search.text().strip()
        fill_contacts(self.supplier_table, list_suppliers(keyword))
        self.on_supplier_cell_clicked(self.supplier_table.currentRow(), 0)

    def on_add_supplier(self):
        dlg = CustomerDialog(self)
        dlg.setWindowTitle("新增上游")
        if dlg.exec():
            data = dlg.get_data()
            if not data["name"]:
                QMessageBox.warning(self, "提示", "上游名称不能为空")
                return
            try:
                supplier_id = self.supplier_service.create(**data)
            except ServiceError as exc:
                QMessageBox.warning(self, "新增失败", str(exc))
                return
            self.main.statusBar().showMessage("上游资料已保存", 2500)
            self.refresh_supplier_list()

    def on_edit_supplier_from_table(self):
        row = self.supplier_table.currentRow()
        if row < 0:
            return
        sid = int(self.supplier_table.item(row, 0).text())
        supplier = get_supplier(sid)
        if not supplier:
            QMessageBox.warning(self, "提示", "上游不存在或已删除")
            self.refresh_supplier_list()
            return
        current = {
            "name": supplier["name"] or "",
            "wechat": supplier["wechat"] or "",
            "qq": supplier["qq"] or "",
            "phone": supplier["phone"] or "",
            "note": supplier["note"] or "",
        }
        dlg = CustomerDialog(self, current)
        dlg.setWindowTitle("编辑上游")
        if dlg.exec():
            data = dlg.get_data()
            if not data["name"]:
                return
            try:
                self.supplier_service.update(sid, **data)
            except ServiceError as exc:
                QMessageBox.warning(self, "编辑失败", str(exc))
                return
            self.main.statusBar().showMessage("上游资料已保存", 2500)
            self.refresh_supplier_list()

    def on_delete_supplier(self):
        row = self.supplier_table.currentRow()
        if row < 0:
            QMessageBox.warning(self, "提示", "请先选择一个上游")
            return
        sid = int(self.supplier_table.item(row, 0).text())
        name = self.supplier_table.item(row, 1).text()
        references = get_supplier_reference_counts(sid)
        batch_count = references["batches"]
        payment_count = references["payments"]
        if batch_count > 0 or payment_count > 0:
            reply = QMessageBox.question(
                self, "确认删除",
                f"上游「{name}」有 {batch_count} 条关联批次和 {payment_count} 条付款记录。\n\n"
                "删除后上游将从工作列表隐藏，采购与付款历史仍会保留。\n确定继续？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
            )
        else:
            reply = QMessageBox.question(
                self, "确认删除", f"确定删除上游「{name}」？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
            )
        if reply == QMessageBox.StandardButton.Yes:
            try:
                self.supplier_service.delete(sid)
            except ServiceError as exc:
                QMessageBox.warning(self, "删除失败", str(exc))
                return
            self.refresh_supplier_list()
            self.main.record_tab.refresh_records()
