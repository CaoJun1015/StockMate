"""Retry a submitted form with its original arguments, or just refresh a saved form."""

import sqlite3
from functools import wraps
from PyQt6.QtWidgets import QMessageBox, QPushButton

from src import diagnostics
from src.models.connection import DatabaseWriteBlocked
from src.services.exceptions import ServiceError


class UnknownSubmission(ServiceError):
    """The user closed the retry prompt without knowing the outcome."""


def submit_document(parent, write, *args, check_history=False, **kwargs):
    previous_outcome = diagnostics.outcome.get()
    while True:
        try:
            return write(*args, **kwargs)
        except ServiceError:
            raise
        except DatabaseWriteBlocked as exc:
            # The write gate declined this attempt before commit. Do not retry it.
            raise ServiceError(str(exc)) from exc
        except Exception as exc:
            diagnostics.handled(exc)
            code = getattr(exc, "sqlite_errorcode", 0) & 255
            if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_FULL):
                reason = "磁盘空间不足" if code == sqlite3.SQLITE_FULL else "数据库正在使用"
                choice = QMessageBox.warning(parent, "保存未完成", reason + "，请处理后用原单重试。",
                                             QMessageBox.StandardButton.Retry | QMessageBox.StandardButton.Close,
                                             QMessageBox.StandardButton.Close)
                if choice == QMessageBox.StandardButton.Retry:
                    diagnostics.outcome.set(previous_outcome)
                    continue
                raise ServiceError(reason + "，请核对业务记录。") from exc
            if check_history:
                box = QMessageBox(parent)
                box.setWindowTitle("保存结果待确认")
                box.setText("请用原单重试，或先核对流水。关闭后重新打开将创建新单。")
                retry = box.addButton("用原单重试", QMessageBox.ButtonRole.AcceptRole)
                history = box.addButton("核对流水", QMessageBox.ButtonRole.RejectRole)
                box.setDefaultButton(history)
                box.exec()
                if box.clickedButton() != retry:
                    raise UnknownSubmission("请先核对业务记录。") from exc
            else:
                answer = QMessageBox.warning(parent, "保存结果待确认",
                    "可以用原单重试。关闭后请先核对业务记录再新建单据。",
                    QMessageBox.StandardButton.Retry | QMessageBox.StandardButton.Close,
                    QMessageBox.StandardButton.Close)
                if answer != QMessageBox.StandardButton.Retry:
                    raise ServiceError("保存结果待确认，请核对业务记录。") from exc
            diagnostics.outcome.set(previous_outcome)


def refresh_saved_document(parent, refresh):
    previous_outcome = diagnostics.outcome.get()
    while True:
        try:
            refresh()
            return
        except Exception as exc:
            diagnostics.handled(exc, "REFRESH_FAILED")
            answer = QMessageBox.warning(parent, "记录已保存",
                "页面刷新失败。点击重试可重新加载已保存的记录。",
                QMessageBox.StandardButton.Retry | QMessageBox.StandardButton.Close,
                QMessageBox.StandardButton.Retry)
            if answer != QMessageBox.StandardButton.Retry:
                diagnostics.outcome.set("partial_success")
                return
            diagnostics.outcome.set(previous_outcome)


def guarded_action(action):
    """Prevent reentry during modal dialogs and signal-driven refreshes."""
    @wraps(action)
    def run(self, *unused):
        key = "_running_" + action.__name__
        if getattr(self, key, False):
            return
        setattr(self, key, True)
        button = self.sender()
        busy = isinstance(button, QPushButton)
        if busy:
            old = button.text()
            button.setEnabled(False)
            button.setText("处理中…")
        try:
            return action(self)
        finally:
            setattr(self, key, False)
            if busy:
                button.setText(old)
                button.setEnabled(True)
                if hasattr(self, "_update_action_states"):
                    self._update_action_states()
    return run
