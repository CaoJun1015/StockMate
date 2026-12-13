"""Retry a submitted form with its original arguments, or just refresh a saved form."""

from PyQt6.QtWidgets import QMessageBox

from src import diagnostics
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
        except Exception as exc:
            diagnostics.handled(exc)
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
