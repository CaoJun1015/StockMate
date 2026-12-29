"""Reusable preferences for browsing tables. No business data in settings."""
import json
import re
from decimal import Decimal
from PyQt6.QtCore import QDate, QItemSelectionModel, QSettings, QSignalBlocker, Qt, QTimer
from PyQt6.QtWidgets import (QAbstractItemView, QApplication, QHeaderView, QInputDialog,
                             QMenu, QMessageBox, QPushButton, QTableWidgetItem)
from src.utils.matching import rank
from src.ui.document_submission import refresh_saved_document
from src.ui.utils import NumericTableWidgetItem


def preset(period):
    end = QDate.currentDate()
    if period == "昨天":
        end = end.addDays(-1)
    start = end
    if period == "本周":
        start = end.addDays(1 - end.dayOfWeek())
    elif period == "本月":
        start = end.addDays(1 - end.day())
    return start, end


def dates(layout, first, last, callback):
    button = QPushButton("快捷日期")
    menu = QMenu(button)
    def choose(label):
        a, b = preset(label)
        with QSignalBlocker(first), QSignalBlocker(last):
            first.setDate(a)
            last.setDate(b)
        callback()
    for label in ("今天", "昨天", "本周", "本月"):
        menu.addAction(label, lambda _, value=label: choose(value))
    button.setMenu(menu)
    layout.addWidget(button)
    return button


def key_at(table, row=None):
    cell = table.item(table.currentRow() if row is None else row, 0)
    if cell:
        val = cell.data(Qt.ItemDataRole.UserRole)
        return cell.text() if val is None else val


def retire_row_buttons(table):
    """Qt defers deletion of cell widgets. Remove old actions from use immediately."""
    for button in table.viewport().findChildren(QPushButton):
        button.setEnabled(False)
        button.hide()


def bind_current_row(table, changed=None):
    """Follow the active row for clicks, headers, keyboard and programmatic navigation.

    Bulk refills block table signals and must explicitly rebind after restoring the ID.
    """
    table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)

    # Qt can finish highlighting the clicked row *after* a currentCellChanged
    # handler vetoes the switch (e.g. an unsaved quote). Reconcile the highlight
    # with the final current index once the input event has finished.
    align = QTimer(table)
    align.setSingleShot(True)

    def align_selection():
        index = table.currentIndex()
        model = table.selectionModel()
        if index.isValid() and not model.isSelected(index):
            flags = QItemSelectionModel.SelectionFlag
            model.select(index, flags.ClearAndSelect | flags.Rows)

    align.timeout.connect(align_selection)

    def moved(row, column, previous, previous_column):
        if row != previous:
            if changed is not None:
                changed()
            align.start(0)

    def cleared():
        # Qt can leave a current index after clearSelection / Ctrl-click.
        if table.currentRow() >= 0 and not table.selectionModel().hasSelection():
            table.setCurrentCell(-1, -1)

    table.currentCellChanged.connect(moved)
    table.itemSelectionChanged.connect(cleared)


def show_created(tab, label, number, table, search, refresh, *, keep_selection=False):
    """Locate the committed ID after sorting. A retry may only reload the list."""
    tab._search_timer.stop()
    message = f"{label}资料已保存（#{number}）"
    tab.main.statusBar().showMessage(message, 5000)

    def locate():
        if refresh() is False:
            raise LookupError("未能刷新已保存的档案")
        return next((i for i in range(table.rowCount())
                     if key_at(table, i) == str(number) and not table.isRowHidden(i)), None)

    def reveal():
        row = locate()
        note = ""
        if row is None and search.text():
            with QSignalBlocker(search):
                search.clear()
            note = "，已清除不匹配的筛选"
            row = locate()
        if row is None:
            raise LookupError("已保存的档案未出现在列表中")
        if keep_selection:
            note += "，保留当前报价输入"
        else:
            table.setCurrentCell(row, 1)
        table.scrollToItem(table.item(row, 1))
        tab.main.statusBar().showMessage(message + note, 5000)

    refresh_saved_document(tab, reveal)


def restore_key(table, key, column=0):
    if key is None:
        return False
    for i in range(table.rowCount()):
        if key_at(table, i) == key and not table.isRowHidden(i):
            table.setCurrentCell(i, max(column, 0))
            return True
    table.setCurrentCell(-1, -1)
    return False


def position(table):
    return (key_at(table), table.currentColumn(), table.verticalScrollBar().value(),
            table.horizontalScrollBar().value())


def restore_position(table, state):
    key, column, vertical, horizontal = state
    ok = restore_key(table, key, column)
    table.verticalScrollBar().setValue(vertical)
    table.horizontalScrollBar().setValue(horizontal)
    return ok


def copy_selection(table, row=False):
    if table.currentRow() < 0:
        return
    columns = [table.horizontalHeader().logicalIndex(i) for i in range(table.columnCount())]
    if not row and table.currentColumn() >= 0 and not table.isColumnHidden(table.currentColumn()):
        columns = [table.currentColumn()]
    cells = [table.item(table.currentRow(), i) for i in columns if not table.isColumnHidden(i)]
    QApplication.clipboard().setText("\t".join(item.text() for item in cells if item))


class OriginalOrder(QTableWidgetItem):
    def __lt__(self, other):
        role = Qt.ItemDataRole.UserRole + 90
        return self.data(role) < other.data(role)


class Browse:
    def __init__(self, table, name, detail=None, actions=None, *, sort=None, locked=(), find=None):
        self.table = table
        table.browse = self
        self.key = "tables/v1/" + name
        self.actions, self.detail, self.remote, self.find = actions, detail, sort, find
        self.locked = set(locked)
        for col in self.locked:
            table.setColumnHidden(col, True)
        self.settings = QSettings(QSettings.defaultFormat(), QSettings.Scope.UserScope,
                                  "DiaohuoAssistant", "DiaohuoAssistant")
        self.names = [table.horizontalHeaderItem(i).text() for i in range(table.columnCount())]
        self.header = h = table.horizontalHeader()
        self.search = ""
        self.row_selected = False
        table.verticalHeader().sectionClicked.connect(lambda *_: self.copy_mode(True))
        table.cellPressed.connect(lambda *_: self.copy_mode(False))
        self._sizes = {}
        self.date_filter = ""
        self.sort = None
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.setSortingEnabled(False)
        h.setStretchLastSection(False)
        h.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        for j,title in enumerate(self.names):
            if table.isColumnHidden(j):
                continue
            width = table.columnWidth(j)
            if "日期" in title:
                width = max(width, 118)
            if title in ("记录时间","记录时间（本地）","凭证录入时间","时间"):
                width = max(width,220)
            if title in ("类型","往来主体","业务来源","关联","资金账户","状态","备注"):
                width = max(width,150)
            if "（元）" in title or any(s in title for s in ("成本","进价","购入价","销售","金额","毛利","单价","已收款")):
                width = max(width,143)
            if name == "daily-summary":
                width = 160 if j not in (1,6) else 120
            if name in ("daily","daily-read") and j==4:
                width = 200
            if name in ("global-search","history-search","business-links","history-links"):
                width = (70,60,128,155,108)[j]
            table.setColumnWidth(j,min(width,360))
        h.setSectionsMovable(True)
        h.setSectionsClickable(True)
        h.setSortIndicatorShown(False)
        h.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        h.customContextMenuRequested.connect(self.columns)
        table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        table.customContextMenuRequested.connect(self.menu)
        if detail is not False:
            table.cellDoubleClicked.connect(lambda *_: self.open())
        self.busy = False
        self.default = self.state()
        self.prepare()
        try:
            state = json.loads(self.settings.value(self.key, "null"))
            if state and state["names"] == self.names:
                self.apply(state)
        except (TypeError, ValueError, KeyError, IndexError, OverflowError, AttributeError):
            self.apply(self.default)
        h.sectionClicked.connect(self.clicked)
        h.sectionMoved.connect(self.save)
        h.sectionResized.connect(self.save)

    def copy_mode(self, row):
        self.row_selected = row

    def state(self):
        t, h = self.table, self.header
        cols = range(t.columnCount())
        return dict(names=self.names, order=[h.logicalIndex(i) for i in cols],
                    hidden=[i for i in cols if t.isColumnHidden(i)],
                    widths=[self._sizes.get(i,100) if t.isColumnHidden(i) else max(45, t.columnWidth(i)) for i in cols], sort=self.sort)

    def save(self, *_):
        if not self.busy:
            self.settings.setValue(self.key, json.dumps(self.state()))

    def apply(self, state):
        h, t = self.header, self.table
        n = len(self.names)
        if not isinstance(state["order"],list) or not all(type(i) is int for i in state["order"]):
            raise ValueError()
        if sorted(state["order"]) != list(range(n)) or len(state["widths"]) != n:
            raise ValueError()
        hidden = set(state["hidden"]) | self.locked
        if not set(range(n)) - hidden:
            raise ValueError()
        self.busy = True
        try:
            for i, col in enumerate(state["order"]):
                h.moveSection(h.visualIndex(col), i)
                if i in self.locked:
                    t.setColumnHidden(i, True)
                    continue
                t.setColumnHidden(i, False)
                self._sizes[i] = max(45, min(2500, int(state["widths"][i])))
                t.setColumnWidth(i,self._sizes[i])
                t.setColumnHidden(i, i in hidden)
            self.sort = state["sort"]
            if self.sort is not None and (not isinstance(self.sort,list) or len(self.sort)!=2
                    or type(self.sort[0]) is not int or type(self.sort[1]) is not bool
                    or self.sort[0] not in range(n) or self.sort[0] in self.locked):
                self.sort = None
            self.order()
        finally:
            self.busy = False

    def reset(self):
        if self.sort and not self.remote:
            # Restore insertion order also for historical lists without a reload callback.
            t = self.table
            with QSignalBlocker(t):
                for i in range(t.rowCount()):
                    cell = t.item(i,0)
                    if cell:
                        t.setItem(i,0,OriginalOrder(cell))
                t.sortItems(0,Qt.SortOrder.AscendingOrder)
                for i in range(t.rowCount()):
                    item = t.item(i,0)
                    if item:
                        t.setItem(i,0,QTableWidgetItem(item))
                self.sort = None
                self.prepare()
        self.apply(self.default)
        self.settings.remove(self.key)

    def clicked(self, col):
        self.sort = [col, bool(self.sort and self.sort[0] == col and not self.sort[1])]
        self.order()
        self.save()

    def order(self):
        self.header.setSortIndicatorShown(bool(self.sort))
        if self.sort:
            col, desc = self.sort
            order = Qt.SortOrder.DescendingOrder if desc else Qt.SortOrder.AscendingOrder
            self.header.setSortIndicator(col, order)
        if self.remote:
            self.remote(self.sort)
        elif self.sort:
            self.table.sortItems(col, order)
            if self.search or self.date_filter:
                self.filter()


    def prepare(self):
        """Run after a complete refill, before restoring the selection."""
        t = self.table
        for i in range(t.rowCount()):
            for j, title in enumerate(self.names):
                item = t.item(i, j)
                if item is None:
                    continue
                text = item.text()
                monetary = ("（元）" in title or title in {
                    "金额","单价","购入价","实际成本","实际销售","实际毛利","报价","估算毛利","已分配",
                    "订单未结","报价批次进价","对外报价","已收款","余额","未结金额","可用预收","可用预付",
                    "净往来","销售额","商品成本","毛利润","费用","其他收入","净利润","资金变化","总额",
                    "单位成本","总成本","总金额","订单毛利"})
                money = monetary and re.fullmatch(r"¥(-?[0-9]+(?:,[0-9]{3})*(?:\.[0-9]{1,2})?)", text)
                if money:
                    amount = Decimal(money[1].replace(",", ""))
                    item.setText(f"¥{amount:,.2f}")
                if monetary:
                    item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                if not isinstance(item, NumericTableWidgetItem) and (money or
                        (title in ("编号","ID","数量","净数量","数量变化","凭证号","回库","凭证张数",
                                   "报价数量","已退数量","净出库数量") and text.lstrip("-").isdigit())):
                    new = NumericTableWidgetItem(item.text(), int(amount * 100) if money else int(text))
                    new.setData(Qt.ItemDataRole.UserRole, item.data(Qt.ItemDataRole.UserRole))
                    new.setTextAlignment(item.textAlignment())
                    new.setForeground(item.foreground())
                    new.setBackground(item.background())
                    t.setItem(i, j, new)
                    item = new
                if j == 0 and not self.remote:
                    item.setData(Qt.ItemDataRole.UserRole + 90,i)
                if title != "记录时间（本地）" or not item.toolTip():
                    item.setToolTip(item.text())
        if not self.remote and self.sort:
            self.order()
        if not self.sort and (self.search or self.date_filter):
            self.filter()

    def columns(self, point):
        menu = QMenu(self.table)
        for i, title in enumerate(self.names):
            if i in self.locked:
                continue
            action = menu.addAction(title)
            action.setCheckable(True)
            action.setChecked(not self.table.isColumnHidden(i))
            action.triggered.connect(lambda show, col=i: self.show(col, show))
        menu.addSeparator()
        menu.addAction("恢复默认布局和排序", self.reset)
        menu.exec(self.header.mapToGlobal(point))

    def show(self, col, show):
        if col not in self.locked and (show or self.header.count() - self.header.hiddenSectionCount() > 1):
            if not show:
                self._sizes[col] = self.table.columnWidth(col)
            self.table.setColumnHidden(col, not show)
            if show and col in self._sizes:
                self.table.setColumnWidth(col, self._sizes[col])
            self.save()

    def open(self):
        if self.detail:
            self.detail()
        elif self.table.currentRow() >= 0:
            t = self.table
            lines = [f"{name}　{t.item(t.currentRow(), j).text()}" for j, name in enumerate(self.names)
                     if j not in self.locked and t.item(t.currentRow(), j)]
            box = QMessageBox(t)
            box.setWindowTitle("记录详情")
            box.setTextFormat(Qt.TextFormat.PlainText)
            box.setText("\n".join(lines))
            box.exec()

    def filter(self, period=None):
        if period is not None:
            self.date_filter = period
        t = self.table
        for i in range(t.rowCount()):
            values = [t.item(i, j).text() if t.item(i, j) else "" for j in range(t.columnCount())]
            ok = rank(self.search, *values) is not None
            if self.date_filter:
                a, b = preset(self.date_filter)
                j = next(n for n, title in enumerate(self.names) if "日期" in title)
                ok = ok and a <= QDate.fromString(values[j][:10], "yyyy-MM-dd") <= b
            t.setRowHidden(i, not ok)
        if t.currentRow() >= 0 and t.isRowHidden(t.currentRow()):
            t.setCurrentCell(-1,-1)

    def lookup(self):
        if self.find:
            self.find()
            return
        text, ok = QInputDialog.getText(self.table, "当前表格", "关键词或拼音首字母，留空清除筛选", text=self.search)
        if ok:
            self.search = text.strip()
            self.filter()

    def menu(self, point):
        t = self.table
        menu = QMenu(t)
        index = t.indexAt(point)
        if index.isValid():
            t.setCurrentCell(index.row(), index.column())
            if t.currentRow() != index.row():
                return  # A draft prevented this row change.
            menu.addAction("查看详情", self.open)
            menu.addAction("复制单元格", lambda: copy_selection(t))
            menu.addAction("复制整行", lambda: copy_selection(t, True))
            if self.actions:
                for name, run in self.actions():
                    menu.addAction(name, run)
        menu.addSeparator()
        menu.addAction("查找 / 取消筛选…", self.lookup)
        if not self.find and any("日期" in title for title in self.names):
            dates_menu = menu.addMenu("日期筛选")
            for label in ("今天","昨天","本周","本月","全部"):
                dates_menu.addAction(label, lambda _, value=label: self.filter("" if value=="全部" else value))
        menu.exec(t.viewport().mapToGlobal(point))
