"""Explicit recovery of the selected archived identity only."""
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QInputDialog, QMessageBox

from src.services.exceptions import ServiceError
from src.utils.money import format_yuan


def restore_party_dialog(parent, service):
    rows = service.archived()
    if not rows:
        QMessageBox.information(parent, "恢复原档案", "没有已归档记录。")
        return
    options = {f"#{r['id']}  {r['name']}  {r['deleted_at']}": r["id"] for r in rows}
    choice, ok = QInputDialog.getItem(parent, "恢复原档案", "请选择原 ID", list(options), 0, False)
    if not ok:
        return
    try:
        item = service.preview_restore(options[choice])
        reason, ok = QInputDialog.getText(parent, "恢复原档案", "请填写恢复理由")
        if not ok:
            return
        prompt = QMessageBox(parent)
        prompt.setWindowTitle("确认恢复原档案")
        prompt.setTextFormat(Qt.TextFormat.PlainText)
        prompt.setText(f"{item.name}  #{item.number}\n归档于 {item.archived_at}，原因 {item.reason or '未记录'}\n"
                       f"未结 {format_yuan(item.open_cents)}，可用款 {format_yuan(item.advance_cents)}，"
                       f"账本净额 {format_yuan(item.balance_cents)}\n待履行报价 {item.pending or '无'}\n"
                       f"同名活动档案 ID {item.namesakes or '无'}\n恢复理由 {reason}\n"
                       "只恢复这个 ID，保留原单、历史及资金分配。继续吗？")
        prompt.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        prompt.setDefaultButton(QMessageBox.StandardButton.No)
        if prompt.exec() == QMessageBox.StandardButton.Yes:
            service.restore(item, reason=reason)
            parent.main.refresh_after_write()
    except ServiceError as exc:
        QMessageBox.warning(parent, "无法恢复原档案", str(exc))
