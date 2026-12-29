"""Keep a master row and its history bound to a single party, including after sorting."""
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QTableWidgetItem

from src import diagnostics
from src.models.queries import party_history_snapshot
from src.ui.tables import bind_current_row, key_at
from src.ui.utils import party_summary, refreshing_table
from src.utils.money import format_yuan


class PartyHistory:
    def __init__(self, kind, master, label, history, db_path):
        self.kind, self.master, self.label, self.history = kind, master, label, history
        self.db_path = db_path
        self.prompt = label.text()
        self.label.setTextFormat(Qt.TextFormat.PlainText)
        self.label.setWordWrap(True)
        bind_current_row(master, self.refresh)

    def clear(self, text=None):
        self.history.setRowCount(0)
        self.label.setText(text or self.prompt)

    def refresh(self):
        key = key_at(self.master)
        if key is None:
            self.clear()
            return
        try:
            party, data = party_history_snapshot(self.kind, int(key), self.db_path)
            if key_at(self.master) != key:
                return
            if party["name"] != self.master.item(self.master.currentRow(), 1).text():
                self.clear("档案名称已变化，请刷新列表。")
                return
            customer = self.kind == "customer"
            if customer:
                summary = (f"客户: {party['name']} #{key} | 实际出库: {data['total_quotes']}单 | "
                           f"净销售: {format_yuan(data['total_amount_cents'])} | "
                           f"实际毛利: {format_yuan(data['total_profit_cents'])}")
                rows = data["history"]
            else:
                rows = data
                total = sum(r["purchase_price_cents"] * r["quantity"] for r in rows)
                summary = f"上游: {party['name']} #{key} | 总批次数: {len(rows)} | 总金额: {format_yuan(total)}"
            summary += "\n" + party_summary(party, customer)
            if customer and not data["history_complete"]:
                summary += " | 账本启用前历史不完整，未计入实际口径"
            with refreshing_table(self.history, 0):
                self.history.setRowCount(len(rows))
                for i, row in enumerate(rows):
                    if customer:
                        values = (row["business_date"], row["series"], row["cpu"], row["actual_quantity"],
                                  format_yuan(row["actual_cost_cents"]), format_yuan(row["actual_sales_cents"]),
                                  format_yuan(row["actual_profit_cents"]), row["remark"])
                    else:
                        price = row["purchase_price_cents"]
                        values = (row["date"], row["series"], row["cpu"], row["quantity"],
                                  format_yuan(price), format_yuan(price * row["quantity"]), row["remark"])
                    for column, value in enumerate(values):
                        cell = QTableWidgetItem("" if value is None else str(value))
                        if column == 0:
                            cell.setData(Qt.ItemDataRole.UserRole, row["id"])
                        self.history.setItem(i, column, cell)
                if not hasattr(self.history, "browse"):
                    self.history.resizeColumnsToContents()
            self.label.setText(summary)
        except Exception as exc:
            self.clear(f"档案 #{key} 明细读取失败，请点击刷新重试。")
            diagnostics.handled(exc, "REFRESH_FAILED")
