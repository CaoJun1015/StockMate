"""Five-page operating-finance workspace for v1.16."""

from __future__ import annotations

from datetime import date

from PyQt6.QtCore import QDate, Qt, pyqtSignal
from PyQt6.QtGui import QColor
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QComboBox, QCheckBox,
    QDateEdit,
    QDialog,
    QFileDialog,
    QGridLayout, QHeaderView,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from uuid import uuid4

from src import diagnostics
from src.ui.document_submission import guarded_action, refresh_saved_document, submit_document
from src.ui.diagnostic_dialog import tracked, refreshed
from src.models.finance_queries import (
    finance_workspace_snapshot,
    get_operating_entry_detail,
    get_profit_report,
    list_finance_categories,
    list_operating_entries,
)
from src.models.queries import get_payment_detail, list_customers, list_suppliers
from src.services.exceptions import ServiceError, ValidationError
from src.services.finance_service import FinanceService
from src.services.payment_service import PaymentService
from src.ui.finance_dialogs import (
    AdjustmentDialog,
    FinanceSetupDialog,
    ManualEntryDialog,
    TransferDialog,
)
from src.ui.daily_flow import DailyFlow
from src.ui.tables import bind_current_row, dates, restore_key, retire_row_buttons
from src.ui.payment_flow import run_payment, show_receipt
from src.ui.display_labels import EVENT_LABELS, format_source_label
from src.ui.utils import NumericTableWidgetItem, refreshing_table
from src.utils.excel_export import export_finance_to_excel
from src.utils.money import format_yuan, yuan_to_cents


def _entry_status(status):
    return {"normal": "有效", "reversed": "已冲销", "corrected": "更正记录",
            "reversal": "冲销记录"}.get(status, status)


class FinanceTab(QWidget):
    data_changed = pyqtSignal()

    def __init__(self, parent=None, *, db_path=None):
        super().__init__(parent)
        self.refresh_related = None
        self.db_path = db_path
        self.finance_service = FinanceService(db_path)
        self.payment_service = PaymentService(db_path)
        self._build_ui()

    @staticmethod
    def _table(headers):
        table = QTableWidget()
        table.setColumnCount(len(headers))
        table.setHorizontalHeaderLabels(headers)
        table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        bind_current_row(table)
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.setAlternatingRowColors(True)
        table.horizontalHeader().setStretchLastSection(True)
        return table

    def _build_ui(self):
        root = QVBoxLayout(self)
        self._requires_data = []
        self.refresh_error = QPushButton("财务数据读取失败，已暂停本页操作。点击重新加载全部财务数据")
        self.refresh_error.clicked.connect(self.refresh)
        self.refresh_error.hide()
        root.addWidget(self.refresh_error)
        self.setup_banner = QWidget()
        setup_layout = QHBoxLayout(self.setup_banner)
        self.setup_label = QLabel("经营记账尚未启用，业务写操作将被保护。")
        self.setup_button = QPushButton("启用经营记账")
        self.setup_button.setObjectName("primaryBtn")
        self.setup_button.clicked.connect(self._setup_finance)
        setup_layout.addWidget(self.setup_label)
        setup_layout.addStretch()
        setup_layout.addWidget(self.setup_button)
        root.addWidget(self.setup_banner)

        daily = QPushButton("每日业务流水")
        daily.setObjectName("primaryBtn")
        daily.clicked.connect(lambda: DailyFlow(self, self.db_path).exec())
        root.addWidget(daily, 0, Qt.AlignmentFlag.AlignRight)
        self.section_tabs = QTabWidget()
        root.addWidget(self.section_tabs)
        self._build_dashboard_page()
        self._build_daily_page()
        self._build_counterparty_page()
        self._build_profit_page()
        self._build_audit_page()
        # MainWindow aliases remain for one local compatibility cycle.
        self.payment_flow_table = self.daily_table
        self.refresh_payable_btn = self.refresh_receivable_btn
        self.refresh_flow_btn = QPushButton("刷新", self)
        self.refresh_flow_btn.clicked.connect(self.refresh)
        self.refresh_flow_btn.hide()

    def _build_dashboard_page(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        filters = QHBoxLayout()
        self.dashboard_from = QDateEdit(QDate.currentDate().addMonths(-1))
        self.dashboard_from.setCalendarPopup(True)
        self.dashboard_to = QDateEdit(QDate.currentDate())
        self.dashboard_to.setCalendarPopup(True)
        refresh = QPushButton("刷新")
        refresh.clicked.connect(self._dashboard_range)
        export = QPushButton("导出财务 Excel")
        self._requires_data.append(export)
        export.clicked.connect(self._export_excel)
        filters.addWidget(QLabel("期间："))
        filters.addWidget(self.dashboard_from)
        filters.addWidget(QLabel("至"))
        filters.addWidget(self.dashboard_to)
        dates(filters, self.dashboard_from, self.dashboard_to, self._dashboard_range)
        filters.addWidget(refresh)
        filters.addWidget(export)
        filters.addStretch()
        layout.addLayout(filters)
        grid = QGridLayout()
        cards = (
            ("funds", "资金总额"),
            ("receivable", "客户应收"),
            ("customer_advance", "客户预收"),
            ("payable", "供应商应付"),
            ("supplier_advance", "供应商预付"),
            ("sales", "期间销售"),
            ("gross_profit", "毛利润"),
            ("expense", "期间费用"),
            ("net_profit", "净利润"),
            ("cash_change", "资金净变化"),
        )
        self.dashboard_cards = {}
        for index, (key, title) in enumerate(cards):
            box = QWidget()
            box_layout = QVBoxLayout(box)
            title_label = QLabel(title)
            value = QLabel("¥0.00")
            value.setObjectName("summaryLabel")
            value.setStyleSheet("font-size: 20px; font-weight: 700;")
            box_layout.addWidget(title_label)
            box_layout.addWidget(value)
            grid.addWidget(box, index // 5, index % 5)
            self.dashboard_cards[key] = value
        layout.addLayout(grid)
        layout.addStretch()
        self.section_tabs.addTab(page, "经营总览")

    def _build_daily_page(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        toolbar = QHBoxLayout()
        for text, handler, style in (
            ("记收入", lambda: self._manual_entry("income"), "primaryBtn"),
            ("记费用", lambda: self._manual_entry("expense"), "warningBtn"),
            ("账户转账", self._transfer, "ghostBtn"),
            ("资金调整", lambda: self._adjust(False), "ghostBtn"),
            ("账户核对", lambda: self._adjust(True), "ghostBtn"),
            ("新增账户", self._add_account, "ghostBtn"),
            ("停用/启用账户", self._toggle_account, "ghostBtn"),
            ("新增分类", self._add_category, "ghostBtn"),
            ("停用/启用分类", self._toggle_category, "ghostBtn"),
        ):
            button = QPushButton(text)
            button.setObjectName(style)
            button.clicked.connect(handler)
            self._requires_data.append(button)
            toolbar.addWidget(button)
        toolbar.addStretch()
        layout.addLayout(toolbar)
        self.accounts_table = self._table(["账户", "余额", "状态"])
        self.accounts_table.setMaximumHeight(180)
        layout.addWidget(self.accounts_table)
        self.daily_table = self._table(
            ["ID", "日期", "类型", "对象", "资金变化", "状态", "备注"]
        )
        self.daily_table.setColumnHidden(0, True)
        self.daily_from = QDateEdit(self.dashboard_from.date())
        self.daily_to = QDateEdit(self.dashboard_to.date())
        daily_filters = QHBoxLayout()
        for field in (self.daily_from, self.daily_to):
            field.setCalendarPopup(True)
            daily_filters.addWidget(field)
        dates(daily_filters, self.daily_from, self.daily_to, self._refresh_daily)
        self.daily_from.dateChanged.connect(self._refresh_daily)
        self.daily_to.dateChanged.connect(self._refresh_daily)
        daily_filters.addStretch()
        layout.addLayout(daily_filters)

        layout.addWidget(self.daily_table)
        self.section_tabs.addTab(page, "日常收支")

    def _build_counterparty_page(self):
        page = QWidget()
        layout = QGridLayout(page)
        customer_header = QHBoxLayout()
        customer_header.addWidget(QLabel("客户应收 / 预收"))
        customer_header.addStretch()
        receive = QPushButton("选择客户收款")
        receive.clicked.connect(lambda: self._choose_party(True))
        customer_header.addWidget(receive)
        layout.addLayout(customer_header, 0, 0)
        supplier_header = QHBoxLayout()
        supplier_header.addWidget(QLabel("供应商应付 / 预付"))
        supplier_header.addStretch()
        self.include_settled = QCheckBox("显示已结清")
        self.include_settled.toggled.connect(self._refresh_counterparties)
        customer_header.insertWidget(2, self.include_settled)
        pay = QPushButton("选择供应商付款")
        pay.clicked.connect(lambda: self._choose_party(False))
        self._requires_data.extend((receive, pay))
        supplier_header.addWidget(pay)
        self.refresh_receivable_btn = QPushButton("刷新")
        self.refresh_receivable_btn.setObjectName("ghostBtn")
        self.refresh_receivable_btn.setToolTip("刷新全部财务数据，保留各页筛选条件")
        self.refresh_receivable_btn.clicked.connect(self.refresh)
        supplier_header.addWidget(self.refresh_receivable_btn)
        layout.addLayout(supplier_header, 2, 0)
        self.receivable_table = self._table(
            ["客户", "未结金额", "可用预收", "净往来", "状态", "未结订单", "账龄", "联系方式", "操作"]
        )
        self.payable_table = self._table(
            ["供应商", "未结金额", "可用预付", "净往来", "状态", "未结批次", "账龄", "联系方式", "操作"]
        )
        for table in (self.receivable_table, self.payable_table):
            header = table.horizontalHeader()
            header.setStretchLastSection(False)
            header.setSectionResizeMode(7, QHeaderView.ResizeMode.Stretch)
            table.setColumnWidth(0, 164)
            for column in (1, 2, 3):
                table.setColumnWidth(column, 134)
            table.setColumnWidth(5, 84)
            table.setColumnWidth(6, 80)
            table.setColumnWidth(8, 84)
            table.verticalHeader().setDefaultSectionSize(36)
        layout.addWidget(self.receivable_table, 1, 0)
        layout.addWidget(self.payable_table, 3, 0)
        self.section_tabs.addTab(page, "应收应付")

    def _build_profit_page(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        filters = QHBoxLayout()
        self.profit_from = QDateEdit(QDate.currentDate().addMonths(-1))
        self.profit_from.setCalendarPopup(True)
        self.profit_to = QDateEdit(QDate.currentDate())
        self.profit_to.setCalendarPopup(True)
        self.profit_group = QComboBox()
        self.profit_group.addItem("报价单", "quote")
        self.profit_group.addItem("客户", "customer")
        self.profit_group.addItem("型号", "product")
        self.profit_group.addItem("月份", "month")
        query = QPushButton("查询")
        query.clicked.connect(self._refresh_profit)
        filters.addWidget(QLabel("日期："))
        filters.addWidget(self.profit_from)
        filters.addWidget(QLabel("至"))
        filters.addWidget(self.profit_to)
        dates(filters, self.profit_from, self.profit_to, self._refresh_profit)
        filters.addWidget(QLabel("分组："))
        filters.addWidget(self.profit_group)
        filters.addWidget(query)
        filters.addStretch()
        layout.addLayout(filters)
        self.profit_table = self._table(
            ["对象", "销售额", "商品成本", "毛利润", "费用", "其他收入", "净利润"]
        )
        layout.addWidget(self.profit_table)
        self.profit_summary = QLabel()
        self.profit_summary.setObjectName("summaryLabel")
        layout.addWidget(self.profit_summary)
        self.section_tabs.addTab(page, "利润分析")

    def _build_audit_page(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        filters = QHBoxLayout()
        self.audit_from = QDateEdit(QDate.currentDate().addMonths(-3))
        self.audit_from.setCalendarPopup(True)
        self.audit_to = QDateEdit(QDate.currentDate())
        self.audit_to.setCalendarPopup(True)
        self.audit_event = QComboBox()
        self.audit_event.addItem("全部业务", None)
        for key, label in EVENT_LABELS.items():
            self.audit_event.addItem(label, key)
        self.audit_status = QComboBox()
        self.audit_status.addItem("全部状态", None)
        self.audit_status.addItem("正常", "normal")
        self.audit_status.addItem("已冲销", "reversed")
        self.audit_status.addItem("冲销记录", "reversal")
        self.audit_status.addItem("更正记录", "corrected")
        self.audit_entity_id = QLineEdit()
        self.audit_entity_id.setPlaceholderText("业务实体 ID")
        self.audit_keyword = QLineEdit()
        self.audit_keyword.returnPressed.connect(self._refresh_audit)
        self.audit_keyword.setPlaceholderText("客户、供应商、备注或原因")
        query = QPushButton("查询")
        query.clicked.connect(self._refresh_audit)
        void = QPushButton("作废手工账")
        void.clicked.connect(self._void_selected_entry)
        correct = QPushButton("更正收付款")
        self._requires_data.extend((void, correct))
        correct.clicked.connect(self._correct_selected_payment)
        filters.addWidget(self.audit_from)
        filters.addWidget(QLabel("至"))
        filters.addWidget(self.audit_to)
        dates(filters, self.audit_from, self.audit_to, self._refresh_audit)
        filters.addWidget(self.audit_event)
        filters.addWidget(self.audit_status)
        filters.addWidget(self.audit_entity_id)
        filters.addWidget(self.audit_keyword)
        filters.addWidget(query)
        filters.addWidget(void)
        filters.addWidget(correct)
        layout.addLayout(filters)
        self.audit_table = self._table(
            ["ID", "日期", "业务环节", "来源", "关联对象", "总额", "状态", "原因/备注"]
        )
        self.audit_table.setColumnHidden(0, True)

        layout.addWidget(self.audit_table)
        layout.addWidget(QLabel("双击记录查看平衡分录、业务来源及关联对象。"))
        self.section_tabs.addTab(page, "流水审计")

    @staticmethod
    def _range(first, last):
        return dict(date_from=first.date().toString("yyyy-MM-dd"),
                    date_to=last.date().toString("yyyy-MM-dd"))

    def _profit_filters(self):
        return dict(**self._range(self.profit_from, self.profit_to),
                    group_by=self.profit_group.currentData())

    def _audit_filters(self):
        return dict(**self._range(self.audit_from, self.audit_to),
                    event_type=self.audit_event.currentData(), status=self.audit_status.currentData(),
                    source_id=self.audit_entity_id.text().strip() or None,
                    keyword=self.audit_keyword.text().strip())

    def _clear_finance(self):
        for table in (self.receivable_table, self.payable_table):
            retire_row_buttons(table)
        for table in (self.accounts_table, self.daily_table, self.receivable_table,
                      self.payable_table, self.profit_table, self.audit_table):
            table.setRowCount(0)
        for label in self.dashboard_cards.values():
            label.setText("—")
        self.profit_summary.clear()

    def invalidate_refresh(self):
        self._clear_finance()
        self.setup_banner.hide()
        self.refresh_error.show()
        for button in self._requires_data:
            button.setEnabled(False)

    @refreshed
    def refresh(self):
        data = finance_workspace_snapshot(
            self.db_path, dashboard=self._range(self.dashboard_from, self.dashboard_to),
            daily=self._range(self.daily_from, self.daily_to), profit=self._profit_filters(),
            audit=self._audit_filters(), include_settled=self.include_settled.isChecked(),
        )
        state = data["state"]
        self.setup_banner.setVisible(not state["enabled"])
        self.section_tabs.setEnabled(state["enabled"])
        if not state["enabled"]:
            self._clear_finance()
            self.setup_label.setText(
                "经营记账尚未启用："
                f"待建立期初应收 {format_yuan(state['opening_receivable_cents'])}，"
                f"期初应付 {format_yuan(state['opening_payable_cents'])}。"
            )
        else:
            self._show_dashboard(data["dashboard"])
            self._show_accounts(data["accounts"])
            self._fill_entry_table(self.daily_table, data["daily"], audit=False)
            self._show_counterparties(data)
            self._show_profit(data["profit"])
            self._fill_entry_table(self.audit_table, data["audit"], audit=True)
        self.refresh_error.hide()
        for button in self._requires_data:
            button.setEnabled(True)

    def _dashboard_range(self):
        from PyQt6.QtCore import QSignalBlocker
        with QSignalBlocker(self.daily_from), QSignalBlocker(self.daily_to):
            self.daily_from.setDate(self.dashboard_from.date())
            self.daily_to.setDate(self.dashboard_to.date())
        self.refresh()

    def _show_dashboard(self, data):
        for key, label in self.dashboard_cards.items():
            label.setText(format_yuan(data[f"{key}_cents"], decimals=2))
        color = "#388E3C" if data["net_profit_cents"] >= 0 else "#D32F2F"
        self.dashboard_cards["net_profit"].setStyleSheet(
            f"font-size: 20px; font-weight: 700; color: {color};"
        )

    def _show_accounts(self, rows):
        with refreshing_table(self.accounts_table, key_column=0):
            self.accounts_table.setRowCount(len(rows))
            for index, row in enumerate(rows):
                item = QTableWidgetItem(row["name"])
                item.setData(Qt.ItemDataRole.UserRole, row["id"])
                self.accounts_table.setItem(index, 0, item)
                self.accounts_table.setItem(
                    index, 1, NumericTableWidgetItem(
                        format_yuan(row["balance_cents"], decimals=2), row["balance_cents"]
                    )
                )
                self.accounts_table.setItem(
                    index, 2, QTableWidgetItem("正常" if row["is_active"] else "已停用")
                )

    @refreshed
    def _refresh_daily(self):
        if not self.refresh_error.isHidden():
            return self.refresh()
        rows = list_operating_entries(limit=None, db_path=self.db_path,
                                      **self._range(self.daily_from, self.daily_to))
        self._fill_entry_table(self.daily_table, rows, audit=False)

    def _refresh_counterparties(self):
        self.refresh()

    def _show_counterparties(self, data):
        for kind, table, handler, label in (
            ("customer", self.receivable_table, self._receive, "收款"),
            ("supplier", self.payable_table, self._pay, "付款"),
        ):
            rows = data[kind]
            retire_row_buttons(table)
            with refreshing_table(table, key_column=0):
                table.setRowCount(len(rows))
                for i, row in enumerate(rows):
                    name = QTableWidgetItem(f"{row['name']} #{row['id']}")
                    name.setData(Qt.ItemDataRole.UserRole, row["id"])
                    table.setItem(i, 0, name)
                    for col, field in enumerate(("open_cents", "advance_cents", "balance_cents"), 1):
                        value = row[field]
                        item = NumericTableWidgetItem(format_yuan(value, decimals=2), value)
                        item.setToolTip(item.text())
                        item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                        if col == 3 and value:
                            item.setForeground(QColor("#B45309" if value > 0 else "#167047"))
                        table.setItem(i, col, item)
                    table.setItem(i, 4, QTableWidgetItem(row["status"]))
                    count = row["open_item_count"]
                    table.setItem(i, 5, NumericTableWidgetItem(count, count))
                    oldest = row["oldest_open_date"]
                    age = max((date.today() - date.fromisoformat(oldest)).days, 0) if oldest else -1
                    table.setItem(i, 6, NumericTableWidgetItem(f"{age} 天" if age >= 0 else "—", age))
                    table.setItem(i, 7, QTableWidgetItem(" | ".join(filter(None, (row["wechat"], row["phone"])))))
                    button = QPushButton(label)
                    button.clicked.connect(
                        lambda _, pid=row["id"], source=table, action=handler:
                        self._open_payment(source, pid, action)
                    )
                    table.setCellWidget(i, 8, button)

    def _open_payment(self, table, party_id, action):
        # A cell widget can take focus without moving the table highlight.
        if self.refresh_error.isHidden() and restore_key(table, party_id):
            action(party_id)

    @refreshed
    def _refresh_profit(self):
        if not self.refresh_error.isHidden():
            return self.refresh()
        self._show_profit(get_profit_report(db_path=self.db_path, **self._profit_filters()))

    def _show_profit(self, rows):
        totals = {
            "sales_cents": 0,
            "cogs_cents": 0,
            "expense_cents": 0,
            "other_income_cents": 0,
        }
        with refreshing_table(self.profit_table, key_column=0):
            self.profit_table.setRowCount(len(rows))
            for index, row in enumerate(rows):
                gross = row["sales_cents"] - row["cogs_cents"]
                net = gross - row["expense_cents"] + row["other_income_cents"]
                values = (
                    (row["label"] or str(row["group_key"]), None),
                    (format_yuan(row["sales_cents"]), row["sales_cents"]),
                    (format_yuan(row["cogs_cents"]), row["cogs_cents"]),
                    (format_yuan(gross), gross),
                    (format_yuan(row["expense_cents"]), row["expense_cents"]),
                    (format_yuan(row["other_income_cents"]), row["other_income_cents"]),
                    (format_yuan(net), net),
                )
                for column, (value, sort_value) in enumerate(values):
                    item = QTableWidgetItem(value) if sort_value is None else NumericTableWidgetItem(value, sort_value)
                    if column == 0:
                        item.setData(Qt.ItemDataRole.UserRole, (self.profit_group.currentData(), row["group_key"]))
                    self.profit_table.setItem(index, column, item)
                for key in totals:
                    totals[key] += row[key]
        gross = totals["sales_cents"] - totals["cogs_cents"]
        net = gross - totals["expense_cents"] + totals["other_income_cents"]
        self.profit_summary.setText(
            f"销售 {format_yuan(totals['sales_cents'])}　"
            f"毛利润 {format_yuan(gross)}　净利润 {format_yuan(net)}"
        )

    @refreshed
    def _refresh_audit(self):
        if not self.refresh_error.isHidden():
            return self.refresh()
        rows = list_operating_entries(limit=None, db_path=self.db_path, **self._audit_filters())
        self._fill_entry_table(self.audit_table, rows, audit=True)

    def _fill_entry_table(self, table, rows, *, audit):
        with refreshing_table(table, key_column=0):
            table.setRowCount(len(rows))
            for index, row in enumerate(rows):
                name = row.get("customer_name") or row.get("supplier_name") or ""
                if audit:
                    values = (
                        str(row["id"]), row["entry_date"],
                        EVENT_LABELS.get(row["event_type"], row["event_type"]),
                        format_source_label(row["source_type"], row.get("source_id")),
                        name, format_yuan(row["debit_total_cents"], decimals=2), _entry_status(row["status"]),
                        row.get("reason") or row.get("remark") or "",
                    )
                    amount_column = 5
                    amount_value = row["debit_total_cents"]
                else:
                    values = (
                        str(row["id"]), row["entry_date"],
                        EVENT_LABELS.get(row["event_type"], row["event_type"]),
                        name, format_yuan(row["cash_change_cents"], decimals=2), _entry_status(row["status"]),
                        row.get("remark") or "",
                    )
                    amount_column = 4
                    amount_value = row["cash_change_cents"]
                for column, value in enumerate(values):
                    item = NumericTableWidgetItem(value, amount_value) if column == amount_column else QTableWidgetItem(str(value))
                    table.setItem(index, column, item)

    def _setup_finance(self):
        dialog = FinanceSetupDialog(self, db_path=self.db_path)
        if not dialog.exec():
            return
        data = dialog.get_data()
        accounts = [
            {
                "name": row["name"],
                "opening_balance_cents": yuan_to_cents(row["opening_yuan"]),
            }
            for row in data["accounts"]
        ]
        try:
            self.finance_service.initialize_finance(data["enabled_at"], accounts)
        except ServiceError as exc:
            QMessageBox.warning(self, "启用失败", str(exc))
            return
        self._changed("经营记账已启用")

    def _post_form(self, dialog, kind, message):
        from src.ui.payment_flow import check_spending
        from src.services.funds import preview_funds
        from src.ui.inputs import guard_inputs
        guard_inputs(dialog)
        writes = {"expense": self.finance_service.record_expense,
                  "income": self.finance_service.record_income,
                  "transfer": self.finance_service.transfer,
                  "adjust": self.finance_service.adjust_account,
                  "reconcile": self.finance_service.reconcile_account}
        operation_id = uuid4().hex
        while dialog.exec():
            data = dialog.get_data()
            amount = yuan_to_cents(data.pop("amount"), strict=True)
            funds = {}
            try:
                if kind != "income":
                    adjustment = kind in ("adjust", "reconcile")
                    account_id = data["from_account_id" if kind == "transfer" else "account_id"]
                    impact = preview_funds(self.db_path, account_id, amount if adjustment else -amount,
                                           actual=kind == "reconcile")
                    funds = check_spending(self, impact, adjustment=adjustment)
                    if funds is None:
                        continue
                if kind == "reconcile":
                    writes[kind](actual_balance_cents=amount, **data, **funds)
                else:
                    data["delta_cents" if kind == "adjust" else "amount_cents"] = amount
                    submit_document(self, writes[kind], operation_id=operation_id, **data, **funds)
            except ValidationError as exc:
                QMessageBox.warning(self, "请核对输入", str(exc))
                dialog.amount_spin.setFocus()
                continue
            except ServiceError as exc:
                QMessageBox.warning(self, "提交失败", str(exc))
                return
            self._changed(message, saved_document=True)
            return

    def _manual_entry(self, kind):
        self._post_form(ManualEntryDialog(kind, self, db_path=self.db_path), kind, "记录已保存")

    def _transfer(self):
        self._post_form(TransferDialog(self, db_path=self.db_path), "transfer", "账户转账已保存")

    def _adjust(self, reconcile):
        self._post_form(AdjustmentDialog(self, db_path=self.db_path, reconcile=reconcile),
                        "reconcile" if reconcile else "adjust", "资金账户已更新")

    def _add_account(self):
        name, ok = QInputDialog.getText(self, "新增账户", "账户名称：")
        if not ok:
            return
        try:
            self.finance_service.create_account(name)
        except ServiceError as exc:
            QMessageBox.warning(self, "新增账户失败", str(exc))
            return
        self._changed("账户已新增")

    def _toggle_account(self):
        row = self.accounts_table.currentRow()
        if row < 0:
            QMessageBox.warning(self, "提示", "请先选择资金账户")
            return
        item = self.accounts_table.item(row, 0)
        account_id = item.data(Qt.ItemDataRole.UserRole)
        active = self.accounts_table.item(row, 2).text() == "正常"
        try:
            self.finance_service.update_account(
                account_id,
                name=item.text(),
                is_active=not active,
            )
        except ServiceError as exc:
            QMessageBox.warning(self, "更新账户失败", str(exc))
            return
        self._changed("账户状态已更新")

    def _add_category(self):
        kind, ok = QInputDialog.getItem(
            self, "新增分类", "类型：", ["费用", "收入"], editable=False
        )
        if not ok:
            return
        name, ok = QInputDialog.getText(self, "新增分类", "分类名称：")
        if not ok:
            return
        try:
            self.finance_service.create_category(
                name, "expense" if kind == "费用" else "income"
            )
        except (ServiceError, Exception) as exc:
            QMessageBox.warning(self, "新增分类失败", str(exc))
            return
        self._changed("分类已新增")

    def _toggle_category(self):
        rows = list_finance_categories(
            include_inactive=True, db_path=self.db_path
        )
        labels = [
            f"{'费用' if row['kind']=='expense' else '收入'} / {row['name']} / "
            f"{'正常' if row['is_active'] else '已停用'}"
            for row in rows
        ]
        selected, ok = QInputDialog.getItem(
            self, "分类状态", "选择分类：", labels, editable=False
        )
        if not ok:
            return
        row = rows[labels.index(selected)]
        try:
            self.finance_service.update_category(
                row["id"],
                name=row["name"],
                is_active=not row["is_active"],
            )
        except ServiceError as exc:
            QMessageBox.warning(self, "更新分类失败", str(exc))
            return
        self._changed("分类状态已更新")

    def _choose_party(self, customer):
        # A zero balance must not make a first advance impossible to enter.
        parties = (list_customers if customer else list_suppliers)(db_path=self.db_path)
        label = "客户" if customer else "供应商"
        choices = {f"{p['name']} · #{p['id']}": p["id"] for p in parties}
        if not choices:
            QMessageBox.information(self, "没有可选记录", f"请先建立{label}档案。")
            return
        chosen, ok = QInputDialog.getItem(self, f"选择{label}", "请核对名称与编号", list(choices), 0, False)
        if ok:
            (self._receive if customer else self._pay)(choices[chosen])

    @tracked("receipt_payment", query=False)
    def _receive(self, customer_id):
        run_payment(self, self.payment_service, self._refresh_related_views,
                    customer=True, owner_id=customer_id)

    @tracked("supplier_payment", query=False)
    def _pay(self, supplier_id):
        run_payment(self, self.payment_service, self._refresh_related_views,
                    customer=False, owner_id=supplier_id)

    def _selected_entry_id(self):
        table = (
            self.audit_table
            if self.section_tabs.currentIndex() == 4
            else self.daily_table
        )
        row = table.currentRow()
        if row < 0:
            return None
        return int(table.item(row, 0).text())

    def _show_entry_detail(self, table=None):
        if table is None:
            table = self.sender()
        row = table.currentRow()
        if row < 0:
            return
        detail = get_operating_entry_detail(
            int(table.item(row, 0).text()), self.db_path
        )
        if not detail:
            return
        lines = [
            f"日期：{detail['entry_date']}",
            f"业务：{EVENT_LABELS.get(detail['event_type'], detail['event_type'])}",
            f"来源：{format_source_label(detail['source_type'], detail.get('source_id'))}",
            f"状态：{_entry_status(detail['status'])}",
            f"原因：{detail.get('reason') or '—'}",
            "",
            "平衡分录：",
        ]
        for line in detail["lines"]:
            amount = line["debit_cents"] or line["credit_cents"]
            direction = "增加" if line["debit_cents"] else "减少/来源"
            relation = (
                line.get("customer_name")
                or line.get("supplier_name")
                or line.get("category_name")
                or ""
            )
            lines.append(
                f"- {line['account_name']}　{direction} {format_yuan(amount, decimals=2)}　{relation}"
            )
        if detail.get("payment"):
            payment = detail["payment"]
            lines.extend(
                [
                    "",
                    "收付款：",
                    f"- 流水 #{payment['id']}　"
                    f"{format_yuan(payment['amount_cents'], decimals=2)}　"
                    f"{payment['pay_date']}　{payment.get('entry_kind') or ''}",
                ]
            )
            for allocation in detail.get("allocations", []):
                target = (
                    f"报价 #{allocation['quote_id']}"
                    if "quote_id" in allocation
                    else f"批次 #{allocation['batch_id']}"
                )
                lines.append(
                    f"- FIFO 分配至 {target}："
                    f"{format_yuan(allocation['amount_cents'], decimals=2)}"
                )
        for snapshot in detail.get("shipment_snapshots", []):
            lines.extend(
                [
                    "",
                    "出库成本快照：",
                    f"- 报价 #{snapshot['quote_id']}，数量 {snapshot['quantity']}，"
                    f"销售 {format_yuan(snapshot['revenue_cents'], decimals=2)}，"
                    f"成本 {format_yuan(snapshot['cost_cents'], decimals=2)}",
                ]
            )
        for return_row in detail.get("sales_returns", []):
            lines.append(
                f"- 销售退货 #{return_row['id']}：数量 {return_row['quantity']}，"
                f"冲减收入 {format_yuan(return_row['revenue_cents'], decimals=2)}"
            )
        for return_row in detail.get("purchase_returns", []):
            lines.append(
                f"- 采购退货 #{return_row['id']}：数量 {return_row['quantity']}，"
                f"金额 {format_yuan(return_row['amount_cents'], decimals=2)}"
            )
        if detail.get("related_entries"):
            lines.extend(["", "冲销 / 更正关联："])
            for related in detail["related_entries"]:
                lines.append(
                    f"- 账本 #{related['id']}　"
                    f"{EVENT_LABELS.get(related['event_type'], related['event_type'])}　"
                    f"{_entry_status(related['status'])}"
                )
        dialog = QDialog(self)
        dialog.setWindowTitle(f"账务详情 #{detail['id']}")
        dialog.resize(680, 460)
        layout = QVBoxLayout(dialog)
        text = QTextEdit()
        text.setReadOnly(True)
        text.setPlainText("\n".join(lines))
        layout.addWidget(text)
        if detail.get("payment"):
            receipt = QPushButton("查看收付款回执")
            receipt.clicked.connect(lambda: show_receipt(dialog, self.payment_service, detail["payment"]["id"]))
            layout.addWidget(receipt)
        close = QPushButton("关闭")
        close.clicked.connect(dialog.accept)
        layout.addWidget(close)
        dialog.exec()

    def _void_selected_entry(self):
        entry_id = self._selected_entry_id()
        if entry_id is None:
            QMessageBox.warning(self, "提示", "请先选择流水")
            return
        reason, ok = QInputDialog.getText(self, "作废手工账", "作废原因：")
        if not ok:
            return
        try:
            self.finance_service.void_entry(
                entry_id,
                entry_date=date.today().isoformat(),
                reason=reason,
            )
        except ServiceError as exc:
            QMessageBox.warning(self, "作废失败", str(exc))
            return
        self._changed("手工账已作废")

    def _correct_selected_payment(self):
        entry_id = self._selected_entry_id()
        if entry_id is None:
            QMessageBox.warning(self, "提示", "请先选择收付款流水")
            return
        detail = get_operating_entry_detail(entry_id, self.db_path)
        if not detail or detail["source_type"] != "payment":
            QMessageBox.warning(self, "提示", "选择的记录不是可更正收付款")
            return
        payment_id = int(detail["source_id"])
        payment = get_payment_detail(payment_id, self.db_path)
        if not payment:
            return
        customer = payment["type"] == "receivable"
        run_payment(self, self.payment_service, self._refresh_related_views,
                    customer=customer, owner_id=payment["customer_id" if customer else "supplier_id"],
                    payment=payment)

    @guarded_action
    def _export_excel(self):
        path, _ = QFileDialog.getSaveFileName(
            self,
            "导出财务报表",
            f"经营财务_{QDate.currentDate().toString('yyyyMMdd')}.xlsx",
            "Excel (*.xlsx)",
        )
        if not path:
            return
        try:
            export_finance_to_excel(
                path,
                date_from=self.dashboard_from.date().toString("yyyy-MM-dd"),
                date_to=self.dashboard_to.date().toString("yyyy-MM-dd"),
                db_path=self.db_path,
            )
        except Exception as exc:
            QMessageBox.warning(self, "导出失败", str(exc))
            return
        QMessageBox.information(self, "导出成功", path)

    def _changed(self, message, *, saved_document=False):
        if saved_document:
            QMessageBox.information(self, "成功", message)
        elif hasattr(self.window(), "statusBar"):
            self.window().statusBar().showMessage(message, 3000)
        if saved_document:
            refresh_saved_document(self, self._refresh_related_views)
        else:
            self._refresh_related_views()

    def _refresh_related_views(self):
        self.refresh()
        if self.refresh_related:
            self.refresh_related()
        self.data_changed.emit()
