"""
主窗口及各个 UI 面板
"""

import sys
import os
import re
import json
import traceback
import weakref
from contextlib import ExitStack
from datetime import datetime, timedelta
from pathlib import Path
from src.ui.document_submission import guarded_action
from PyQt6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QSplitter, QTabWidget, QTableWidget, QTableWidgetItem,
    QPushButton, QLineEdit, QLabel, QComboBox, QTextEdit,
    QMessageBox, QFileDialog, QDialog,
    QDateEdit, QDialogButtonBox,
    QFrame, QHeaderView, QAbstractItemView, QCheckBox, QGroupBox,
    QGridLayout, QMenu, QMenuBar, QStatusBar,
)
from PyQt6.QtCore import Qt, QDate, QEvent, pyqtSignal
from PyQt6.QtGui import QAction, QClipboard, QColor

# 确保能找到 src 包
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(__file__))))

from src.services.database_service import (
    BackupStatus, StartupAssessment, StartupMode, finish_normal_startup, initialize_database, inspect_database_startup,
)
from src import diagnostics
from src.instance_lock import acquire, InstanceBusy
from src.ui.startup_source import select_source, select_trial_backup
from src.ui.startup_recovery import (
    StartupRecoveryWindow, confirm_supplier_balance_repair, offer_restart, restore_backup_interactively,
    review_and_repair,
)
from src.ui.repair_center import check_workspace
from src.ui.diagnostic_dialog import error_dialog, export_dialog, viewer
from src.ui.data_center import DataCenter
from src.ui.style import APP_STYLE
from src.ui.dialogs import (
    ShipmentDialog, StatementDialog,
    ProductEditDialog, BatchDialog, CustomerDialog, QuoteEditDialog,
    OperationLogDialog,
)
from src.ui.quote_panel import QuotePanel
from src.ui.product_tab import ProductTab
from src.ui.record_tab import RecordTab
from src.ui.customer_tab import CustomerTab
from src.ui.supplier_tab import SupplierTab
from src.ui.finance_tab import FinanceTab
from src.ui.utils import _validate_date, _global_excepthook
from src.ui.background_tasks import (
    has_background_tasks, wait_for_database, write_text_atomically,
)
from src.models.connection import (
    get_backup_dir,
    get_app_path,
    get_data_dir,
    get_database_path,
    restrict_database_writes,
    watch_business_database,
)
from src.models.schema import SCHEMA_VERSION
from src.services.historical_repair_service import HistoricalRepairService
from src.version import APP_DISPLAY_NAME, APP_VERSION
from src.utils.excel_export import export_quotes_to_excel
from src.utils.follow_up import get_stale_quotes, format_reminder_text
from src.utils.monthly_report import get_monthly_report, format_report_text
from src.utils.shipment_flow import parse_sn_input, validate_sn, validate_sn_list, check_sn_duplicates, generate_shipment_receipt
from src.utils.remote_diagnose import search_diagnose, get_diagnose_tree, get_all_diagnose_keys, generate_diagnose_report


# ============================================================
# 主窗口
# ============================================================
class MainWindow(QMainWindow):
    review_required = pyqtSignal(str)

    def __init__(self, *, startup_message=None, regular_backup=None):
        super().__init__()
        self.setWindowTitle(APP_DISPLAY_NAME)
        self.setMinimumSize(1100, 700)
        self.paused = False
        self.data_state = "数据正常"

        # 初始化数据库（含自动备份 + 完整性检查）
        self.db_path = get_database_path().resolve()
        self.regular_backup = regular_backup or BackupStatus()
        if startup_message is None:
            _, startup_message = initialize_database(
                backup_status=self.regular_backup,
                confirm_supplier_balance_repair=lambda balances: confirm_supplier_balance_repair(self, balances),
            )
        self.backup_status = startup_message

        # 中心控件
        central = QWidget()
        self.setCentralWidget(central)
        main_layout = QVBoxLayout(central)
        main_layout.setContentsMargins(12, 12, 12, 12)

        # 搜索 + 工具栏。保留全部入口，但分成两行避免窄窗口挤压业务页。
        toolbar = QVBoxLayout()
        toolbar.setSpacing(6)
        top_bar = QHBoxLayout()
        self.search_edit = QLineEdit()
        self.search_edit.setObjectName("globalSearch")
        self.search_edit.setPlaceholderText("搜索机型（系列/CPU/关键字）...")
        self.search_edit.textChanged.connect(self.on_search)
        self.search_edit.setMinimumWidth(250)

        self.export_btn = QPushButton("导出 Excel")
        self.export_btn.setObjectName("ghostBtn")
        self.export_btn.clicked.connect(self.on_export_excel)
        self.export_json_btn = QPushButton("JSON备份")
        self.export_json_btn.setObjectName("ghostBtn")
        self.export_json_btn.clicked.connect(self.on_export_json)
        self.import_json_btn = QPushButton("JSON 备份恢复")
        self.import_json_btn.setObjectName("ghostBtn")
        self.import_json_btn.clicked.connect(self.on_import_json)
        self.log_btn = QPushButton("操作日志")
        self.log_btn.setObjectName("ghostBtn")
        self.log_btn.clicked.connect(self.on_show_logs)
        self.statement_btn = QPushButton("对账单")
        self.statement_btn.setObjectName("ghostBtn")
        self.statement_btn.clicked.connect(self.on_statement)
        self.follow_up_btn = QPushButton("跟单提醒")
        self.follow_up_btn.setObjectName("ghostBtn")
        self.follow_up_btn.clicked.connect(self.on_follow_up)
        self.report_btn = QPushButton("月度报告")
        self.report_btn.setObjectName("ghostBtn")
        self.report_btn.clicked.connect(self.on_monthly_report)
        self.diagnose_btn = QPushButton("远程诊断")
        self.diagnose_btn.setObjectName("ghostBtn")
        self.diagnose_btn.clicked.connect(self.on_remote_diagnose)
        self.shipment_flow_btn = QPushButton("SN 批量校验与出库单生成")
        self.shipment_flow_btn.setObjectName("ghostBtn")
        self.shipment_flow_btn.clicked.connect(self.on_shipment_flow)

        search_label = QLabel("机型")
        search_label.setToolTip("搜索机型、CPU 或关键字")
        top_bar.addWidget(search_label)
        top_bar.addWidget(self.search_edit)
        self.global_btn = QPushButton("全局搜索  Ctrl+K")
        self.global_btn.setObjectName("primaryBtn")
        self.global_btn.clicked.connect(self.open_search)
        top_bar.addWidget(self.global_btn)
        self.return_btn = QPushButton("‹ 返回搜索")
        self.return_btn.hide()
        from src.ui.workflow import resume
        self.return_btn.clicked.connect(lambda:resume(self))
        self.return_state = None
        top_bar.addStretch()

        def _add_sep(layout):
            sep = QFrame()
            sep.setFrameShape(QFrame.Shape.VLine)
            sep.setObjectName("toolbarSeparator")
            layout.addWidget(sep)

        _add_sep(top_bar)
        for button, tip in (
            (self.follow_up_btn, "查看超期未成交或未收款订单"),
            (self.report_btn, "查看月度销售、成本和毛利"),
            (self.diagnose_btn, "按症状生成远程诊断步骤"),
            (self.shipment_flow_btn, "仅生成单据，尚未扣减库存或记账"),
        ):
            button.setToolTip(tip)
            button.setStatusTip(tip)
            top_bar.addWidget(button)
        toolbar.addLayout(top_bar)

        data_bar = QHBoxLayout()
        for index, (button, tip) in enumerate((
            (self.export_btn, "导出报价记录 Excel"),
            (self.statement_btn, "生成客户对账单"),
            (self.export_json_btn, "导出完整 JSON 备份"),
            (self.import_json_btn, "完整替换恢复 JSON 备份"),
            (self.log_btn, "查看操作日志"),
        )):
            button.setToolTip(tip)
            button.setStatusTip(tip)
            data_bar.addWidget(button)
            if index in (0, 3):
                _add_sep(data_bar)
        data_bar.insertSpacing(0, 4)
        data_bar.addWidget(self.return_btn)
        data_bar.addStretch()
        toolbar.addLayout(data_bar)
        main_layout.addLayout(toolbar)

        # Tab 页面
        self.tabs = QTabWidget()
        main_layout.addWidget(self.tabs)

        # === Tab 1: 机型管理 ===
        tab_products = QWidget()
        tab_layout = QHBoxLayout(tab_products)
        splitter = QSplitter(Qt.Orientation.Horizontal)

        # 左：机型列表
        self.product_tab = ProductTab(self)
        splitter.addWidget(self.product_tab)

        # 右：报价面板
        self.quote_panel = QuotePanel()
        splitter.addWidget(self.quote_panel)
        splitter.setSizes([600, 450])

        tab_layout.addWidget(splitter)
        self.tabs.addTab(tab_products, "机型管理")

        # === Tab 2: 客户管理 ===
        tab_customers = self._build_customer_tab()
        self.tabs.addTab(tab_customers, "客户管理")

        # === Tab 3: 上游管理 ===
        tab_suppliers = self._build_supplier_tab()
        self.tabs.addTab(tab_suppliers, "上游管理")

        # === Tab 4: 报价记录 ===
        tab_records = self._build_records_tab()
        self.tabs.addTab(tab_records, "报价记录")

        # === Tab 5: 账款管理 ===
        self.finance_tab = FinanceTab(self)
        self.tabs.addTab(self.finance_tab, "财务记账")
        # One-release UI compatibility for external scripts/tests.
        for name in (
            "receivable_table", "payable_table", "payment_flow_table",
            "refresh_receivable_btn", "refresh_payable_btn", "refresh_flow_btn",
        ):
            setattr(self, name, getattr(self.finance_tab, name))

        # 状态栏
        self.status_bar = QStatusBar()
        self.setStatusBar(self.status_bar)
        self.status_label = QLabel(f"就绪 | {self.backup_status}")
        self.status_label.setMinimumWidth(0)
        self.status_label.setMaximumWidth(720)
        self.status_bar.addWidget(self.status_label)
        self.data_button = QPushButton()
        self.data_button.clicked.connect(self.on_data_center)
        self.status_bar.addPermanentWidget(self.data_button)
        self._update_data_button()
        self._build_data_safety_menu()
        self._build_about_menu()

        # 加载数据
        self.product_tab.refresh_product_list()
        self.customer_tab.refresh_customer_list()
        self.supplier_tab.refresh_supplier_list()
        self.refresh_records()
        self.finance_tab.refresh()
        self.tabs.currentChanged.connect(self._refresh_selected_tab)

        from src.ui.controls import setup_tables, Keys
        setup_tables(self)
        self.keys = Keys(self)
        self.review_required.connect(self._show_readonly)
        # Never retain a Qt bound signal in a process-global registry. Qt can
        # destroy its native owner before Python tears down the registry.
        window = weakref.ref(self)

        def notify(reason):
            owner = window()
            if owner is not None:
                owner.review_required.emit(reason)

        self._session = ExitStack()
        self._session.enter_context(watch_business_database(self.db_path, notify))
        self.destroyed.connect(self._session.close)

    def _show_readonly(self, reason):
        """Keep the business form intact but hide unverified balances and reports."""
        if self.paused:
            return
        self.paused = True
        self.data_state = "账目待核对"
        # A submit callback may still be unwinding on this form. Retain it
        # until the main window is destroyed, without keeping it in the layout.
        business = self.takeCentralWidget()
        business.setParent(self)
        business.hide()
        business.setEnabled(False)
        QApplication.instance().removeEventFilter(self.keys)
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(64, 32, 64, 32)
        layout.setSpacing(15)
        layout.addStretch()
        title = QLabel("已暂停写入，请先核对数据")
        title.setStyleSheet("font-size:20px;font-weight:bold;color:#92400e")
        detail = QLabel(reason)
        detail.setTextFormat(Qt.TextFormat.PlainText)
        detail.setWordWrap(True)
        detail.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        for label in (title, detail, QLabel("全店已转为只读，余额和汇总暂停展示。复核通过并重启后可继续营业。")):
            label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            layout.addWidget(label)
        actions = QHBoxLayout()
        actions.addStretch()
        for label, action, style in (("查看历史与重新检查…", self._open_readonly, "ghostBtn"),
                                     ("核对修复依据…", self.on_repair_historical_anomalies, "primaryBtn")):
            button = QPushButton(label)
            button.setObjectName(style)
            button.clicked.connect(action)
            actions.addWidget(button)
        actions.addStretch()
        layout.addLayout(actions)
        layout.addStretch()
        self.setCentralWidget(page)
        self.status_label.setText("只读保护中，未核实的记录请勿重复录入。")
        self._update_data_button()

    def _open_readonly(self):
        try:
            assessment = wait_for_database(self, "正在复核数据…",
                lambda: inspect_database_startup(self.db_path, allow_upgrade=False))
        except Exception as exc:
            QMessageBox.warning(self, "复核未完成", str(exc))
            return
        if assessment.mode is StartupMode.NORMAL:
            offer_restart(self, "复核已通过。")
        else:
            dialog = StartupRecoveryWindow(assessment, self)
            dialog.setAttribute(Qt.WidgetAttribute.WA_QuitOnClose, False)
            try:
                if not dialog.exec():
                    return
                self.restart_requested = getattr(dialog, "restart_requested", False)
            finally:
                dialog.deleteLater()
        self.setEnabled(False)
        QApplication.instance().quit()

    def dispatch_business(self, dialog, hit, label):
        from src.ui.workflow import dispatch
        dispatch(self,dialog,hit,label)

    def open_search(self):
        from src.ui.search import SearchWindow
        if not hasattr(self,"search_dialog"):
            self.search_dialog = SearchWindow(self,self.db_path,dispatch=self.dispatch_business)
        dialog = self.search_dialog
        if dialog.current:
            dialog.refresh_detail()
        dialog.edit.setFocus()
        dialog.edit.selectAll()
        dialog.exec()

    def _build_data_safety_menu(self):
        data_menu = self.menuBar().addMenu("数据安全")
        data_menu.addAction("数据管理中心…", self.on_data_center)
        data_menu.addSeparator()

        reconcile_action = QAction("运行自动对账", self)
        reconcile_action.triggered.connect(self.on_reconcile_database)
        data_menu.addAction(reconcile_action)

        export_reconcile_action = QAction("导出对账报告…", self)
        export_reconcile_action.triggered.connect(self.on_export_reconciliation_report)
        data_menu.addAction(export_reconcile_action)

        historical_repair_action = QAction("数据健康与修复中心…", self)
        historical_repair_action.triggered.connect(self.on_repair_historical_anomalies)
        data_menu.addAction(historical_repair_action)

        export_historical_action = QAction("导出历史异常清单…", self)
        export_historical_action.triggered.connect(self.on_export_historical_anomalies)
        data_menu.addAction(export_historical_action)

        data_menu.addSeparator()
        backup_action = QAction("立即创建 SQLite 备份", self)
        backup_action.triggered.connect(self.on_create_database_backup)
        data_menu.addAction(backup_action)

        restore_action = QAction("SQLite 备份恢复…", self)
        restore_action.triggered.connect(self.on_restore_database)
        data_menu.addAction(restore_action)

    def _build_about_menu(self):
        help_menu = self.menuBar().addMenu("帮助")
        help_menu.addAction("诊断日志…", lambda: viewer(self))
        help_menu.addAction("软件问题反馈 / 导出诊断包…", lambda: export_dialog(self))
        about_action = QAction("关于 StockMate", self)
        about_action.triggered.connect(self.on_about)
        help_menu.addAction(about_action)

    def on_about(self):
        metadata = diagnostics.build_info()
        if not getattr(sys, "frozen", False):
            build_status = "开发版"
        elif metadata.get("candidate_status") == "local-validation-only":
            build_status = "本地验证版"
        elif metadata:
            build_status = "候选版"
        else:
            build_status = "未记录"
        source_commit = metadata.get("source_commit", "未记录")
        box = QMessageBox(self)
        box.setWindowTitle("关于 StockMate")
        box.setText(
            f"应用名称：{APP_DISPLAY_NAME}\n"
            f"应用版本：{APP_VERSION}\n"
            f"schema 版本：{SCHEMA_VERSION}\n"
            f"数据目录：{get_data_dir()}\n"
            f"当前构建状态：{build_status}\n"
            f"构建提交：{source_commit}",
        )
        center = box.addButton("数据管理中心…", QMessageBox.ButtonRole.ActionRole)
        box.addButton(QMessageBox.StandardButton.Close)
        box.exec()
        if box.clickedButton() == center:
            self.on_data_center()

    def _update_data_button(self):
        error = self.regular_backup.error
        if self.paused:
            self.data_button.setText("只读 · 查看历史与核对数据" + ("  |  备份失败" if error else ""))
            self.data_button.setStyleSheet("font-weight:bold;color:#a33a12")
            self.data_button.setToolTip(error or str(self.db_path))
            return
        state = "备份失败" if error else getattr(self, "data_state", "数据正常")
        self.data_button.setText(state + "  |  数据管理中心")
        self.data_button.setToolTip(error or str(self.db_path))
        self.data_button.setStyleSheet("font-weight:bold;color:#a33a12" if error else "")

    def on_data_center(self):
        if self.paused:
            self._open_readonly()
            return
        dialog = DataCenter(self, self.db_path, status=self.regular_backup)
        if not dialog.exec():
            return
        if dialog.review_requested:
            self.on_repair_historical_anomalies()
        elif dialog.restore_path:
            path = dialog.restore_path
            self._restore_backup(path, "json" if path.suffix.lower() == ".json" else "sqlite")

    def _reconciliation_report(self):
        report = check_workspace(self, self.db_path)
        if not self.paused:
            self.data_state = "数据正常"
            self._update_data_button()
            self.status_label.setText("自动对账通过")
        return report

    def on_reconcile_database(self):
        try:
            report = self._reconciliation_report()
        except Exception as exc:
            QMessageBox.critical(self, "对账失败", f"无法完成自动对账：\n{exc}")
            return
        if report.is_clean:
            QMessageBox.information(self, "自动对账", report.format_text())
        else:
            QMessageBox.warning(self, "自动对账", report.format_text())

    @guarded_action
    def on_export_reconciliation_report(self):
        try:
            report = self._reconciliation_report()
        except Exception as exc:
            QMessageBox.critical(self, "导出失败", f"无法生成自动对账报告：\n{exc}")
            return
        default_path = get_backup_dir() / (
            f"reconciliation_{datetime.now().strftime('%Y%m%d_%H%M%S')}.txt"
        )
        file_path, _ = QFileDialog.getSaveFileName(
            self,
            "导出自动对账报告",
            str(default_path),
            "文本文件 (*.txt);;所有文件 (*.*)",
        )
        if not file_path:
            return
        try:
            output_path = write_text_atomically(file_path, report.format_text())
        except OSError as exc:
            QMessageBox.critical(self, "导出失败", str(exc))
            return
        QMessageBox.information(self, "导出成功", f"对账报告已保存：\n{output_path}")

    def _historical_repair_plan(self):
        return check_workspace(self, self.db_path, repair_service=HistoricalRepairService(self.db_path))

    @guarded_action
    def on_export_historical_anomalies(self):
        try:
            plan = self._historical_repair_plan()
        except Exception as exc:
            QMessageBox.critical(self, "核对失败", str(exc))
            return
        default_path = get_backup_dir() / (
            f"historical_anomalies_{datetime.now().strftime('%Y%m%d_%H%M%S')}.txt"
        )
        file_path, _ = QFileDialog.getSaveFileName(
            self, "导出历史异常清单", str(default_path), "文本文件 (*.txt);;所有文件 (*.*)"
        )
        if not file_path:
            return
        try:
            output = HistoricalRepairService.export(plan, file_path)
        except OSError as exc:
            QMessageBox.critical(self, "导出失败", str(exc))
            return
        QMessageBox.information(self, "导出成功", f"历史异常清单已保存：\n{output}")

    def on_repair_historical_anomalies(self):
        try:
            plan = self._historical_repair_plan()
        except Exception as exc:
            QMessageBox.critical(self, "核对失败", str(exc))
            return
        with restrict_database_writes(self.db_path):
            if review_and_repair(self, plan, quick_quote=True):
                self.setEnabled(False)
                QApplication.instance().quit()

    def on_create_database_backup(self):
        try:
            status, path = self.regular_backup, self.db_path
            backup = wait_for_database(self, "正在创建并验证备份…", lambda: status.run(path))
        except Exception as exc:
            QMessageBox.critical(self, "备份失败", str(exc))
            return
        finally:
            self._update_data_button()
        self.status_label.setText(f"备份成功：{backup.path.name}")
        QMessageBox.information(
            self,
            "备份成功",
            f"文件：{backup.path}\nSHA-256：{backup.sha256}",
        )

    def on_restore_database(self):
        backup_dir = get_backup_dir()
        file_path, _ = QFileDialog.getOpenFileName(
            self,
            "选择 SQLite 数据库备份",
            str(backup_dir),
            "SQLite 数据库 (*.db);;所有文件 (*.*)",
        )
        if not file_path:
            return
        self._restore_backup(file_path, "sqlite")

    def _restore_backup(self, file_path, backup_format):
        # Disable all business controls throughout preflight, confirmation and apply.
        central = self.centralWidget()
        central.setEnabled(False)
        self.menuBar().setEnabled(False)
        self.data_button.setEnabled(False)
        restored = False
        try:
            restored = restore_backup_interactively(self, file_path, self.db_path, backup_format=backup_format)
        finally:
            if not restored:
                central.setEnabled(True)
                self.menuBar().setEnabled(True)
                self.data_button.setEnabled(True)
        if restored:
            QApplication.instance().quit()

    def on_statement(self):
        dlg = StatementDialog(self)
        dlg.exec()

    # -------------------------------------------------------
    # Tab 构建
    # -------------------------------------------------------
    def _build_customer_tab(self):
        self.customer_tab = CustomerTab(self)
        return self.customer_tab

    def _build_records_tab(self):
        self.record_tab = RecordTab(self)
        return self.record_tab

    def on_search(self, text):
        self.product_tab.on_search(text)

    # -------------------------------------------------------
    # 上游管理
    # -------------------------------------------------------
    def _build_supplier_tab(self):
        self.supplier_tab = SupplierTab(self)
        return self.supplier_tab

    # -------------------------------------------------------
    # 报价记录（委托到 RecordTab）
    # -------------------------------------------------------
    def _refresh_selected_tab(self, index):
        targets = (self.product_tab.refresh_product_list, self.customer_tab.refresh_customer_list,
                   self.supplier_tab.refresh_supplier_list, self.record_tab.refresh_records, self.finance_tab.refresh)
        if 0 <= index < len(targets):
            token = diagnostics.refresh_reason.set("tab")
            try:
                targets[index]()
            finally:
                diagnostics.refresh_reason.reset(token)

    def refresh_after_write(self):
        # Invalidate hidden views without executing their SQL. Tab selection reloads them.
        current = self.tabs.currentIndex()
        for index, refresh in ((0, self.quote_panel.refresh), (3, self.record_tab.refresh_records),
                               (4, self.finance_tab.refresh)):
            if index != current:
                refresh(defer_refresh=True)
        self._refresh_selected_tab(current)
        if current == 0 and self.quote_panel.current_product_id is None:
            self.quote_panel.refresh()

    def refresh_records(self):
        self.record_tab.refresh_records()

    # -------------------------------------------------------
    # Skill 3: 智能跟单提醒（委托到 RecordTab）
    # -------------------------------------------------------
    def on_follow_up(self):
        self.record_tab.on_follow_up()

    # -------------------------------------------------------
    # Skill 4: 月度经营报告（委托到 RecordTab）
    # -------------------------------------------------------
    def on_monthly_report(self):
        self.record_tab.on_monthly_report()

    # -------------------------------------------------------
    # Skill 6: 远程诊断助手
    # -------------------------------------------------------
    def on_remote_diagnose(self):
        dlg = QDialog(self)
        dlg.setWindowTitle("🔧 远程诊断助手")
        dlg.setMinimumSize(650, 550)
        layout = QVBoxLayout(dlg)

        # 搜索栏
        search_row = QHBoxLayout()
        search_edit = QLineEdit()
        search_edit.setPlaceholderText("输入症状关键词（如：蓝屏、开不了机、WiFi断连、风扇噪音大）")
        search_btn = QPushButton("搜索")
        search_row.addWidget(search_edit)
        search_row.addWidget(search_btn)
        layout.addLayout(search_row)

        # 快捷按钮
        quick_row = QHBoxLayout()
        for key_info in get_all_diagnose_keys():
            btn = QPushButton(key_info["title"])
            btn.setObjectName("diagnoseOptionBtn")
            btn.clicked.connect(lambda checked, k=key_info["key"]: self._show_diagnose_steps(dlg, k))
            quick_row.addWidget(btn)
        quick_row.addStretch()
        layout.addLayout(quick_row)

        # 结果区域
        result_text = QTextEdit()
        result_text.setReadOnly(True)
        result_text.setPlaceholderText("选择一个故障类型开始排查...")
        result_text.setObjectName("reportText")
        layout.addWidget(result_text)

        def do_search():
            kw = search_edit.text().strip()
            if not kw:
                return
            results = search_diagnose(kw)
            if results:
                lines = [f"找到 {len(results)} 个匹配项：\n"]
                for r in results:
                    lines.append(f"• {r['title']}（{r['match_type']}）")
                lines.append("\n点击上方快捷按钮开始排查")
                result_text.setPlainText("\n".join(lines))
            else:
                result_text.setPlainText(f"未找到与「{kw}」相关的诊断流程。\n\n当前支持的故障类型：\n" +
                                         "\n".join(f"• {k['title']}" for k in get_all_diagnose_keys()))

        search_btn.clicked.connect(do_search)
        search_edit.returnPressed.connect(do_search)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(dlg.reject)
        layout.addWidget(buttons)
        dlg.exec()

    def _show_diagnose_steps(self, parent_dlg, key):
        tree = get_diagnose_tree(key)
        if not tree:
            return

        dlg = QDialog(parent_dlg)
        dlg.setWindowTitle(f"🔧 {tree['title']}")
        dlg.setMinimumSize(600, 450)
        layout = QVBoxLayout(dlg)

        title = QLabel(tree["title"])
        title.setObjectName("sectionTitleBlue")
        layout.addWidget(title)

        result_text = QTextEdit()
        result_text.setReadOnly(True)
        result_text.setObjectName("reportText")
        layout.addWidget(result_text)

        selected_path = []

        def show_step(step_idx):
            if step_idx >= len(tree["steps"]):
                return
            step = tree["steps"][step_idx]
            result_text.append(f"\n❓ {step['q']}\n")

            # 清除旧按钮
            for i in reversed(range(layout.count())):
                item = layout.itemAt(i)
                if item.widget() and isinstance(item.widget(), QPushButton) and item.widget().text() not in ("关闭",):
                    item.widget().deleteLater()

            for opt_name, opt_data in step["options"].items():
                btn = QPushButton(f"→ {opt_name}")
                btn.setObjectName("diagnoseOptionBtn")
                btn.clicked.connect(lambda checked, on=opt_name, od=opt_data, si=step_idx: handle_option(on, od, si))
                layout.insertWidget(layout.count() - 1, btn)

        def handle_option(opt_name, opt_data, step_idx):
            selected_path.append(opt_name)
            result_text.append(f"  ✅ {opt_name}")

            if "action" in opt_data:
                result_text.append(f"\n📋 处理方案:\n{opt_data['action']}\n")

                # 生成报告按钮
                report_btn = QPushButton("📄 生成诊断报告")
                report_btn.setObjectName("successBtn")
                report_btn.clicked.connect(lambda: self._save_diagnose_report(key, selected_path))
                layout.insertWidget(layout.count() - 1, report_btn)

            elif "next" in opt_data:
                show_step(opt_data["next"])

        show_step(0)

        close_btn = QPushButton("关闭")
        close_btn.clicked.connect(dlg.accept)
        layout.addWidget(close_btn)
        dlg.exec()

    def _save_diagnose_report(self, key, selected_path):
        report = generate_diagnose_report(key, selected_path)
        # 复制到剪贴板
        clipboard = QApplication.clipboard()
        clipboard.setText(report)
        QMessageBox.information(self, "诊断报告", f"报告已复制到剪贴板！\n\n{report}")

    # -------------------------------------------------------
    # Skill: SN 批量校验与出库单生成
    # -------------------------------------------------------
    def on_shipment_flow(self):
        self.record_tab.on_shipment_flow()

    @guarded_action
    def on_export_excel(self):
        self.record_tab.on_export_excel()

    @guarded_action
    def on_export_json(self):
        """导出全量数据为 JSON 格式"""
        from src.utils.json_export import export_all_to_json
        try:
            output_path = wait_for_database(self, "正在核验并导出 JSON 备份…", export_all_to_json)
            QMessageBox.information(self, "导出成功",
                f"JSON 备份已保存，请使用支持 schema 10 的版本恢复。\n\n文件位置：{output_path}")
        except Exception as exc:
            QMessageBox.critical(self, "导出失败", f"导出时发生错误:\n{exc}")

    def closeEvent(self, event):
        if has_background_tasks(self):
            QMessageBox.information(self, "任务进行中", "读取或导出正在完成；为保护输出文件，请完成后再关闭窗口。")
            event.ignore()
            return
        if not self.quote_panel.allow_discard():
            event.ignore()
            return
        super().closeEvent(event)
        if event.isAccepted():
            QApplication.instance().removeEventFilter(self.keys)
            self._session.close()

    @guarded_action
    def on_import_json(self):
        file_path, _ = QFileDialog.getOpenFileName(
            self, "选择 JSON 备份（完整替换恢复）", "", "JSON 文件 (*.json)"
        )
        if file_path:
            self._restore_backup(file_path, "json")

    def on_show_logs(self):
        """显示操作日志"""
        dlg = OperationLogDialog(self)
        dlg.exec()


def _run_restricted_startup(app, assessment):
    with restrict_database_writes(assessment.path), restrict_database_writes(assessment.original_path or assessment.path):
        recovery = StartupRecoveryWindow(assessment)
        recovery.show()
        return _event_loop(app, recovery)


def _event_loop(app, window):
    result = app.exec()
    if getattr(window, "restart_requested", False) is True:
        app.restart_requested = True
    # Table callbacks can retain the window past QApplication teardown. Drain
    # only this window's deferred deletion, after reading its restart request.
    window.deleteLater()
    app.sendPostedEvents(window, QEvent.Type.DeferredDelete)
    return result


def _restart():
    import subprocess
    command = [sys.executable]
    env = os.environ.copy()
    if getattr(sys, "frozen", False):
        env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    else:
        command.append(str(get_app_path() / "run.py"))
    # Never replay trial creation or other one-shot launch arguments.
    subprocess.Popen(command, env=env)


def main():
    app = QApplication(sys.argv)
    if diagnostics.session is None:
        diagnostics.start()
    sys.excepthook = _global_excepthook
    app.setStyle("Fusion")
    app.setStyleSheet(APP_STYLE)
    import atexit
    release = None
    try:
        if sys.platform == "win32":
            release = acquire()
            atexit.register(release)
    except (OSError, InstanceBusy) as exc:
        identity = diagnostics.handled(exc, "INSTANCE_BUSY" if isinstance(exc, InstanceBusy) else "LOCK_FAILED")
        error_dialog(None, "无法启动第二个实例", str(exc), identity)
        return 1
    result = _open_workspace(app)
    if getattr(app, "restart_requested", False) is True:
        if diagnostics.session:
            diagnostics.session.close()
        if release:
            atexit.unregister(release)
            release()
        try:
            _restart()
        except OSError as exc:
            QMessageBox.warning(None, "无法自动重启", f"请手动重新打开 StockMate。\n{exc}")
            return 1
    return result


def _open_workspace(app):
    path = get_database_path().resolve()
    creating_trial = "--create-trial" in sys.argv[1:]
    try:
        choose_source = select_trial_backup if creating_trial else select_source
        if not choose_source():
            return 0
    except Exception as exc:
        if creating_trial:
            error_dialog(None, "无法创建试用库", str(exc), diagnostics.handled(exc))
            return 1
        assessment = StartupAssessment(StartupMode.RECOVERY, path, failed_stage="确认数据库来源", error=exc)
        return _run_restricted_startup(app, assessment)

    status = BackupStatus()

    def prepare():
        assessment = inspect_database_startup(path)
        if assessment.mode is not StartupMode.NORMAL:
            return assessment, None
        return assessment, finish_normal_startup(assessment, status)

    try:
        assessment, message = wait_for_database(None, "正在检查数据、核对账本并验证备份…", prepare)
    except Exception as exc:
        assessment = StartupAssessment(StartupMode.RECOVERY, path, failed_stage="启动检查", error=exc)
        return _run_restricted_startup(app, assessment)
    if assessment.mode is not StartupMode.NORMAL:
        return _run_restricted_startup(app, assessment)

    try:
        window = MainWindow(startup_message=message, regular_backup=status)
        if creating_trial:
            window.setWindowTitle(f"{APP_DISPLAY_NAME} · 旧库副本试用")
        if getattr(sys, "frozen", False):
            path.with_name("source-confirmed-v1").touch()
    except Exception as exc:
        assessment = StartupAssessment(StartupMode.RECOVERY, path, migration_backup=assessment.migration_backup,
                                       failed_stage="打开业务界面", error=exc)
        return _run_restricted_startup(app, assessment)
    window.show()
    if diagnostics.session is None or diagnostics.session.restricted:
        window.statusBar().showMessage("诊断记录受限，可在帮助菜单查看。", 15000)
    if diagnostics.session and diagnostics.session.previous_incomplete:
        if QMessageBox.question(window, "上次记录不完整", "发现未正常结束的诊断会话。是否导出诊断包？",
                                defaultButton=QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes:
            export_dialog(window)
    return _event_loop(app, window)


if __name__ == "__main__":
    sys.exit(main())
