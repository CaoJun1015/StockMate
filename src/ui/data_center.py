"""Data identity, verified local copies and explicit restore comparison."""
import os
import sys
from datetime import datetime
from pathlib import Path

from PyQt6.QtCore import QFileSystemWatcher, Qt, QUrl
from PyQt6.QtGui import QDesktopServices
from PyQt6.QtWidgets import (
    QAbstractItemView, QApplication, QDialog, QFileDialog, QHBoxLayout, QHeaderView,
    QLabel, QMessageBox, QPushButton, QTabWidget, QTableWidget,
    QVBoxLayout, QWidget,
)

from src.models.database_overview import read_overview
from src.services.data_safety import (
    backup_history, backup_metadata, candidate_paths, check_backup_file,
    export_database_copy, other_sources,
)
from src.ui.background_tasks import has_background_tasks, start_background_task
from src.ui.diagnostic_dialog import export_dialog
from src.ui.tables import bind_current_row
from src.ui.utils import table_item
from src.ui.display_labels import event_label
from src.version import APP_VERSION


def _label(text):
    widget = QLabel()
    widget.setTextFormat(Qt.TextFormat.PlainText)
    widget.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    widget.setWordWrap(True)
    widget.setText(text)
    return widget


def _buttons(layout, *actions):
    row = QHBoxLayout()
    layout.addLayout(row)
    for title, handler in actions:
        button = QPushButton(title)
        button.setAutoDefault(False)
        button.clicked.connect(handler)
        row.addWidget(button)
    row.addStretch()


def _table(headers):
    table = QTableWidget(0, len(headers))
    table.setHorizontalHeaderLabels(headers)
    table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
    table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    table.verticalHeader().hide()
    table.setWordWrap(False)
    table.setTextElideMode(Qt.TextElideMode.ElideMiddle)
    table.setStyleSheet("QTableWidget::item { padding: 0 8px; }")
    table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
    table.horizontalHeader().setStretchLastSection(True)
    return table


def _fill(table, rows):
    table.setRowCount(0)
    for index, row in enumerate(rows):
        table.insertRow(index)
        for column, value in enumerate(row):
            cell = table_item("未知" if value is None else value)
            if not cell.toolTip():
                cell.setToolTip(cell.text())
            table.setItem(index, column, cell)


def _history(parent, path, entry_id=None):
    from src.ui.startup_recovery import StartupHistory
    dialog = QDialog(parent)
    dialog.setWindowTitle("当前业务库 · 凭证明细")
    dialog.resize(840, 400)
    history = StartupHistory(path, dialog)
    QVBoxLayout(dialog).addWidget(history)
    history.view.setCurrentIndex(4)
    if entry_id is not None:
        history.record_id.setText(str(entry_id))
        history.search()
    dialog.exec()


def _open_folder(path):
    if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path.parent))):
        QMessageBox.warning(None, "无法打开目录", str(path.parent))


def _save_copy(parent, path, readonly):
    name = f"StockMate_{datetime.now():%Y%m%d_%H%M%S}.db"
    output, _ = QFileDialog.getSaveFileName(parent, "导出当前数据库副本", name, "SQLite (*.db)",
                                             options=QFileDialog.Option.DontConfirmOverwrite)
    if not output:
        return
    scope = "业务待核对，不能据此认定可恢复。" if readonly else "仅验证文件完整性。"
    reply = QMessageBox.question(
        parent, "确认导出完整业务数据",
        f"当前库：{path}\n另存为：{output}\n\n文件包含客户资料、交易、库存和账目，请仅交给可信人员。"
        f"\n{scope}如只需排查软件问题，建议导出脱敏诊断包。\n是否继续？",
        defaultButton=QMessageBox.StandardButton.No)
    if reply != QMessageBox.StandardButton.Yes:
        return
    try:
        info = export_database_copy(path, output)
    except Exception as exc:
        QMessageBox.warning(parent, "导出失败", str(exc))
        return
    box = QMessageBox(parent)
    box.setWindowTitle("副本已生成")
    box.setText(f"{info.path}\n生成时间 {datetime.now():%Y-%m-%d %H:%M:%S}\n{scope}\nSHA-256 {info.sha256}")
    folder = box.addButton("打开所在目录", QMessageBox.ButtonRole.ActionRole)
    box.addButton(QMessageBox.StandardButton.Close)
    box.exec()
    if box.clickedButton() == folder:
        _open_folder(info.path)


class RestoreComparison(QDialog):
    def __init__(self, parent, prepared, *, recovery=False):
        super().__init__(parent)
        self.setWindowTitle("确认整库恢复")
        self.resize(690, 460)
        layout = QVBoxLayout(self)
        path = prepared.target
        before = None
        if not path.exists():
            reason = "当前库不存在，将新建数据库。"
        elif recovery:
            reason = "启动检查未通过，当前库无法安全比较。"
        else:
            before = read_overview(path)
            reason = before.error
        after = read_overview(prepared.staged)
        _, stamp, generated = backup_metadata(prepared.source)
        when = ("生成时间 " if generated else "文件修改时间 ") + stamp
        layout.addWidget(_label(f"恢复预检通过 · {datetime.now():%H:%M:%S} · 结构、完整性、外键和业务对账通过\n"
                                f"备份：{prepared.source}  ·  {when}\n替换目标：{path}"))
        self.table = _table(["比较项", "当前业务库", "恢复后"])
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        rows = []
        risks = []
        if prepared.report.zero_prices:
            risks.append(f"含 {len(prepared.report.zero_prices)} 条零报价或零成本，请核对原单")
            details = QPushButton("查看零报价和零成本")
            details.clicked.connect(lambda: QMessageBox.information(
                self, "恢复前核对", "\n".join(prepared.report.zero_prices)))
            layout.addWidget(details)
        for key, title in (("latest", "最新凭证业务日期"), ("quotes", "报价记录"), ("payments", "收付款记录"),
                           ("customers", "客户记录"), ("suppliers", "供应商记录")):
            old = getattr(before, key) if before else None
            new = getattr(after, key)
            rows.append((title, old, new))
            if old is None or new is None:
                continue
            if key == "latest":
                if old != "暂无账本凭证" and (new == "暂无账本凭证" or new < old):
                    risks.append(f"备份业务日期更早，请核对 {old} 的业务")
            elif new < old:
                risks.append(f"{title}减少 {old-new} 条")
        _fill(self.table, rows)
        layout.addWidget(self.table)
        self.warning = _label("。".join(filter(None, (reason, *risks))))
        self.warning.setStyleSheet("color:#a33a12;font-weight:bold")
        layout.addWidget(self.warning)
        layout.addWidget(_label("将替换全部业务数据。记录数包含历史记录，未逐笔比较，数量相同也可能内容不同。"
                                "已有目标库将先创建安全备份，完成后须退出并重新启动。"))
        row = QHBoxLayout()
        layout.addLayout(row)
        cancel = QPushButton("取消")
        cancel.setDefault(True)
        cancel.clicked.connect(self.reject)
        row.addWidget(cancel)
        if before and not reason:
            history = QPushButton("查看当前凭证")
            history.clicked.connect(lambda: _history(self, path))
            row.addWidget(history)
        row.addStretch()
        confirm = QPushButton("确认整库恢复")
        confirm.setAutoDefault(False)
        confirm.clicked.connect(self.accept)
        row.addWidget(confirm)
        cancel.setFocus()


class DataCenter(QDialog):
    def __init__(self, parent, db_path, *, status=None, readonly=False, recovery=False):
        super().__init__(parent)
        self.path = Path(db_path).resolve()
        self.status = status
        self.readonly = readonly
        self.restore_path = None
        self.review_requested = False
        self.records = []
        self.setWindowTitle("数据管理中心" + (" · 仅可查历史" if readonly else ""))
        self.resize(960, 590)
        layout = QVBoxLayout(self)
        self.tabs = QTabWidget()
        layout.addWidget(self.tabs)
        if not recovery:
            self._current()
            self._candidates()
        if not readonly:
            self._timeline()
            self.tabs.currentChanged.connect(self._load_history)
            if recovery:
                self._load_history()

    def _page(self, title):
        page = QWidget()
        self.tabs.addTab(page, title)
        return QVBoxLayout(page)

    def _current(self):
        layout = self._page("当前业务库")
        info = read_overview(self.path)
        source = "当前 Windows 用户标准目录" if getattr(sys, "frozen", False) else "源码运行目录"
        if not getattr(sys, "frozen", False):
            if os.environ.get("DIAOHUO_DATA_DIR"):
                source = "源码环境变量指定目录"
        size = f"{info.size:,} 字节" if info.size is not None else "未知"
        self.identity = _label(f"正在使用  ·  {source}  ·  StockMate {APP_VERSION}  ·  schema {info.version or '未知'}"
                               f"  ·  主文件 {size}\n{self.path}")
        self.identity.setStyleSheet("font-size:14px;font-weight:bold")
        layout.addWidget(self.identity)
        _buttons(layout, ("打开数据目录", lambda: _open_folder(self.path)),
                 ("复制完整路径", lambda: QApplication.clipboard().setText(str(self.path))),
                 ("复制脱敏环境摘要", lambda: QApplication.clipboard().setText(
                     f"StockMate {APP_VERSION} / schema {info.version} / {sys.platform} / {source} / "
                     + ("仅可查历史" if self.readonly else "正常工作区"))))
        recent = info.recent
        entered = (recent[0][3] or "待核实") if recent else ("未知" if info.error else "暂无账本凭证")
        layout.addWidget(_label(f"最近业务日期  {info.latest or '未知'}\n最近凭证录入  {entered}（本地时间）"
                                f"    ·    摘要读取  {info.checked}"))
        if info.error:
            layout.addWidget(_label(info.error))
        elif not self.readonly:
            layout.addWidget(_label(f"客户 {info.customers}    供应商 {info.suppliers}    报价 {info.quotes}    "
                                    f"收付款 {info.payments}    ·    含软删除、冲销和更正等历史记录"))
        self.recent = _table(["凭证号", "业务日期", "业务类型", "录入时间（双击查看凭证）"])
        self.recent.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        _fill(self.recent, [(number, day, event_label(kind), stamp or "待核实")
                            for number, day, kind, stamp in recent])
        self.recent.cellDoubleClicked.connect(lambda row, col: _history(self, self.path, recent[row][0]))
        layout.addWidget(self.recent)
        if self.status:
            self.backup_message = _label("")
            layout.addWidget(self.backup_message)
            self._show_status()
            _buttons(layout, ("立即备份", self._backup),
                     ("数据健康与修复中心…", self._review),
                     ("历史备份与恢复", lambda: self.tabs.setCurrentWidget(self.timeline)))
        _buttons(layout, ("每日业务流水", self._daily), ("查看凭证", lambda: _history(self, self.path)),
                 ("导出脱敏诊断包（推荐）", lambda: export_dialog(self)),
                 ("导出当前数据库副本…", lambda: _save_copy(self, self.path, self.readonly)))

    def _daily(self):
        from src.ui.daily_flow import DailyFlow
        DailyFlow(self, self.path, readonly=self.readonly).exec()

    def _review(self):
        self.review_requested = True
        self.accept()

    def _show_status(self):
        backup = self.status.last_success or self.status.prior_verified
        message = "本次会话尚无成功备份，请在历史备份中检查文件。"
        if backup:
            try:
                _, stamp, generated = backup_metadata(backup.path)
                when = "生成时间" if generated else "文件修改时间"
                label = "最近成功备份" if self.status.last_success else "最近可通过文件检查的历史备份"
                message = f"{label}  ·  {when} {stamp}  ·  文件检查通过，恢复前仍需预检"
            except OSError:
                message = "上次成功备份的文件已无法定位"
        if self.status.error:
            message += f"\n最近尝试失败：{self.status.error}，请检查可用空间和目录权限后重试。"
        self.backup_message.setText(message)

    def _backup(self):
        self.parent().on_create_database_backup()
        self._show_status()

    def _candidates(self):
        layout = self._page("其他数据库")
        layout.addWidget(_label("以下仅用于比较，不会切换、合并或覆盖当前库。其他旧版本目录请手动定位。"
                                "需要使用旧库时，请关闭旧程序，按来源确认或整库恢复流程办理。"))
        _buttons(layout, ("检测历史库", self._detect), ("手动选择文件比较…", self._locate))
        self.sources = _table(["来源", "版本", "最近业务日期", "客户", "供应商", "报价", "收付款", "状态", "数据库路径"])
        layout.addWidget(self.sources)
        self.source_message = _label("仅检测当前程序旁的 data 和历史环境变量目录。")
        layout.addWidget(self.source_message)
        self.manual = []

    def _locate(self):
        name, _ = QFileDialog.getOpenFileName(self, "只读比较旧库", "", "SQLite (*.db);;所有文件 (*)")
        if name:
            self.manual.append(("手动定位", Path(name)))
            self._detect()

    def _detect(self):
        matches = other_sources(self.path, candidate_paths(self.path) + self.manual)
        items = [("正在使用", read_overview(self.path)), *matches]
        _fill(self.sources, [(label, item.version, item.latest, item.customers, item.suppliers, item.quotes,
                              item.payments, item.error or "可读取", item.path) for label, item in items])
        self.source_message.setText(f"发现 {len(matches)} 个候选位置。日期和记录数仅供识别。")

    def _timeline(self):
        layout = self._page("历史备份与恢复")
        self.timeline = layout.parentWidget()
        layout.addWidget(_label("先选择文件检查完整性，再进行恢复预检。修复前的备份可能仍有业务差异。"))
        self.history = _table(["时间", "类型", "业务日期", "报价", "收付款", "验证结果", "文件路径"])
        layout.addWidget(self.history)
        bind_current_row(self.history, self._selection)
        self.watcher = QFileSystemWatcher(self)
        self.watcher.fileChanged.connect(self._invalidate)
        self.watcher.directoryChanged.connect(self._invalidate)
        self.note = _label("")
        layout.addWidget(self.note)
        _buttons(layout, ("刷新", self._load_history), ("检查所选文件", self._check_file),
                 ("预检并恢复所选备份…", self._choose), ("选择其他 SQLite / JSON…", self._external))

    def _load_history(self):
        if self.tabs.currentWidget() != self.timeline or has_background_tasks(self):
            return
        watched = self.watcher.files() + self.watcher.directories()
        if watched:
            self.watcher.removePaths(watched)
        self.history.setRowCount(0)
        self.records = []
        self.note.setText("正在只读加载备份摘要…")
        path = self.path
        start_background_task(self, "history", lambda: backup_history(path), self._loaded, self.note.setText)

    def _loaded(self, records):
        self.records = records
        _fill(self.history, [(r.time + ("" if r.generated else "（修改）"), r.kind, r.overview.latest,
                              r.overview.quotes, r.overview.payments, "待检查", r.overview.path) for r in records])
        self.note.setText(f"找到 {len(records)} 份本地备份。文件检查通过后仍需恢复预检。")

    def _invalidate(self, changed):
        path = Path(changed)
        for index, record in enumerate(self.records):
            if path in (record.overview.path, record.overview.path.parent):
                self.history.item(index, 5).setText("待重新检查")
        self.note.setText("备份目录或文件有变化，请刷新后重新核对。")

    def _selection(self):
        index = self.history.currentRow()
        if 0 <= index < len(self.records):
            item = self.records[index].overview
            self.note.setText(str(item.path) + ("\n" + item.error if item.error else ""))
        else:
            self.note.setText("请选择一份备份。")

    def _selected(self):
        index = self.history.currentRow()
        if index < 0 or index >= len(self.records):
            self.note.setText("请先选择一份备份。")
            return None
        return self.records[index].overview.path

    def _check_file(self):
        path = self._selected()
        if not path:
            return
        backup = self.status.last_success if self.status else None
        expected = backup.sha256 if backup and backup.path == path else None
        item = self.history.item(self.history.currentRow(), 5)
        try:
            digest = check_backup_file(path, expected)
        except Exception as exc:
            item.setText(f"检查失败 {datetime.now():%H:%M:%S}")
            self.note.setText(str(exc))
            return
        item.setText(f"文件检查通过 {datetime.now():%H:%M:%S}")
        self.watcher.addPaths([str(path), str(path.parent)])
        check = "与生成时摘要一致" if expected else "无原始摘要可比"
        self.note.setText(f"{path}\nSHA-256 {digest}（{check}）\n仅代表检查时的文件状态，恢复前会重新预检。")

    def _choose(self):
        path = self._selected()
        if path:
            self.restore_path = path
            self.accept()

    def _external(self):
        name, _ = QFileDialog.getOpenFileName(self, "选择备份", str(self.path.parent / "backup"),
                                              "StockMate 备份 (*.db *.json)")
        if name:
            self.restore_path = Path(name)
            self.accept()

    def done(self, result):
        if has_background_tasks(self):
            self.review_requested = False
            self.restore_path = None
            QMessageBox.information(self, "任务进行中", "请等待当前任务完成。")
            return
        super().done(result)
        self.deleteLater()
