"""Browse and reconcile original vouchers across a local date range."""
from io import BytesIO
from dataclasses import replace
from pathlib import Path

from PyQt6.QtCore import QDate, QSignalBlocker, Qt, QTimer
from PyQt6.QtWidgets import (
    QComboBox, QDateEdit, QDialog, QFileDialog, QHBoxLayout, QHeaderView, QMessageBox, QPushButton,
    QLineEdit, QTextEdit, QVBoxLayout,
)

from src.models.connection import get_database_path
from src.models.daily_queries import linked_entries
from src.models.finance_queries import get_operating_entry_detail
from src.services.daily_service import load_range
from src.services.payment_service import PaymentService
from src.ui.repair_center import check_workspace
from src.ui.data_center import _buttons, _fill, _history, _label, _table
from src.ui.display_labels import event_label, format_source_label
from src.ui.payment_flow import document_picker, money, show_receipt
from src.ui.tables import Browse, dates, position, restore_position
from src.utils.matching import rank
from src.ui.utils import MoneyItem
from src.utils.excel_export import excel_yuan, format_excel_amount


COLUMNS = ("凭证号", "业务日期", "凭证录入时间", "类型", "往来主体", "发生额（元）",
           "现金退款（元）", "数量", "回库", "资金账户", "业务来源", "关联", "备注")
SUMMARY = ("类型", "凭证张数", "发生额（元）", "冲销（元）", "净额（元）", "现金退款（元）", "回库数量")


def _source(row):
    number = row["sale_return"] or row["purchase_return"] or row["source_id"]
    return format_source_label(row["source_type"], number)


def _related(row):
    labels = {"normal": "正常", "reversed": "已冲销", "corrected": "更正", "reversal": "冲销"}
    parts = [labels.get(row["status"], row["status"])]
    for key, title in (("reversal_of_id", "冲销凭证"), ("supersedes_id", "更正凭证"),
                       ("quote_ids", "报价"), ("batch_ids", "批次")):
        if row[key]:
            parts.append(f"{title} #{row[key]}")
    return " · ".join(parts)


def _amount(value, render):
    return "—" if value is None else render(value)


def _record(row, render=money):
    return [row["id"], row["entry_date"], (row["recorded"] or "录入时间待核实") + (" · 补录" if row["late"] else ""),
            event_label(row["event_type"]), "、".join(row["parties"]) or "—", _amount(row["amount"], render),
            _amount(row["refund"], render) if row["kind"] in ("sales_return", "purchase_return") else "—",
            row["quantity"] if row["quantity"] is not None else "—",
            row["restocked"] if row["restocked"] is not None else "—",
            row["accounts"] or "—", _source(row), _related(row), row["reason"] or row["remark"] or ""]


def _summary_rows(report, render=MoneyItem):
    for kind, values in report.breakdown.items():
        yield [event_label(kind), values["count"],
               *(_amount(values[name], render) for name in ("positive", "reversed", "net", "refund")),
               values["restocked"]]


def export_day(report, path):
    if not report.can_summarize:
        raise PermissionError(report.note)
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter

    book = Workbook()
    summary = book.active
    summary.title = "分类汇总"
    summary.append([report.basis, report.period, report.zone, report.note, "关键词", report.keyword])
    summary.append(["筛选", event_label(report.kind) or "全部类型", report.party or "全部主体",
                    "凭证张数", len(report.records), "全库录入时间待核实", report.unknown_count])
    summary.append([v for k, amount in report.totals.items() for v in (k + "（元）", excel_yuan(amount))])
    summary.append(SUMMARY)
    for row in _summary_rows(report, excel_yuan):
        summary.append(row)
    detail = book.create_sheet("全部匹配凭证")
    detail.append(COLUMNS)
    for row in report.records:
        detail.append(_record(row, excel_yuan))
    for sheet, header in ((summary, 4), (detail, 1)):
        sheet.freeze_panes = f"B{header + 1}"
        for index, column in enumerate(sheet.columns, 1):
            sheet.column_dimensions[get_column_letter(index)].width = 28 if index in (3, 5, 11, 12) else 20
            for cell in column:
                if cell.data_type == "f":
                    cell.data_type = "s"
                if cell.row == header:
                    cell.fill = PatternFill("solid", fgColor="184F63")
                    cell.font = Font(color="FFFFFF", bold=True)
                if ((sheet is summary and cell.row == 3 and index % 2 == 0)
                        or (cell.row > header and str(sheet.cell(header, index).value).endswith("（元）"))):
                    format_excel_amount(cell)
    output = BytesIO()
    book.save(output)
    with Path(path).open("xb") as stream:
        stream.write(output.getbuffer())


def show_voucher(parent, path, entry_id):
    dialog = QDialog(parent)
    dialog.setWindowTitle(f"业务凭证 #{entry_id}")
    dialog.resize(740, 470)
    layout = QVBoxLayout(dialog)
    detail = get_operating_entry_detail(entry_id, path)
    if not detail:
        QMessageBox.warning(parent, "未找到凭证", "请刷新每日流水。")
        return
    lines = [f"{detail['entry_date']}　{event_label(detail['event_type'])}", detail["reason"] or detail["remark"] or ""]
    for item in detail["lines"]:
        side = "借" if item["debit_cents"] else "贷"
        party = item["customer_name"] or item["supplier_name"] or ""
        lines.append(f"{side}　{item['account_name']}　{money(item['debit_cents'] or item['credit_cents'])}　{party}")
    for name, label in (("shipment_snapshots", "出库"), ("sales_returns", "销售退货"),
                        ("purchase_returns", "采购退货")):
        for item in detail[name]:
            if item["ledger_entry_id"] == entry_id:
                lines.append(f"{label} #{item['id']}　数量 {item['quantity']} 台")
    text = QTextEdit()
    text.setReadOnly(True)
    text.setPlainText("\n".join(lines))
    layout.addWidget(text)
    targets = {(key == "quote_id", item[key]) for item in detail["lines"]
               for key in ("quote_id", "batch_id") if item[key] is not None}
    if targets:
        document_picker(dialog, layout, path)(sorted(targets, reverse=True))
    if detail.get("payment"):
        _buttons(layout, ("查看收付款回执与分配", lambda: show_receipt(
            dialog, PaymentService(path), detail["payment"]["id"])))
    related = QComboBox()
    for item in linked_entries(path, entry_id):
        related.addItem(f"凭证 #{item['id']}　{item['entry_date']}　{event_label(item['event_type'])}", item["id"])
    if related.count():
        layout.addWidget(related)
        _buttons(layout, ("查看关联凭证", lambda: _history(dialog, path, related.currentData())))
    _buttons(layout, ("查看原始分录", lambda: _history(dialog, path, entry_id)), ("关闭", dialog.accept))
    dialog.exec()


class DailyFlow(QDialog):
    page_size = 50

    def __init__(self, parent=None, db_path=None, *, readonly=False):
        super().__init__(parent)
        self.path = Path(db_path or get_database_path()).resolve()
        self.readonly = readonly
        self.setWindowTitle("每日业务流水")
        self.resize(1160, 690)
        root = QVBoxLayout(self)
        filters = QHBoxLayout()
        root.addLayout(filters)
        self.day = QDateEdit(QDate.currentDate())
        self.day.setDisplayFormat("yyyy-MM-dd")
        self.day.setCalendarPopup(True)
        self.basis = QComboBox()
        self.basis.addItems(["业务日期", "凭证录入时间"])
        self.end = QDateEdit(self.day.date())
        self.end.setCalendarPopup(True)
        self.end.setDisplayFormat("yyyy-MM-dd")
        self.keyword = QLineEdit()
        self.keyword.setPlaceholderText("查找凭证、主体、备注或拼音首字母")
        self.keyword.setClearButtonEnabled(True)
        self.stack = []
        self.order_by = None
        self.kind, self.party = QComboBox(), QComboBox()
        self.party.setMaximumWidth(240)
        filters.addWidget(self.basis)
        filters.addWidget(self.day)
        filters.addWidget(_label("至"))
        filters.addWidget(self.end)
        dates(filters, self.day, self.end, self.reload)
        for label, offset in (("前一天",-1),("今天",0),("后一天",1)):
            button = QPushButton(label)
            button.clicked.connect(lambda _, n=offset: self.single(self.day.date().addDays(n) if n else QDate.currentDate()))
            filters.addWidget(button)
        self.back = QPushButton("返回原范围")
        self.back.clicked.connect(self.go_back)
        self.back.hide()
        filters.addWidget(self.back)
        filters.addStretch()
        filters = QHBoxLayout()
        root.addLayout(filters)
        filters.addWidget(self.keyword, 1)
        filters.addWidget(self.kind)
        filters.addWidget(self.party)
        clear = QPushButton("清除筛选")
        clear.clicked.connect(self.reset)
        filters.addWidget(clear)
        refresh = QPushButton("刷新")
        refresh.clicked.connect(self.refresh_here)
        filters.addWidget(refresh)
        self.header, self.metrics = _label(""), _label("")
        root.addWidget(self.header)
        self.metrics.setStyleSheet("color:#14566b;font-size:15px;font-weight:bold")
        root.addWidget(self.metrics)
        self.summary = _table(SUMMARY)
        self.summary.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.summary.setMaximumHeight(200)
        self.summary.setToolTip("点击分类可筛选该类型的全部凭证")
        # Filtering rebuilds the summary itself. Let Qt finish moving the
        # selection before replacing its cells, including on keyboard navigation.
        self._pick_timer = QTimer(self)
        self._pick_timer.setSingleShot(True)
        self._pick_timer.timeout.connect(self.pick_kind)
        self.summary.itemSelectionChanged.connect(self._pick_timer.start)
        root.addWidget(self.summary)
        self.table = _table(COLUMNS)
        Browse(self.table, "daily-read" if readonly else "daily", self.open_row, sort=self.sort_rows,
               locked=(5,6) if readonly else (), find=self.keyword.setFocus)
        Browse(self.summary, "daily-summary")
        root.addWidget(self.table, 1)
        self.summary.setHidden(readonly)
        self.metrics.setHidden(readonly)
        if readonly:
            for index in (5, 6):
                self.table.setColumnHidden(index, True)
        pages = QHBoxLayout()
        root.addLayout(pages)
        self.position = _label("")
        pages.addWidget(self.position, 1)
        self.previous = QPushButton("上一页")
        self.next = QPushButton("下一页")
        self.previous.clicked.connect(lambda: self.goto(self.page - 1))
        self.next.clicked.connect(lambda: self.goto(self.page + 1))
        pages.addWidget(self.previous)
        pages.addWidget(self.next)
        self.export = QPushButton("导出全部筛选结果")
        self.export.clicked.connect(self.save)
        self.export.setHidden(readonly)
        pages.addWidget(self.export)
        _buttons(root, ("查看凭证及原单", self.open_row), ("按另一日期定位此凭证", self.locate),
                 ("自动对账", self.reconcile), ("关闭", self.accept))
        self.basis.currentIndexChanged.connect(self.reload)
        self.day.dateChanged.connect(self.start_changed)
        self.end.dateChanged.connect(self.reload)
        self.keyword.textChanged.connect(self.apply_filter)
        self.kind.currentIndexChanged.connect(self.apply_filter)
        self.party.currentIndexChanged.connect(self.apply_filter)
        self.reload()

    def sort_rows(self, sort):
        self.order_by = sort
        if getattr(self, "all_rows", None):
            self.apply_filter()

    def start_changed(self, day):
        if self.report and self.report.day != self.report.end:
            self.reload()
        else:
            self.single(day)

    def single(self, day):
        with QSignalBlocker(self.day), QSignalBlocker(self.end):
            self.day.setDate(day)
            self.end.setDate(day)
        self.reload()

    def go_back(self):
        if self.stack:
            first, last, basis, page, state, kind, party, keyword = self.stack.pop()
            with QSignalBlocker(self.day), QSignalBlocker(self.end), QSignalBlocker(self.basis), QSignalBlocker(self.keyword):
                self.day.setDate(first)
                self.end.setDate(last)
                self.basis.setCurrentIndex(basis)
                self.keyword.setText(keyword)
            self.reload()
            self.kind.setCurrentIndex(max(0,self.kind.findData(kind)))
            self.party.setCurrentIndex(max(0,self.party.findData(party)))
            self.goto(page)
            restore_position(self.table, state)
            self.back.setVisible(bool(self.stack))

    def refresh_here(self):
        old, page = position(self.table), getattr(self, "page", 0)
        self.reload()
        if self.report:
            match = next((i for i,r in enumerate(self.report.records) if str(r["id"])==old[0]),None)
            self.goto(page if match is None else match//self.page_size)
            if not restore_position(self.table, old) and old[0] is not None:
                self.position.setText("原凭证已不在当前页，请核对筛选条件。")

    def reload(self):
        self._pick_timer.stop()
        self.previous.setEnabled(False)
        self.next.setEnabled(False)
        self.all_rows = self.report = None
        self.export.setEnabled(False)
        self.metrics.clear()
        self.position.clear()
        self.table.setRowCount(0)
        self.summary.setRowCount(0)
        day = self.day.date().toString("yyyy-MM-dd")
        try:
            self.all_rows = load_range(self.path, day, self.end.date().toString("yyyy-MM-dd"), by_recorded=bool(self.basis.currentIndex()), readonly=self.readonly)
        except Exception as exc:
            self.header.setText(f"读取失败，请重新核对当前库。\n{self.path}\n{exc}")
            return
        kinds = {r["kind"] for r in self.all_rows.records}
        parties = {name for r in self.all_rows.records for name in r["parties"]}
        for combo, title, values, label in ((self.kind, "全部类型", kinds, event_label),
                                            (self.party, "全部主体", parties, str)):
            selected = combo.currentData()
            with QSignalBlocker(combo):
                combo.clear()
                combo.addItem(title, "")
                if selected:
                    values.add(selected)
                for key in sorted(values):
                    combo.addItem(label(key), key)
                combo.setCurrentIndex(max(combo.findData(selected), 0))
        self.apply_filter()

    def reset(self):
        self.keyword.clear()
        self.kind.setCurrentIndex(0)
        self.party.setCurrentIndex(0)

    def pick_kind(self):
        selected = self.summary.selectedItems()
        if self.report and selected:
            cell = self.summary.item(selected[0].row(), 0)
            index = self.kind.findData(cell.data(Qt.ItemDataRole.UserRole))
            if index >= 0:
                self.kind.setCurrentIndex(index)

    def apply_filter(self):
        self._pick_timer.stop()
        if self.all_rows is None:
            return
        self.report = r = self.all_rows.filter(self.kind.currentData(), self.party.currentData())
        keyword = self.keyword.text().strip()
        rows = [row for row in r.records if not keyword or rank(keyword, *_record(row)) is not None]
        if self.order_by:
            col, desc = self.order_by
            field = {0:"id",5:"amount",6:"refund",7:"quantity",8:"restocked"}.get(col)
            def key(row):
                val = row[field] if field else _record(row)[col]
                return val is not None, val
            rows.sort(key=key, reverse=desc)
        self.report = r = replace(r, records=tuple(rows), keyword=keyword)
        warning = f"　全库录入时间待核实 {r.unknown_count} 张" if r.unknown_count else ""
        heading = f"{r.basis}　{r.period}　{r.zone}　{r.note}{warning}"
        if not r.records:
            heading += f"\n当前库 {self.path}\n未找到凭证。请清除筛选、切换日期口径或核对当前库。"
        self.header.setText(heading)
        self.metrics.setVisible(r.can_summarize)
        self.summary.setVisible(r.can_summarize)
        if r.can_summarize:
            self.metrics.setText(f"共 {len(r.records)} 张　" + "　　".join(f"{k} {money(v)}" for k, v in r.totals.items()))
            with QSignalBlocker(self.summary):
                _fill(self.summary, _summary_rows(r))
                for index, kind in enumerate(r.breakdown):
                    self.summary.item(index, 0).setData(Qt.ItemDataRole.UserRole, kind)
                self.summary.browse.prepare()
                if r.kind and self.summary.rowCount():
                    self.summary.selectRow(0)
            self.export.setEnabled(bool(r.records))
        else:
            self.metrics.clear()
            self.summary.setRowCount(0)
            self.export.setEnabled(False)
        self.goto(0)

    def goto(self, page):
        if self.report is None:
            return
        count = len(self.report.records)
        self.page = max(0, min(page, (count - 1) // self.page_size))
        start = self.page * self.page_size
        _fill(self.table, (_record(row, MoneyItem) for row in self.report.records[start:start+self.page_size]))
        self.table.browse.prepare()
        for table, indices in ((self.table, (5, 6)), (self.summary, (2, 3, 4, 5))):
            for i in range(table.rowCount()):
                for j in indices:
                    table.item(i, j).setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.previous.setEnabled(start > 0)
        self.next.setEnabled(start + self.page_size < count)
        self.position.setText(f"第 {self.page+1} / {max(1, (count+self.page_size-1)//self.page_size)} 页　双击查看凭证　·　请结合原单及账户流水核对完整性")

    def selected(self):
        index = self.table.currentRow()
        if self.report and index >= 0:
            number = int(self.table.item(index, 0).text())
            return next((r for r in self.report.records if r["id"] == number), None)
        QMessageBox.information(self, "每日业务流水", "请先选择一张凭证。")

    def locate(self):
        row = self.selected()
        if not row:
            return
        target = row["entry_date"] if self.report.by_recorded else (row["recorded"] or "")[:10]
        if not target:
            QMessageBox.information(self, "录入时间待核实", "无法按录入时间定位这张凭证。")
            return
        self.stack.append((self.day.date(), self.end.date(), self.basis.currentIndex(), self.page,
                           position(self.table), self.kind.currentData(), self.party.currentData(), self.keyword.text()))
        self.back.show()
        if not self.report.day <= target <= self.report.end:
            with QSignalBlocker(self.day), QSignalBlocker(self.end):
                self.day.setDate(QDate.fromString(target, "yyyy-MM-dd"))
                self.end.setDate(self.day.date())
        with QSignalBlocker(self.basis), QSignalBlocker(self.keyword):
            self.basis.setCurrentIndex(1 - self.basis.currentIndex())
            self.keyword.clear()
        self.reload()
        if self.report:
            for index, item in enumerate(self.report.records):
                if item["id"] == row["id"]:
                    self.goto(index // self.page_size)
                    self.table.selectRow(index % self.page_size)
                    return

    def open_row(self, *_):
        row = self.selected()
        if row:
            try:
                if self.readonly:
                    _history(self, self.path, row["id"])
                else:
                    show_voucher(self, self.path, row["id"])
            except Exception as exc:
                QMessageBox.warning(self, "凭证读取失败", str(exc))

    def reconcile(self):
        try:
            report = check_workspace(self, self.path)
        except Exception as exc:
            self.reject()
            QMessageBox.warning(self, "对账失败", str(exc))
            return
        if not report.is_clean:
            self.reject()
            QMessageBox.warning(self, "自动对账", report.format_text())
        else:
            QMessageBox.information(self, "自动对账", report.format_text())

    def save(self):
        if not self.report or not self.report.can_summarize:
            return
        path, _ = QFileDialog.getSaveFileName(self, "导出每日业务流水", f"每日流水-{self.report.period}.xlsx", "Excel (*.xlsx)")
        if path:
            try:
                export_day(self.report, path)
                QMessageBox.information(self, "导出成功", path)
            except FileExistsError:
                QMessageBox.warning(self, "未覆盖文件", "请选择新文件名。")
            except Exception as exc:
                QMessageBox.warning(self, "导出失败", str(exc))
