"""Qt workers for read-only tasks and serialized database operations."""

from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor, wait
from contextvars import copy_context
from src import diagnostics
from uuid import uuid4
from pathlib import Path
from typing import Callable

from PyQt6.QtCore import QObject, QThread, QTimer, Qt, pyqtSignal, pyqtSlot
from PyQt6.QtWidgets import QApplication, QDialog, QLabel, QProgressBar, QVBoxLayout


class _DatabaseProgress(QDialog):
    """No early exit while a transaction or its verification may still be running."""

    def reject(self):
        pass

    def closeEvent(self, event):
        event.ignore()


def wait_for_database(owner, message, work, *, delay=0.20):
    """Run one service call off the GUI thread. Never expose a half-finished result.

    Work owns its SQLite connections. The caller keeps any write restriction,
    confirmation scope and temporary workspace alive until the worker has joined.
    """
    # Standalone, non-GUI checks have no Qt event loop to keep responsive.
    # Execute the exact same service call and propagate its original errors.
    if not isinstance(QApplication.instance(), QApplication):
        return work()
    if getattr(owner, "_waiting_for_database", False):
        raise RuntimeError("当前数据检查尚未完成")
    if owner is not None:
        owner._waiting_for_database = True
    dialog = None
    try:
        # Prepare the GUI before dispatch. Failure to create a widget must never
        # leave a restore running whose committed result the caller cannot see.
        dialog = _DatabaseProgress(owner)
        dialog.setAttribute(Qt.WidgetAttribute.WA_QuitOnClose, False)
        dialog.setWindowTitle("StockMate")
        dialog.setWindowFlag(Qt.WindowType.WindowCloseButtonHint, False)
        layout = QVBoxLayout(dialog)
        layout.addWidget(QLabel(message))
        progress = QProgressBar()
        progress.setRange(0, 0)
        layout.addWidget(progress)
        timer = QTimer(dialog)
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="stockmate-check") as pool:
            timer.timeout.connect(lambda: dialog.accept() if future.done() else None)
            future = pool.submit(copy_context().run, work)
            # Avoid flashing a dialog on small data sets. Keep waiting even
            # if the GUI event loop is asked to exit during the operation.
            if wait([future], timeout=delay).not_done:
                try:
                    timer.start(40)
                    try:
                        dialog.exec()
                    finally:
                        timer.stop()
                except RuntimeError as exc:
                    diagnostics.handled(exc)
            return future.result()
    finally:
        if dialog is not None:
            dialog.deleteLater()
        if owner is not None:
            owner._waiting_for_database = False


class _Worker(QObject):
    completed = pyqtSignal(object)
    failed = pyqtSignal(str)

    def __init__(self, work: Callable[[], object], failure_code):
        super().__init__()
        self.work = work
        self.failure_code = failure_code
        self.context = copy_context()

    @pyqtSlot()
    def run(self):
        try:
            self.completed.emit(self.context.run(self.work))
        except Exception as exc:
            identity = self.context.run(diagnostics.handled, exc, self.failure_code)
            message = "请检查保存位置是否可写、ZIP 是否被其他程序占用。" if self.failure_code == "EXPORT_FAILED" else str(exc)
            self.failed.emit(message + (f"（错误编号 {identity[:8]}）" if identity else ""))


class _CallbackProxy(QObject):
    def __init__(self, parent, on_success, on_failure):
        super().__init__(parent)
        self.context = copy_context()
        self.on_success = on_success
        self.on_failure = on_failure

    @pyqtSlot(object)
    def succeed(self, value):
        self.context.run(self.on_success, value)

    @pyqtSlot(str)
    def fail(self, message):
        self.context.run(self.on_failure, message)


def start_background_task(owner, key: str, work, on_success, on_failure) -> bool:
    """Start one keyed task and deliver every GUI callback on the main thread."""
    tasks = getattr(owner, "_background_tasks", None)
    if tasks is None:
        tasks = owner._background_tasks = {}
    if key in tasks:
        return False
    thread = QThread(owner)
    worker = _Worker(work, "EXPORT_FAILED" if key == "diagnostics" else "BACKGROUND_TASK_FAILED")
    callbacks = _CallbackProxy(owner, on_success, on_failure)
    worker.moveToThread(thread)
    tasks[key] = (thread, worker, callbacks)
    thread.started.connect(worker.run)
    worker.completed.connect(callbacks.succeed, Qt.ConnectionType.QueuedConnection)
    worker.failed.connect(callbacks.fail, Qt.ConnectionType.QueuedConnection)
    worker.completed.connect(thread.quit)
    worker.failed.connect(thread.quit)
    thread.finished.connect(worker.deleteLater)
    thread.finished.connect(callbacks.deleteLater)
    thread.finished.connect(lambda: tasks.pop(key, None))
    thread.finished.connect(thread.deleteLater)
    context = copy_context()
    def still_pending():
        if key in tasks and tasks[key][0] is thread:
            context.run(diagnostics.emit, "background.pending", "incomplete")
    QTimer.singleShot(10000, still_pending)
    thread.start()
    return True


def has_background_tasks(owner) -> bool:
    return bool(getattr(owner, "_background_tasks", {}) or getattr(owner, "_waiting_for_database", False))


def write_text_atomically(path, text: str) -> Path:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".{target.name}.{uuid4().hex}.tmp")
    try:
        temporary.write_text(text, encoding="utf-8")
        os.replace(temporary, target)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise
    return target
