"""Read-only history and recovery UI for a database blocked at startup."""

from contextlib import ExitStack
from pathlib import Path

from PyQt6.QtCore import QRegularExpression, Qt
from PyQt6.QtGui import QRegularExpressionValidator
from PyQt6.QtWidgets import (
    QAbstractItemView, QApplication, QComboBox, QDialog, QHBoxLayout,
    QLabel, QLineEdit, QMessageBox, QPlainTextEdit, QPushButton, QTableWidget,
    QTableWidgetItem, QVBoxLayout, QWidget,
)

from src import diagnostics
from src.models.connection import DatabaseRestoreError, PendingRestore, restrict_database_writes, get_database_path
from src.models.database_overview import supplier_names
from src.models.migrations import DatabaseMigrationError, NewerDatabaseError
from src.models.startup_history import read_startup_history
from src.services.database_service import (
    StartupMode, RestoreRollbackError, apply_database_restore, inspect_database_startup, prepare_database_restore,
)
from src.services.historical_repair_service import HistoricalRepairService
from src.ui.background_tasks import has_background_tasks, wait_for_database
from src.ui.diagnostic_dialog import error_dialog, export_dialog
from src.ui.data_center import DataCenter, RestoreComparison
from src.ui.repair_center import RepairCenter
from src.ui.display_labels import event_label, format_source_label
from src.utils.money import format_yuan
from src.version import APP_DISPLAY_NAME


def repair_preview(path, balances):
    names = supplier_names(path, balances)
    lines = []
    for number, cents in balances.items():
        label = "应付" if cents > 0 else "预付或待退" if cents < 0 else "已结清"
        lines.append(f"{names.get(number, '供应商')}（#{number}）   缺失 → {label} {format_yuan(abs(cents), decimals=2)}")
    return "\n".join(lines)


def confirm_supplier_balance_repair(parent, balances: dict[int, int]) -> bool:
    preview = repair_preview(getattr(parent, "db_path", None) or get_database_path(), balances)
    return QMessageBox.question(
        parent, "修复供应商余额",
        "旧库中以下供应商的余额为空。确认后将先创建安全备份，再按应付账本重算余额。"
        "全量对账通过后才会保存修复。\n\n" + preview,
        defaultButton=QMessageBox.StandardButton.No,
    ) == QMessageBox.StandardButton.Yes


def offer_restart(parent, message):
    parent.restart_requested = QMessageBox.question(
        parent, "重新启动 StockMate", message + "\n\n立即重新启动并重新检查数据？选择“否”将退出程序。",
        defaultButton=QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes


def restore_backup_interactively(parent, file_path, db_path, *, backup_format="sqlite") -> bool:
    """Return True only when the caller must exit (success or failed rollback)."""
    if has_background_tasks(parent):
        QMessageBox.information(parent, "任务进行中", "请等当前导出完成后再恢复。")
        return False
    result = None
    try:
        status = getattr(parent, "regular_backup", None)
        backup = status.last_success if status else None
        expected = backup.sha256 if backup and backup.path == Path(file_path).resolve() else None
        with restrict_database_writes(db_path), ExitStack() as workspace:
            def preview():
                return workspace.enter_context(prepare_database_restore(
                    file_path, db_path, backup_format=backup_format, expected_digest=expected))

            prepared = wait_for_database(parent, "正在隔离副本中验证备份并完成对账…", preview)
            dialog = RestoreComparison(parent, prepared, recovery=isinstance(parent, StartupRecoveryWindow))
            dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return False
            result = wait_for_database(parent, "正在备份当前数据、恢复并复核…",
                                       lambda: apply_database_restore(prepared, db_path))
    except Exception as exc:
        if result is not None:
            diagnostics.handled(exc)
            QMessageBox.warning(parent, "已恢复，程序将退出", "替换和复核已完成，但未能清理临时文件。请重新启动。")
            return True
        backup = getattr(exc, "safety_backup", None)
        safety = str(backup.path) if backup else "无已验证备份"
        if isinstance(exc, RestoreRollbackError):
            diagnostics.handled(exc)
            QMessageBox.critical(parent, "恢复状态未核实，程序将退出", f"{exc}\n安全备份：{safety}")
            return True
        error_dialog(parent, "恢复失败", f"{exc}\n\n安全备份：{safety}", diagnostics.handled(exc))
        return False
    safety = str(result.safety_backup.path) if result.safety_backup else "原数据库不存在"
    offer_restart(parent, f"已完整恢复备份并通过复核。\n安全备份：{safety}")
    return True


def _single_receipt_change(plan):
    if len(plan.repairable) == 1:
        item = plan.repairable[0]
        if (item.entity_type == "quotes" and type(item.before["received_amount_cents"]) is int
                and item.before["received_amount_cents"] != item.after["received_amount_cents"]):
            return item
    return None


def _confirm_receipt(parent, item):
    delta = item.after["received_amount_cents"] - item.before["received_amount_cents"]
    box = QMessageBox(parent)
    box.setWindowTitle("确认重算已收金额")
    box.setTextFormat(Qt.TextFormat.PlainText)
    box.setText(f"{item.summary()}\n显示已收将{'增加' if delta > 0 else '减少'} "
                f"{format_yuan(abs(delta), decimals=2)}。\n\n核对依据：{item.evidence}。\n\n"
                "请与收款原单核对。确认后将先验证安全备份，只重算这笔报价的已收与结清状态，"
                "不会收款或退款。全部复核通过才保存，随后需重新启动。")
    confirm = box.addButton("备份并重算", QMessageBox.ButtonRole.AcceptRole)
    cancel = box.addButton("暂不处理", QMessageBox.ButtonRole.RejectRole)
    box.setDefaultButton(cancel)
    box.exec()
    return box.clickedButton() == confirm


def review_and_repair(parent, plan, *, quick_supplier=False, quick_quote=False):
    """The main window and restricted startup use the same guarded commit."""
    if has_background_tasks(parent):
        QMessageBox.information(parent, "任务进行中", "请等待当前任务完成后再修复。")
        return False
    try:
        if quick_supplier:
            balances = {item.entity_id: item.after["balance_cents"] for item in plan.repairable}
            if not confirm_supplier_balance_repair(parent, balances):
                return False
        elif quick_quote and (item := _single_receipt_change(plan)):
            if not _confirm_receipt(parent, item):
                return False
        else:
            dialog = RepairCenter(parent, parent.db_path, plan)
            dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return False
            plan = dialog.plan
        service = HistoricalRepairService(parent.db_path)
        result = wait_for_database(parent, "正在验证备份、重算并复核全部账目…",
                                   lambda: service.apply(plan, reason="用户确认自助修复"))
    except Exception as exc:
        backup = getattr(exc, "safety_backup", None)
        details = str(exc) + (f"\n安全备份 {backup.path}" if backup else "\n无已验证的安全备份")
        error_dialog(parent, "修复失败，请重新检查", details, diagnostics.handled(exc))
        return False
    items = "、".join(item.title for item in result.applied[:5])
    offer_restart(parent, f"已修复 {len(result.applied)} 项，全量对账通过。\n{items}\n安全备份 {result.backup.path}")
    return True


class StartupHistory(QWidget):
    _TYPES = {
        "receivable": "客户收款", "payable": "供应商付款", "payment": "收付款", "reversal": "冲销",
        "purchase_receipt": "采购入库", "sales_shipment": "销售出库", "sales_return": "销售退货",
        "purchase_return": "采购退货", "migration_adjustment": "历史迁移",
    }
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
        self.table.setStyleSheet("QTableWidget::item { padding: 0 6px; }")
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
                elif kind == "ledger" and column_index == 2:
                    value = event_label(value)
                elif kind == "ledger" and column_index == 6 and isinstance(value, str):
                    value = format_source_label(value)
                elif columns[column_index] in ("类型", "记录类别"):
                    value = self._TYPES.get(value, value)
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
        self.heading.setTextFormat(Qt.TextFormat.PlainText)
        self.heading.setStyleSheet("font-weight:bold;font-size:15px")
        self.heading.setWordWrap(True)
        layout.addWidget(self.heading)
        self.summary = QPlainTextEdit()
        self.summary.setReadOnly(True)
        self.summary.setMaximumHeight(108)
        layout.addWidget(self.summary)
        toggle = QPushButton("查看 / 收起技术详情")
        toggle.setCheckable(True)
        layout.addWidget(toggle)
        self.details = QPlainTextEdit()
        self.details.setReadOnly(True)
        self.details.hide()
        toggle.toggled.connect(self.details.setVisible)
        layout.addWidget(self.details, 1)
        self.history = StartupHistory(self.db_path, self)
        layout.addWidget(self.history, 3)
        controls = QHBoxLayout()
        layout.addLayout(controls)
        for label, handler in (
            ("复制问题明细", self._copy_details), ("导出诊断包…", self._export_diagnostics),
            ("重新检查", self._recheck),
        ):
            button = QPushButton(label)
            button.clicked.connect(handler)
            controls.addWidget(button)
        self.center_button = QPushButton("数据管理中心（只读）")
        self.center_button.clicked.connect(lambda: DataCenter(self, self.db_path, readonly=True).exec())
        controls.addWidget(self.center_button)
        self.review_button = QPushButton("核对与修复记录…")
        self.review_button.clicked.connect(self._review)
        controls.addWidget(self.review_button)
        self.repair_button = QPushButton("备份并修复…")
        self.repair_button.clicked.connect(self._repair)
        controls.addWidget(self.repair_button)
        self.restore_button = QPushButton("历史备份与恢复预检…")
        self.restore_button.clicked.connect(self._restore)
        controls.addWidget(self.restore_button)
        controls.addStretch()
        from PyQt6.QtGui import QShortcut
        self.search_button = QPushButton("搜索历史  Ctrl+K")
        self.search_button.clicked.connect(self.search_history)
        controls.insertWidget(0,self.search_button)
        self.search_key = QShortcut("Ctrl+K", self, activated=self.search_history)
        self._display(assessment)

    def search_history(self):
        if self.assessment.mode is StartupMode.READ_ONLY:
            from src.ui.search import SearchWindow
            if not hasattr(self,"search_dialog"):
                self.search_dialog = SearchWindow(self, self.db_path, readonly=True)
            self.search_dialog.edit.setFocus()
            self.search_dialog.exec()

    def done(self, result):
        if has_background_tasks(self):
            QMessageBox.information(self, "诊断包正在导出", "请等待导出完成后退出。")
            return
        super().done(result)

    def _display(self, assessment):
        self.assessment = assessment
        read_only = assessment.mode is StartupMode.READ_ONLY
        self.search_button.setVisible(read_only)
        self.search_key.setEnabled(read_only)
        self.history.setVisible(read_only)
        self.center_button.setVisible(read_only)
        self.restore_button.setVisible(not read_only)
        self.repair_button.hide()
        self.review_button.setVisible(read_only)
        self.plan = None
        if read_only:
            self.setWindowTitle(f"{APP_DISPLAY_NAME} · 只读工作区")
            self.heading.setText("需要处理 · 业务对账发现差异。可以继续查看历史，暂时不能新增或修改业务。")
            self.summary.setPlainText(f"当前业务库：{self.db_path}\n余额、库存汇总和报表暂停展示。请核对原始凭证或导出诊断包。")
            report = assessment.report
            issue_error = DatabaseRestoreError("启动业务对账发现差异")
            self.error_id = diagnostics.handled(issue_error)
            error_number = f"\n错误编号 {self.error_id[:8]}" if self.error_id else ""
            self.details.setPlainText(f"业务库 {self.db_path}\n{report.format_text()}{error_number}")
            self.history.search()
            if assessment.original_path:
                self.heading.setText("隔离升级未通过。仅供查看历史，原业务库未切换。")
                self.summary.setPlainText(f"原库 {assessment.original_path}\n当前显示隔离副本 {self.db_path}")
                self.review_button.hide()
                return
            try:
                self.plan = wait_for_database(self, "正在隔离试算可修复的项目…",
                                               HistoricalRepairService(self.db_path).audit)
            except Exception as exc:
                diagnostics.handled(exc)
                self.summary.appendPlainText(f"未能完成隔离试算：{exc}")
                self.review_button.hide()
                return
            changes = self.plan.repairable
            if changes:
                self.quick_supplier = all(item.entity_type == "suppliers" and item.before["balance_cents"] is None
                                          for item in changes)
                label = (f"{len(changes)} 位供应商的应付余额记录不完整" if self.quick_supplier
                         else f"{len(changes)} 项显示数据与业务证据不一致")
                self.heading.setText(f"可修复 · {label}。可以继续只读查看，暂时不能新增或修改业务。")
                lines = [f"隔离试算通过，将在修复前创建安全备份。当前库：{self.db_path}"]
                lines.extend(item.summary() for item in changes)
                self.summary.setPlainText("\n".join(lines))
                quick_quote = _single_receipt_change(self.plan)
                self.repair_button.setText("核对并重算已收…" if quick_quote else "备份并修复…")
                self.repair_button.setVisible(bool(self.quick_supplier or quick_quote))
                self.review_button.setText("核对与修复记录…" if self.quick_supplier else "查看依据并修复…")
            else:
                self.review_button.setText("核对与修复记录…")
                self.summary.appendPlainText(self.plan.blocked)
            return

        self.setWindowTitle(f"{APP_DISPLAY_NAME} · 数据恢复")
        self.heading.setText(f"需要处理 · {assessment.failed_stage}未通过。已暂停业务，请导出诊断或预检备份。")
        error = assessment.error
        code = "UNEXPECTED_EXCEPTION"
        if isinstance(error, PendingRestore):
            self.heading.setText("上次整库恢复尚未核实。已停止写入。请保留数据库、恢复标记和备份，导出诊断并联系支持。")
            self.restore_button.hide()
        elif isinstance(error, NewerDatabaseError):
            code = "DB_VERSION_NEWER"
            self.heading.setText("数据库由更高版本的程序使用。请安装支持该数据库的新版 StockMate，本版本不能写入或替换。")
            self.restore_button.hide()
        elif isinstance(error, DatabaseMigrationError):
            code = "DB_MIGRATION_FAILED"
        self.error_id = diagnostics.handled(error, code) if error else None
        lines = [f"业务库 {self.db_path}", f"失败阶段 {assessment.failed_stage}", str(error)]
        if isinstance(error, PendingRestore):
            lines.append(f"备份目录 {self.db_path.parent / 'backup'}")
        backup = getattr(error, "backup", None) or getattr(error, "safety_backup", None) or assessment.migration_backup
        if backup:
            lines.append(f"安全备份 {backup.path}")
        if rollback := getattr(error, "rollback_status", None):
            lines.append(f"回滚结果 {rollback}")
        self.summary.setPlainText("\n".join([lines[0], *lines[3:]]))
        if self.error_id:
            lines.append(f"错误编号 {self.error_id[:8]}")
        self.details.setPlainText("\n".join(lines))

    def _copy_details(self):
        QApplication.clipboard().setText(self.details.toPlainText())

    def _export_diagnostics(self):
        export_dialog(self, focus_error=self.error_id)

    def _recheck(self):
        if self.assessment.original_path:
            offer_restart(self, "请重启后从原库重新试算，隔离副本不会切换为业务库。")
            self.accept()
            return
        assessment = wait_for_database(self, "正在重新检查数据…",
            lambda: inspect_database_startup(self.db_path, allow_upgrade=False))
        if assessment.mode is StartupMode.NORMAL:
            offer_restart(self, "对账通过。")
            self.accept()
        else:
            self._display(assessment)

    def _review(self):
        if self.plan and review_and_repair(self, self.plan):
            self.accept()

    def _repair(self):
        if self.plan and self.plan.repairable:
            if review_and_repair(self, self.plan, quick_supplier=self.quick_supplier, quick_quote=True):
                self.accept()

    def _restore(self):
        picker = DataCenter(self, self.db_path, recovery=True)
        if not picker.exec() or not picker.restore_path:
            return
        path = picker.restore_path
        fmt = "json" if path.suffix.lower() == ".json" else "sqlite"
        if restore_backup_interactively(self, path, self.db_path, backup_format=fmt):
            self.accept()
