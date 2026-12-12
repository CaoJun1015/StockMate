"""Read-only history and recovery UI for a database blocked at startup."""

from pathlib import Path

from PyQt6.QtCore import QRegularExpression
from PyQt6.QtGui import QRegularExpressionValidator
from PyQt6.QtWidgets import (
    QAbstractItemView, QApplication, QComboBox, QDialog, QFileDialog, QHBoxLayout,
    QLabel, QLineEdit, QMessageBox, QPlainTextEdit, QPushButton, QTableWidget,
    QTableWidgetItem, QVBoxLayout, QWidget,
)

from src import diagnostics
from src.models.connection import DatabaseRestoreError
from src.models.migrations import DatabaseMigrationError, NewerDatabaseError
from src.models.startup_history import read_startup_history
from src.services.database_service import (
    StartupMode, apply_database_restore, inspect_database_startup, prepare_database_restore,
)
from src.services.historical_repair_service import HistoricalRepairService
from src.ui.background_tasks import has_background_tasks
from src.ui.diagnostic_dialog import error_dialog, export_dialog
from src.ui.display_labels import OBJECT_LABELS
from src.version import APP_DISPLAY_NAME


def confirm_supplier_balance_repair(parent, balances: dict[int, int]) -> bool:
    preview = "\n".join(f"供应商 #{supplier_id}  系统应付余额 {balance_cents} 分"
                        for supplier_id, balance_cents in balances.items())
    return QMessageBox.question(
        parent, "修复供应商余额",
        "旧库中以下供应商的余额为空。确认后将先创建安全备份，再按应付账本重算余额。"
        "全量对账通过后才会保存修复。\n\n" + preview,
        defaultButton=QMessageBox.StandardButton.No,
    ) == QMessageBox.StandardButton.Yes


def restore_backup_interactively(parent, file_path, db_path, *, backup_format="sqlite") -> bool:
    try:
        with prepare_database_restore(file_path, db_path, backup_format=backup_format) as prepared:
            counts = prepared.report.metrics.get("table_counts", {})
            summary = "、".join(f"{OBJECT_LABELS.get(name, name)} {count}" for name, count in counts.items())
            reply = QMessageBox.question(
                parent, "确认完整替换恢复",
                f"备份已通过升级、完整性与业务对账。\n备份 {prepared.source}\n目标 {db_path}\n{summary}\n\n"
                "恢复会完整替换当前数据库。程序将先创建安全备份，恢复成功后退出。确定继续？",
                defaultButton=QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                return False
            result = apply_database_restore(prepared, db_path)
    except DatabaseRestoreError as exc:
        safety = str(exc.safety_backup.path) if exc.safety_backup else "未生成"
        error_dialog(parent, "恢复失败", f"{exc}\n\n安全备份：{safety}", diagnostics.handled(exc))
        return False
    safety = str(result.safety_backup.path) if result.safety_backup else "原数据库不存在"
    QMessageBox.information(parent, "恢复成功", f"已完整恢复备份。\n安全备份：{safety}\n请重新启动 StockMate。")
    return True


class StartupHistory(QWidget):
    _VIEWS = (
        ("历史报价", "quotes", ("报价编号", "日期", "客户编号", "客户", "批次", "数量", "单价（分）", "删除时间")),
        ("出库记录", "shipments", ("出库编号", "日期", "报价编号", "数量", "销售额（分）", "成本（分）", "凭证编号")),
        ("库存流水", "movements", ("流水编号", "日期", "类型", "批次", "数量变动", "SN", "凭证编号")),
        ("收付款记录", "payments", ("收付款编号", "日期", "类型", "记录类别", "客户编号", "供应商编号",
                              "金额（分）", "冲销对象", "更正对象")),
        ("账本凭证", "ledger", ("凭证编号", "日期", "业务类型", "科目", "借方（分）", "贷方（分）",
                           "业务来源", "来源编号", "冲销对象")),
    )
    _PAGE_SIZE = 100

    def __init__(self, db_path, parent=None):
        super().__init__(parent)
        self.db_path = db_path
        self.page = 0
        self.filter_id = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        filters = QHBoxLayout()
        self.view = QComboBox()
        self.view.addItems([title for title, _, _ in self._VIEWS])
        self.record_id = QLineEdit()
        self.record_id.setPlaceholderText("记录编号，可留空")
        self.record_id.setValidator(QRegularExpressionValidator(QRegularExpression("[0-9]{0,19}"), self))
        search = QPushButton("查询")
        filters.addWidget(self.view)
        filters.addWidget(self.record_id, 1)
        filters.addWidget(search)
        layout.addLayout(filters)
        self.table = QTableWidget()
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setWordWrap(False)
        self.table.verticalHeader().setVisible(False)
        layout.addWidget(self.table, 1)
        pages = QHBoxLayout()
        self.previous = QPushButton("上一页")
        self.next = QPushButton("下一页")
        self.feedback = QLabel()
        pages.addWidget(self.previous)
        pages.addWidget(self.next)
        pages.addWidget(self.feedback, 1)
        layout.addLayout(pages)
        self.record_id.returnPressed.connect(self.search)
        search.clicked.connect(self.search)
        self.view.currentIndexChanged.connect(self._select_view)
        self.previous.clicked.connect(lambda: self._go(self.page - 1))
        self.next.clicked.connect(lambda: self._go(self.page + 1))

    def _select_view(self):
        self.record_id.clear()
        self.search()

    def search(self):
        text = self.record_id.text()
        record_id = int(text) if text else None
        if record_id is not None and not 0 < record_id <= 2**63 - 1:
            self.feedback.setText("请输入有效的记录编号")
            return
        self.filter_id = record_id
        self._go(0)

    def _go(self, page):
        _, kind, columns = self._VIEWS[self.view.currentIndex()]
        self.table.setRowCount(0)
        self.table.setColumnCount(len(columns))
        self.table.setHorizontalHeaderLabels(columns)
        self.previous.setEnabled(False)
        self.next.setEnabled(False)
        try:
            rows = read_startup_history(self.db_path, kind, record_id=self.filter_id,
                                        offset=page * self._PAGE_SIZE, limit=self._PAGE_SIZE + 1)
        except Exception as exc:
            self.feedback.setText(f"记录读取失败。错误编号 {str(diagnostics.handled(exc))[:8]}")
            return
        visible_rows = rows[:self._PAGE_SIZE]
        self.table.setRowCount(len(visible_rows))
        for row_index, row in enumerate(visible_rows):
            for column_index, value in enumerate(row):
                if columns[column_index].endswith("（分）") and value is not None and not isinstance(value, int):
                    value = "待核对"
                self.table.setItem(row_index, column_index, QTableWidgetItem("—" if value is None else str(value)))
        self.page = page
        self.table.resizeColumnsToContents()
        self.previous.setEnabled(page > 0)
        self.next.setEnabled(len(rows) > self._PAGE_SIZE)
        self.feedback.setText(f"第 {page + 1} 页 · {len(visible_rows)} 条记录" if visible_rows else "没有找到记录")


class StartupRecoveryWindow(QDialog):
    def __init__(self, assessment, parent=None):
        super().__init__(parent)
        self.assessment = assessment
        self.db_path = assessment.path
        self.error_id = None
        self.resize(900, 660)
        layout = QVBoxLayout(self)
        self.heading = QLabel()
        self.heading.setWordWrap(True)
        layout.addWidget(self.heading)
        self.details = QPlainTextEdit()
        self.details.setReadOnly(True)
        layout.addWidget(self.details, 1)
        self.history = StartupHistory(self.db_path, self)
        layout.addWidget(self.history, 3)
        self.backups = QComboBox()
        self.backups.setToolTip("在业务库的 backup 目录中发现的文件，恢复前会完整验证")
        layout.addWidget(self.backups)
        controls = QHBoxLayout()
        layout.addLayout(controls)
        for label, handler in (
            ("复制问题明细", self._copy_details), ("导出诊断包…", self._export_diagnostics),
            ("重新检查", self._recheck),
        ):
            button = QPushButton(label)
            button.clicked.connect(handler)
            controls.addWidget(button)
        self.repair_button = QPushButton("修复供应商余额…")
        self.repair_button.clicked.connect(self._repair)
        controls.addWidget(self.repair_button)
        self.restore_button = QPushButton("预检并恢复备份…")
        self.restore_button.clicked.connect(self._restore)
        controls.addWidget(self.restore_button)
        controls.addStretch()
        self._display(assessment)

    def done(self, result):
        if has_background_tasks(self):
            QMessageBox.information(self, "诊断包正在导出", "请等待导出完成后退出。")
            return
        super().done(result)

    def _display(self, assessment):
        self.assessment = assessment
        read_only = assessment.mode is StartupMode.READ_ONLY
        self.history.setVisible(read_only)
        self.backups.setVisible(not read_only)
        self.restore_button.setVisible(not read_only)
        self.repair_button.hide()
        if read_only:
            self.setWindowTitle(f"{APP_DISPLAY_NAME} · 只读工作区")
            self.heading.setText("业务对账发现差异，当前可查历史记录。余额、库存汇总和派生报表待核对。")
            report = assessment.report
            issue_error = DatabaseRestoreError("启动业务对账发现差异")
            self.error_id = diagnostics.handled(issue_error)
            error_number = f"\n错误编号 {self.error_id[:8]}" if self.error_id else ""
            self.details.setPlainText(f"业务库 {self.db_path}\n{report.format_text()}{error_number}")
            self.history.search()
            if all(issue.code == "CENTS_TYPE" and issue.entity_type == "suppliers" for issue in report.issues):
                try:
                    balances = HistoricalRepairService(self.db_path).preview_missing_supplier_balances()
                except Exception as exc:
                    diagnostics.handled(exc)
                else:
                    self.repair_button.setVisible(bool(balances))
            return

        self.setWindowTitle(f"{APP_DISPLAY_NAME} · 数据恢复")
        self.heading.setText("启动检查未通过。可查看问题、导出诊断或预检备份。")
        error = assessment.error
        code = "UNEXPECTED_EXCEPTION"
        if isinstance(error, NewerDatabaseError):
            code = "DB_VERSION_NEWER"
            self.restore_button.hide()
        elif isinstance(error, DatabaseMigrationError):
            code = "DB_MIGRATION_FAILED"
        self.error_id = diagnostics.handled(error, code) if error else None
        lines = [f"业务库 {self.db_path}", f"失败阶段 {assessment.failed_stage}", str(error)]
        backup = getattr(error, "backup", None) or getattr(error, "safety_backup", None) or assessment.migration_backup
        if backup:
            lines.append(f"安全备份 {backup.path}")
        if rollback := getattr(error, "rollback_status", None):
            lines.append(f"回滚结果 {rollback}")
        if self.error_id:
            lines.append(f"错误编号 {self.error_id[:8]}")
        self.details.setPlainText("\n".join(lines))
        self._list_backups()

    def _list_backups(self):
        self.backups.clear()
        self.backups.addItem("手动选择 SQLite 备份…", None)
        try:
            paths = sorted((self.db_path.parent / "backup").glob("*.db"), reverse=True)
            for path in paths:
                if path.is_file():
                    self.backups.addItem(path.name, str(path))
        except OSError:
            self.backups.setToolTip("无法列出备份目录。可以手动选择备份文件。")

    def _copy_details(self):
        QApplication.clipboard().setText(self.details.toPlainText())

    def _export_diagnostics(self):
        export_dialog(self, focus_error=self.error_id)

    def _recheck(self):
        assessment = inspect_database_startup(self.db_path, allow_upgrade=False)
        if assessment.mode is StartupMode.NORMAL:
            QMessageBox.information(self, "对账通过", "请重新启动 StockMate 进入正常模式。")
            self.accept()
        else:
            self._display(assessment)

    def _repair(self):
        repair = HistoricalRepairService(self.db_path)
        try:
            balances = repair.preview_missing_supplier_balances()
            if not balances:
                QMessageBox.information(self, "需要重新核对", "当前异常没有符合条件的供应商余额修复项。")
                return
            if not confirm_supplier_balance_repair(self, balances):
                return
            backup = repair.apply_missing_supplier_balances(balances)
        except Exception as exc:
            backup = getattr(exc, "safety_backup", None)
            details = str(exc) + (f"\n安全备份 {backup.path}" if backup else "")
            error_dialog(self, "供应商余额修复失败", details, diagnostics.handled(exc))
            return
        QMessageBox.information(self, "对账通过", f"安全备份 {backup.path}\n请重新启动 StockMate 进入正常模式。")
        self.accept()

    def _restore(self):
        file_path = self.backups.currentData()
        if not file_path:
            file_path, _ = QFileDialog.getOpenFileName(
                self, "选择 SQLite 数据库备份", str(self.db_path.parent / "backup"),
                "SQLite 数据库 (*.db);;所有文件 (*.*)",
            )
        if file_path and restore_backup_interactively(self, Path(file_path), self.db_path):
            self.accept()
