"""Qt adapters for local support and action/refresh boundaries."""
from functools import wraps
import inspect
from datetime import datetime
import uuid
import time

from PyQt6.QtWidgets import QApplication, QDialog, QComboBox, QFileDialog, QVBoxLayout, QLineEdit, QTextEdit, QPushButton, QMessageBox
from src import diagnostics as diag
from src.ui.background_tasks import start_background_task


def export_dialog(parent=None, days=7, current_only=False, focus_error=None, symptom=None):
    session = diag.session
    if not session:
        QMessageBox.warning(parent, "诊断记录受限", "本次会话无法初始化。")
        return
    default = f"StockMate_Diagnostics_{datetime.now():%Y%m%d_%H%M%S}_{session.id[:8]}.zip"
    path, _ = QFileDialog.getSaveFileName(parent, "保存本地诊断包", default, "ZIP (*.zip)")
    if not path:
        return
    def failed(message):
        QMessageBox.warning(parent, "导出失败", message)
    def exported(target):
        from PyQt6.QtGui import QDesktopServices
        from PyQt6.QtCore import QUrl
        box = QMessageBox(parent)
        box.setWindowTitle("诊断包已导出")
        box.setText(str(target))
        folder = box.addButton("打开所在文件夹", QMessageBox.ButtonRole.ActionRole)
        box.addButton(QMessageBox.StandardButton.Close)
        box.exec()
        if box.clickedButton() == folder:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(target.parent)))
    if parent is None:
        try:
            exported(session.export(path, days, current_only, focus_error, symptom))
        except Exception as exc:
            failed("请检查保存位置。错误编号 " + str(diag.handled(exc, "EXPORT_FAILED"))[:8])
    else:
        running = start_background_task(parent, "diagnostics", lambda: session.export(path, days, current_only, focus_error, symptom),
            exported, failed)
        if not running:
            QMessageBox.information(parent, "正在导出", "请等待当前任务完成。")


def error_dialog(parent, title, message, identity):
    if not diag.session:
        return QMessageBox.warning(parent, title, message)
    number = (identity or "unknown")[:8]
    box = QMessageBox(parent)
    box.setWindowTitle(title)
    box.setText(f"{message}\n\n错误编号 {number}")
    box.addButton(QMessageBox.StandardButton.Close)
    copy = box.addButton("复制编号", QMessageBox.ButtonRole.ActionRole)
    export = box.addButton("导出诊断包…", QMessageBox.ButtonRole.ActionRole)
    box.exec()
    if box.clickedButton() == copy:
        QApplication.clipboard().setText(number)
    elif box.clickedButton() == export:
        # A modal error dialog may belong to a transient form.
        export_dialog(parent.window() if parent and not isinstance(parent.window(), QDialog) else None, focus_error=identity)


def viewer(parent):
    box = QDialog(parent)
    box.setWindowTitle("诊断日志")
    box.resize(760, 480)
    layout = QVBoxLayout(box)
    from PyQt6.QtGui import QDesktopServices
    from PyQt6.QtCore import QUrl
    from src.models.connection import get_database_path
    period = QComboBox()
    period.addItems(["最近 7 天", "最近 24 小时", "本次会话"])
    layout.addWidget(period)
    symptom = QComboBox()
    symptom.addItems(["问题描述（可选）", "操作无法完成", "已保存但显示未更新", "数据来源疑问", "其他软件异常"])
    layout.addWidget(symptom)
    search = QLineEdit()
    search.setPlaceholderText("按操作、阶段、结果或关联编号筛选")
    layout.addWidget(search)
    view = QTextEdit()
    view.setReadOnly(True)
    layout.addWidget(view)
    cached = []
    generation = 0
    running = False
    def render():
        session = diag.session
        if not session:
            view.setText("诊断记录受限")
            return
        rows = sorted(cached, key=lambda row: row["timestamp_utc"], reverse=True)
        lines = ["  ".join(str(row.get(k) or "") for k in ("timestamp_local", "action", "event", "result", "action_id", "event_id"))
                 + "  " + diag.ERROR_TEXT.get(row.get("error_code"), "") for row in rows]
        view.setPlainText(f"{session.info['app_version']} · {session.info['build_id']} · {session.id}\n业务库 {get_database_path()}\n日志 {session.directory or '内存'} · "
                          + ("记录受限" if session.restricted else "记录中") + "\n\n"
                          + "\n".join(line for line in lines if search.text() in line))
    def refresh():
        nonlocal generation
        generation += 1
        cached.clear()
        view.setPlainText("正在读取诊断日志…")
        if not running:
            load_latest()

    def load_latest():
        nonlocal running
        request = generation
        session = diag.session
        if not session:
            render()
            return
        index = period.currentIndex()
        running = True

        def finished(snapshot):
            nonlocal running
            running = False
            if request != generation:
                load_latest()
            elif snapshot is None:
                view.setPlainText("无法读取诊断日志，请尝试导出诊断包。")
            else:
                cached[:] = snapshot[0]
                render()

        start_background_task(parent, f"diagnostic-view-{id(box)}-{request}",
                              lambda: session.snapshot(1 if index == 1 else 7, index == 2, limit=200),
                              finished, lambda _: finished(None))
    search.textChanged.connect(render)
    period.currentIndexChanged.connect(refresh)
    def copy_error():
        session = diag.session
        if session:
            with session.guard:
                latest = max((r for r in cached if r["event"] == "error"), key=lambda r: r["timestamp_utc"], default=None)
            if latest:
                QApplication.clipboard().setText(latest["event_id"][:8])
    def open_logs():
        if diag.session and diag.session.directory:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(diag.session.directory)))
    for label, fn in (("刷新", refresh), ("复制最近错误编号", copy_error), ("打开日志目录", open_logs),
                      ("导出诊断包…", lambda: export_dialog(parent, 1 if period.currentIndex() == 1 else 7,
                                                            period.currentIndex() == 2, symptom=symptom.currentText()))):
        button = QPushButton(label)
        button.clicked.connect(fn)
        layout.addWidget(button)
    refresh()
    box.exec()


def tracked(name, *, query=False):
    def decorate(fn):
        accepts_args = len(inspect.signature(fn).parameters) > 1
        @wraps(fn)
        def call(widget, *args, **kwargs):
            token = diag.action.set((name, uuid.uuid4().hex))
            tx = diag.transaction_state.set(None)
            end = diag.outcome.set(None)
            diag.emit("action.started", "started", page=type(widget).__name__)
            try:
                value = fn(widget, *(args if accepts_args else ()), **kwargs)
                result = diag.outcome.get()
                if result is None:
                    result = "success" if query or diag.transaction_state.get() == "committed" else "cancelled"
                diag.emit("action.completed", result)
                return value
            except Exception as exc:
                committed = diag.transaction_state.get() == "committed"
                identity = diag.handled(exc, "REFRESH_FAILED" if committed else "UNEXPECTED_EXCEPTION")
                diag.emit("action.completed", "partial_success" if committed else "failed")
                error_dialog(widget, "操作提示", "操作已保存，页面刷新失败，请刷新查看。" if committed else str(exc), identity)
            finally:
                diag.outcome.reset(end)
                diag.transaction_state.reset(tx)
                diag.action.reset(token)
        return call
    return decorate


def refreshed(fn):
    accepts_positional = any(p.kind == p.POSITIONAL_OR_KEYWORD and p.name != "self"
                             for p in inspect.signature(fn).parameters.values())
    @wraps(fn)
    def run(widget, *args, **kwargs):
        page = type(widget).__name__
        independent = not diag.action.get()[1]
        token = diag.action.set(("refresh", uuid.uuid4().hex)) if independent else None
        trigger = diag.refresh_reason.get() if independent else "notification"
        if independent:
            diag.emit("action.started", "started", page=page)
        detail = diag.refresh_details.set({})
        started = time.monotonic()
        diag.emit("refresh.started", "started", page=page, trigger=trigger)
        try:
            if kwargs.pop("defer_refresh", False):
                widget.refresh_pending = True
                diag.refresh_details.set({"error_code": "REFRESH_DEFERRED"})
                result = None
            else:
                result = fn(widget, *(args if accepts_positional else ()), **kwargs)
                widget.refresh_pending = False
        except Exception as exc:
            diag.emit("refresh.completed", "failed", page=page, exc=exc, error_code="REFRESH_FAILED")
            if independent:
                diag.emit("action.completed", "failed")
            invalidate = getattr(widget, "invalidate_refresh", None)
            if invalidate is not None:
                widget.refresh_pending = True
                invalidate()
                # A manual reload has an inline retry. A save still needs its
                # existing "already committed, retry reading only" dialog.
                if independent:
                    diag.handled(exc, "REFRESH_FAILED")
                    return False
            raise
        else:
            duration = int((time.monotonic()-started)*1000)
            fields = diag.refresh_details.get()
            result_code = "skipped" if fields.get("error_code") else "success"
            diag.emit("refresh.completed", result_code, page=page, duration_ms=duration, trigger=trigger, **fields)
            if independent:
                diag.emit("action.completed", "success")
            return result
        finally:
            diag.refresh_details.reset(detail)
            if token is not None:
                diag.action.reset(token)
    return run
