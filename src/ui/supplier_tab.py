"""供应商管理 Tab"""
from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout,
    QTableWidget, QTableWidgetItem, QPushButton, QLabel,
    QLineEdit, QGroupBox, QMessageBox, QAbstractItemView,
)
from PyQt6.QtCore import QTimer

from src.models.queries import (
    get_supplier,
    get_supplier_reference_counts,
    list_suppliers,
)
from src.services.exceptions import ServiceError
from src.services.party_service import SupplierService
from src.ui.dialogs import CustomerDialog
from src.ui.party_restore import restore_party_dialog
from src.ui.tables import show_created
from src.ui.utils import refreshing_table
from src.ui.diagnostic_dialog import refreshed
from src.ui.party_history import PartyHistory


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
        layout = QVBoxLayout(self)

        btn_row = QHBoxLayout()
        add_btn = QPushButton("+ 新增上游")
        add_btn.setObjectName("primaryBtn")
        add_btn.clicked.connect(self.on_add_supplier)
        del_btn = QPushButton("归档上游")
        del_btn.setObjectName("dangerBtn")
        del_btn.clicked.connect(self.on_delete_supplier)
        btn_row.addWidget(add_btn)
        btn_row.addWidget(del_btn)
        restore = QPushButton("恢复原档案…")
        restore.clicked.connect(lambda: restore_party_dialog(self, self.supplier_service))
        btn_row.addWidget(restore)
        self.refresh_button = QPushButton("刷新")
        self.refresh_button.setObjectName("ghostBtn")
        self.refresh_button.clicked.connect(self.refresh_supplier_list)
        btn_row.addWidget(self.refresh_button)
        btn_row.addStretch()

        self.supplier_search = QLineEdit()
        self.supplier_search.setObjectName("globalSearch")
        self.supplier_search.setPlaceholderText("搜索上游...")
        self.supplier_search.textChanged.connect(lambda: self._search_timer.start())
        btn_row.addWidget(self.supplier_search)
        layout.addLayout(btn_row)

        self.supplier_table = QTableWidget()
        self.supplier_table.setAlternatingRowColors(True)
        self.supplier_table.setColumnCount(6)
        self.supplier_table.setHorizontalHeaderLabels(["ID", "名称", "微信", "QQ", "电话", "备注"])
        self.supplier_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.supplier_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.supplier_table.setColumnHidden(0, True)
        self.supplier_table.horizontalHeader().setStretchLastSection(True)
        layout.addWidget(self.supplier_table)

        history_group = QGroupBox("采购历史")
        history_layout = QVBoxLayout(history_group)

        self.supplier_stats_label = QLabel("请选择上游查看采购历史")
        self.supplier_stats_label.setObjectName("summaryLabel")
        history_layout.addWidget(self.supplier_stats_label)

        self.supplier_history_table = QTableWidget()
        self.supplier_history_table.setAlternatingRowColors(True)
        self.supplier_history_table.setColumnCount(7)
        self.supplier_history_table.setHorizontalHeaderLabels(["入库日期", "机型", "CPU", "数量", "购入价", "总金额", "备注"])
        self.supplier_history_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.supplier_history_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.supplier_history_table.horizontalHeader().setStretchLastSection(True)
        history_layout.addWidget(self.supplier_history_table)

        layout.addWidget(history_group)
        self.history = PartyHistory("supplier", self.supplier_table, self.supplier_stats_label,
                                    self.supplier_history_table, self.supplier_service.db_path)

    def invalidate_refresh(self):
        self.supplier_table.setRowCount(0)
        self.history.clear("上游列表读取失败，请点击刷新重试。")

    @refreshed
    def refresh_supplier_list(self):
        self._search_timer.stop()
        keyword = self.supplier_search.text().strip()
        suppliers = list_suppliers(keyword, self.supplier_service.db_path)
        with refreshing_table(self.supplier_table, key_column=0):
            self.supplier_table.setRowCount(len(suppliers))
            for i, s in enumerate(suppliers):
                self.supplier_table.setItem(i, 0, QTableWidgetItem(str(s["id"])))
                self.supplier_table.setItem(i, 1, QTableWidgetItem(s["name"]))
                self.supplier_table.setItem(i, 2, QTableWidgetItem(s.get("wechat", "")))
                self.supplier_table.setItem(i, 3, QTableWidgetItem(s.get("qq", "")))
                self.supplier_table.setItem(i, 4, QTableWidgetItem(s.get("phone", "")))
                self.supplier_table.setItem(i, 5, QTableWidgetItem(s.get("note", "")))
            if not hasattr(self.supplier_table, "browse"):
                self.supplier_table.resizeColumnsToContents()

        self.history.refresh()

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
            show_created(self, "上游", supplier_id, self.supplier_table, self.supplier_search,
                         self.refresh_supplier_list)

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
                self, "确认归档",
                f"上游「{name}」有 {batch_count} 条关联批次和 {payment_count} 条付款记录。\n\n"
                "归档后上游将从工作列表隐藏，采购与付款历史仍会保留。\n确定继续？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
            )
        else:
            reply = QMessageBox.question(
                self, "确认归档", f"确定归档上游「{name}」？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
            )
        if reply == QMessageBox.StandardButton.Yes:
            try:
                self.supplier_service.delete(sid)
            except ServiceError as exc:
                QMessageBox.warning(self, "归档失败", str(exc))
                return
            self.refresh_supplier_list()
            self.main.refresh_after_write()
