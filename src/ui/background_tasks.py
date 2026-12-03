"""Small Qt worker wrapper for long, read-only work.  This is not a scheduler."""

from __future__ import annotations

import os
from contextvars import copy_context
from src import diagnostics
from uuid import uuid4
from pathlib import Path
from typing import Callable

from PyQt6.QtCore import QObject, QThread, QTimer, Qt, pyqtSignal, pyqtSlot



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
    return bool(getattr(owner, "_background_tasks", {}))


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
