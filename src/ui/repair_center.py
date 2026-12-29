"""Review all proposed changes together. The dialog cannot edit the computed values."""
import json
from datetime import datetime

from PyQt6.QtWidgets import (
    QDialog, QFileDialog, QHBoxLayout, QHeaderView, QMessageBox, QPlainTextEdit,
    QPushButton, QTabWidget, QVBoxLayout, QWidget,
)

from src.models.connection import pause_business_writes, restrict_database_writes
from src.models.repair_repository import repair_history
from src.services.historical_repair_service import HistoricalRepairService, LABELS, display_values
from src.services.reconciliation_service import ReconciliationService
from src.ui.background_tasks import wait_for_database
from src.ui.data_center import _fill, _label, _table
from src.ui.tables import bind_current_row


def check_workspace(parent, path, *, repair_service=None):
    """Protect the current shop until the GUI has classified the worker's result."""
    with restrict_database_writes(path):
        try:
            if repair_service is None:
                checker = ReconciliationService(path)
                result = report = wait_for_database(parent, "正在核对账本、库存和往来…",
                    lambda: checker.run(require_current=True))
            else:
                result = wait_for_database(parent, "正在核对原始记录并隔离试算…", repair_service.audit)
                report = result.report
        except Exception:
            pause_business_writes(path, "对账未完成，请重新检查。")
            raise
        if not report.is_clean:
            pause_business_writes(path, report.issues[0].message)
        return result


def _prior_values(kind, raw):
    try:
        return display_values(kind, json.loads(raw))
    except (ValueError, KeyError, TypeError):
        return raw or "未记录"


class RepairCenter(QDialog):
    def __init__(self, parent, path, plan):
        super().__init__(parent)
        self.setWindowTitle("数据健康与修复中心")
        self.resize(960, 560)
        self.service = HistoricalRepairService(path)
        layout = QVBoxLayout(self)
        self.title = _label("")
        self.title.setStyleSheet("font-size:16px;font-weight:bold")
        layout.addWidget(self.title)
        layout.addWidget(_label(f"当前业务库  {path}"))
        self.tabs = QTabWidget()
        layout.addWidget(self.tabs)
        page = QWidget()
        preview = QVBoxLayout(page)
        self.tabs.addTab(page, "检查结果与修复依据")
        self.changes = _table(["对象", "当前记录", "修复后"])
        self.changes.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        bind_current_row(self.changes, self._selected)
        preview.addWidget(self.changes, 2)
        self.details = QPlainTextEdit()
        self.details.setReadOnly(True)
        preview.addWidget(self.details, 1)
        self.history = _table(["本地时间", "对象", "修复前", "修复后", "依据"])
        self.tabs.addTab(self.history, "最近 100 项修复记录")
        self.tabs.currentChanged.connect(self._tab_changed)
        controls = QHBoxLayout()
        layout.addLayout(controls)
        self.export_button = QPushButton("导出核对报告…")
        for button, handler in ((QPushButton("重新检查"), self._refresh), (self.export_button, self._export)):
            button.setAutoDefault(False)
            button.clicked.connect(handler)
            controls.addWidget(button)
        controls.addStretch()
        close = QPushButton("关闭")
        close.setDefault(True)
        close.clicked.connect(self.reject)
        controls.addWidget(close)
        self.submit = QPushButton("备份并修复…")
        self.submit.setAutoDefault(False)
        self.submit.clicked.connect(self._confirm)
        controls.addWidget(self.submit)
        self._display(plan)

    def _display(self, plan):
        self.plan = plan
        self.tabs.setCurrentIndex(0)
        self.export_button.setEnabled(True)
        self.submit.setEnabled(bool(plan.repairable))
        self.changes.setVisible(bool(plan.repairable))
        if plan.repairable:
            self.title.setText(f"隔离试算通过  ·  可修复 {len(plan.repairable)} 项  ·  选中记录查看依据")
            _fill(self.changes, [(c.title, display_values(c.entity_type, c.before),
                                  display_values(c.entity_type, c.after)) for c in plan.repairable])
            self.changes.selectRow(0)
            self._selected()
        else:
            self.title.setText("对账通过，未发现异常" if plan.report.is_clean else "需要人工核对，已暂停全部修复")
            self.details.setPlainText(plan.format_text())

    def _selected(self):
        row = self.changes.currentRow()
        if 0 <= row < len(self.plan.repairable):
            change = self.plan.repairable[row]
            self.details.setPlainText(
                f"{change.summary()}\n依据：{change.evidence}\n\n"
                "只重算列表中的显示数据，原始交易、出入库流水和凭证不变。修复按整份清单一起提交。")
        elif self.plan.repairable:
            self.details.clear()

    def _tab_changed(self, index):
        self.submit.setVisible(index == 0)
        if index == 1:
            try:
                self.history.setRowCount(0)
                rows = repair_history(self.service.db_path)
                _fill(self.history, [(stamp, f"{LABELS.get(kind, kind)} #{number}",
                                      _prior_values(kind, before), _prior_values(kind, after), reason)
                                     for stamp, kind, number, before, after, reason in rows])
            except Exception as exc:
                QMessageBox.warning(self, "无法读取修复记录", str(exc))

    def _refresh(self):
        self.submit.setEnabled(False)
        self.export_button.setEnabled(False)
        try:
            self._display(check_workspace(self, self.service.db_path, repair_service=self.service))
        except Exception as exc:
            self.title.setText("复查未完成，原预览失效")
            self.changes.hide()
            self.details.setPlainText("请重新检查，确认当前库的状态和修复依据。")
            QMessageBox.warning(self, "无法重新检查", str(exc))

    def _export(self):
        path, _ = QFileDialog.getSaveFileName(
            self, "核对报告含业务信息，请另存为新文件",
            f"数据核对_{datetime.now():%Y%m%d_%H%M%S}.txt", "核对报告 (*.txt)")
        if path:
            try:
                self.service.export(self.plan, path)
            except OSError as exc:
                QMessageBox.warning(self, "无法导出，请使用新的文件名", str(exc))
            else:
                QMessageBox.information(self, "报告已导出", path)

    def _confirm(self):
        if not self.submit.isEnabled() or not self.plan.repairable:
            return
        answer = QMessageBox.question(
            self, "确认全部修复", f"将先验证安全备份，再重算清单中全部 {len(self.plan.repairable)} 项。"
            "任何一项复核失败都会回滚。本次不新增交易，修复完成后需重新启动。继续？",
            defaultButton=QMessageBox.StandardButton.No)
        if answer == QMessageBox.StandardButton.Yes:
            self.accept()
