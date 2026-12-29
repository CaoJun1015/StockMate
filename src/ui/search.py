"""One search window per workspace. Only the normal workspace supplies a dispatcher."""
from PyQt6.QtCore import Qt, QTimer, QSignalBlocker, QEvent
from PyQt6.QtWidgets import (QDialog, QHBoxLayout, QLabel, QLineEdit, QPushButton, QSplitter,
                             QVBoxLayout, QWidget, QMessageBox, QPlainTextEdit, QHeaderView)
from src import diagnostics
from src.models.search_queries import Hit, read_detail, lifecycle, HISTORY
from src.services.search_service import search, result_page
from src.ui.background_tasks import start_background_task
from src.ui.data_center import _table, _fill
from src.ui.tables import Browse, bind_current_row, position, restore_position, key_at
from src.ui.utils import party_summary
from src.utils.money import format_yuan


def action_list(kind, data):
    if data.get("deleted_at") or data.get("party_archived_at"):
        return []
    enabled = data["enabled"]
    if kind == "客户":
        return ["新建报价", "登记收款", "对账单"] if enabled else ["新建报价","对账单"]
    if kind == "供应商":
        return ["采购入库", "登记付款"] if enabled else []
    if kind in ("机型","批次"):
        return ["新建报价","采购入库"] if enabled else ["新建报价"]
    if kind == "报价":
        if data["status"] == "已取消":
            return []
        actions = ["复制报价"]
        if enabled and data["status"] in ("待确认", "已报价"):
            actions.append("办理出库")
        if data["due"] and data["customer_id"]:
            actions.append("登记收款")
        return actions
    return []


def summary(kind, d):
    def money(cents):
        return format_yuan(cents, decimals=2)
    if kind in ("客户","供应商"):
        return (f"{d['name']}　电话 {d['phone'] or '—'}　微信 {d['wechat'] or '—'}　QQ {d['qq'] or '—'}\n"
                + party_summary(d["balance"], kind == "客户") + "\n" + (d["note"] or ""))
    model = d if kind=="机型" else d["model"]
    specs = "  ".join(str(model.get(k) or "") for k in ("series","cpu","ram","storage","gpu","screen","note"))
    if kind == "报价":
        return (f"{specs}\n{d['quote_date']}　{d['status']}　{money(d['quote_price_cents'])} × {d['quote_quantity']} 台\n"
                f"订单未结 {money(d['due'])}　{d['remark'] or ''}")
    if kind == "批次":
        return (f"{specs}\n{d['date']}　{money(d['purchase_price_cents'])} × {d['quantity']} 台　"
                f"剩余 {d['stock']} 台　待付 {money(d['due'])}\nSN　{d['sn_list'] or '未填写'}　{d['remark'] or ''}")
    return specs


def fill_hits(table, hits):
    with QSignalBlocker(table):
        table.hits = {h.key: h for h in hits}
        _fill(table, [(h.kind, h.number, h.label + (" · 已删除" if h.deleted else ""), h.info, h.day)
                      for h in hits])
        for i,h in enumerate(hits):
            table.item(i,0).setData(Qt.ItemDataRole.UserRole, h.key)
        table.browse.prepare()


def listing():
    table = _table(["类别","编号","名称 / 单据","说明","日期"])
    table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
    for i,width in enumerate((80,65,165,175,110)):
        table.setColumnWidth(i,width)
    return table


class SearchWindow(QDialog):
    def __init__(self, parent, path=None, *, readonly=False, dispatch=None, detail_only=False):
        super().__init__(parent)
        self.path, self.readonly = path, readonly
        self.dispatch = None if readonly else dispatch
        self.owner = parent if parent is not None else self
        self.detail_only = detail_only
        self.serial = 0
        self.stack = []
        self.items = []
        self.limit = 20
        self.actions = []
        self.order_by = None
        self.current = None
        self.running = False
        self.setWindowTitle("历史搜索 · 只读" if readonly else "业务详情" if detail_only else "全局搜索")
        self.resize(680 if detail_only else 1190, 610)
        layout = QVBoxLayout(self)
        self.edit = QLineEdit()
        self.edit.setPlaceholderText("历史编号、客户、SN、凭证…" if readonly else "姓名、电话、报价编号、机型、SN 或拼音首字母…")
        self.edit.setStyleSheet("selection-color:#12365f; selection-background-color:#cfe5ff;")
        self.edit.setClearButtonEnabled(True)
        self.edit.setVisible(not detail_only)
        layout.addWidget(self.edit)
        split = QSplitter()
        layout.addWidget(split,1)
        left = QWidget()
        col = QVBoxLayout(left)
        self.results = listing()
        col.addWidget(self.results)
        self.more = QPushButton("加载更多")
        self.more.clicked.connect(self.load_more)
        self.more.hide()
        col.addWidget(self.more)
        split.addWidget(left)
        left.setVisible(not detail_only)
        right = QWidget()
        panel = QVBoxLayout(right)
        bar = QHBoxLayout()
        self.back = QPushButton("‹ 返回")
        self.back.clicked.connect(self.previous)
        self.back.hide()
        bar.addWidget(self.back)
        self.title = QLabel("输入关键词开始查询" if readonly else "精确编号优先 · 可输入 # 加编号")
        self.title.setTextFormat(Qt.TextFormat.PlainText)
        self.title.setWordWrap(True)
        self.title.setStyleSheet("font-weight:600; font-size:16px")
        bar.addWidget(self.title,1)
        panel.addLayout(bar)
        self.text = QPlainTextEdit()
        self.text.setReadOnly(True)
        self.text.setStyleSheet("QPlainTextEdit {background:#f5f9ff; border:1px solid #d8e6f4; border-radius:6px; padding:8px;}")
        self.text.setMaximumHeight(145)
        panel.addWidget(self.text)
        self.buttons = QHBoxLayout()
        panel.addLayout(self.buttons)
        self.link_title = QLabel("关联业务 · 双击查看原单")
        subhead = QHBoxLayout()
        subhead.addWidget(self.link_title,1)
        self.pending = QPushButton("只看未结")
        self.pending.setCheckable(True)
        self.pending.clicked.connect(self.filter_pending)
        self.pending.hide()
        subhead.addWidget(self.pending)
        panel.addLayout(subhead)
        self.links = listing()
        panel.addWidget(self.links,1)
        split.addWidget(right)
        split.setSizes([525,535])
        self.feedback = QLabel()
        layout.addWidget(self.feedback)
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.setInterval(150)
        self.timer.timeout.connect(self.query)
        self.edit.textChanged.connect(self.schedule)
        self.edit.installEventFilter(self)
        self.results.installEventFilter(self)
        self.edit.returnPressed.connect(self.enter)
        bind_current_row(self.results, self.select)
        Browse(self.links, "history-links" if readonly else "business-links", self.follow)
        Browse(self.results, "history-search" if readonly else "global-search", self.select,
               self.context_actions, sort=self.sort_results, find=self.edit.setFocus)
        if readonly:
            from PyQt6.QtGui import QShortcut
            from src.ui.tables import copy_selection
            QShortcut("Ctrl+F", self, activated=self.edit.setFocus)
            QShortcut("Ctrl+K", self, activated=self.edit.setFocus)
            QShortcut("F5", self, activated=self.query)
            QShortcut("Ctrl+C",self.results,activated=lambda:copy_selection(self.results),
                      context=Qt.ShortcutContext.WidgetShortcut)
        for b in self.findChildren(QPushButton):
            b.setAutoDefault(False)

    def eventFilter(self, obj, event):
        if obj is self.results and event.type() == QEvent.Type.KeyPress and event.key() in (Qt.Key.Key_Enter, Qt.Key.Key_Return):
            self.enter()
            self.links.setFocus()
            return True
        if event.type() == QEvent.Type.KeyPress and event.key() in (Qt.Key.Key_Up,Qt.Key.Key_Down):
            step = 1 if event.key() == Qt.Key.Key_Down else -1
            row = max(0,min(self.results.rowCount()-1, self.results.currentRow()+step))
            if self.results.rowCount():
                self.results.setCurrentCell(row,0)
            return True
        return super().eventFilter(obj,event)

    def reject(self):
        if self.stack:
            self.previous()
            return
        super().reject()

    def done(self, result):
        self.serial += 1
        self.timer.stop()
        super().done(result)

    def showEvent(self, event):
        super().showEvent(event)
        if self.edit.text().strip() and not self.items:
            self.timer.start()

    def previous(self):
        if self.stack:
            hit, state, query, period = self.stack.pop()
            self.display(hit)
            self.pending.setChecked(query=="未结")
            self.pending.setText("显示全部" if query=="未结" else "只看未结")
            self.links.browse.search = query
            self.links.browse.filter(period)
            restore_position(self.links, state)

    def enter(self):
        if self.timer.isActive():
            self.timer.stop()
            self.query()
        elif self.current:
            self.results.setFocus()
            self.select()

    def schedule(self):
        self.serial += 1
        self.limit = 20
        self.items = []
        self.stack.clear()
        self.clear_detail()
        self.render()
        if self.edit.text().strip():
            self.feedback.setText("正在查找…")
        self.timer.start()

    def query(self):
        token = self.edit.text().strip()
        if not token:
            self.feedback.clear()
            return
        if self.running:
            self.timer.start()
            return
        self.feedback.setText("正在查找…")
        generation = self.serial
        path, readonly = self.path, self.readonly
        def done(rows, failed=False):
            self.running = False
            if generation != self.serial:
                return
            if failed:
                self.items = []
                self.render()
                self.feedback.setText("查询失败，请刷新后重试。")
                return
            self.items = rows
            self.render()
            diagnostics.emit("query.completed","success",row_count=len(rows))
        self.running = start_background_task(self.owner, f"search-{id(self)}-{generation}",
            lambda: search(path, token, readonly=readonly), done, lambda _: done([],True))
        if not self.running:
            self.timer.start()

    def sort_results(self, sort):
        self.order_by = sort
        self.render()

    def load_more(self):
        self.limit += 20
        self.render()

    def render(self):
        state = position(self.results)
        shown, counts = result_page(self.items, self.edit.text(), self.limit, self.order_by)
        fill_hits(self.results,shown)
        self.more.setVisible(len(shown)<len(self.items))
        self.feedback.setText("　".join(f"{k} {v}" for k,v in counts.items()) or
                              ("没有匹配记录" if self.edit.text() else ""))
        with QSignalBlocker(self.results):
            if shown and state[0] is None:
                self.results.setCurrentCell(0, 0)
            elif not restore_position(self.results, state) and state[0] is not None:
                self.feedback.setText("原记录已不在当前列表，请核对筛选条件。")
        # Re-read details even if the selected ID and row index have not changed.
        self.select()

    def select(self):
        hit = self.results.hits.get(key_at(self.results))
        self.stack.clear()
        if hit:
            self.display(hit)
        else:
            self.clear_detail()

    def refresh_detail(self):
        if not self.current:
            return
        old = position(self.links)
        query = self.links.browse.search
        period = self.links.browse.date_filter
        self.display(self.current)
        self.links.browse.search = query
        self.links.browse.filter(period)
        self.pending.setChecked(query=="未结")
        self.pending.setText("显示全部" if query=="未结" else "只看未结")
        if not restore_position(self.links,old) and old[0] is not None:
            self.feedback.setText("原关联记录已不在当前列表，请核对筛选。")

    def follow(self):
        try:
            self.open_link()
        except Exception as exc:
            self.feedback.setText(f"关联单据读取失败，请刷新。错误编号 {str(diagnostics.handled(exc))[:8]}")

    def open_link(self):
        hit = self.links.hits.get(key_at(self.links))
        if not hit:
            return
        if hit.kind in ("凭证","收付款") and not self.readonly:
            from src.ui.daily_flow import show_voucher
            from src.ui.payment_flow import show_receipt
            from src.services.payment_service import PaymentService
            if hit.kind == "凭证":
                show_voucher(self, self.path, hit.number)
            else:
                show_receipt(self, PaymentService(self.path), hit.number)
            return
        if self.current:
            self.stack.append((self.current, position(self.links), self.links.browse.search, self.links.browse.date_filter))
        self.display(hit)

    def filter_pending(self):
        self.links.browse.search = "未结" if self.pending.isChecked() else ""
        self.links.browse.filter()
        self.pending.setText("显示全部" if self.pending.isChecked() else "只看未结")

    def clear_detail(self):
        self.current = None
        self.actions = []
        self.title.setText("仅查询历史记录" if self.readonly else "输入关键词查找业务")
        self.text.clear()
        self.back.setVisible(bool(self.stack))
        while self.buttons.count():
            button = self.buttons.takeAt(0).widget()
            button.hide()
            button.deleteLater()
        self.pending.setChecked(False)
        self.pending.setText("只看未结")
        self.pending.hide()
        self.link_title.setVisible(False)
        self.links.browse.search = ""
        self.links.browse.date_filter = ""
        self.links.setRowCount(0)
        self.links.hits = {}

    def context_actions(self):
        self.select()
        return [(label, lambda _, a=label: self.run(a)) for label in self.actions]

    def run(self, label):
        if self.current and self.dispatch and label in self.actions:
            self.dispatch(self, self.current, label)

    def display(self, hit):
        self.clear_detail()
        self.current = hit
        self.link_title.setText("关联业务 · 双击查看原单")
        self.title.setText(f"{hit.kind} #{hit.number}" + (" · 已删除" if hit.deleted else ""))
        self.links.setVisible(not self.readonly)
        try:
            if self.readonly:
                from src.models.startup_history import read_startup_history
                from src.ui.startup_recovery import StartupHistory
                view = HISTORY[hit.kind]
                headers = next(cols for _, key, cols in StartupHistory._VIEWS if key == view)
                rows = read_startup_history(self.path, view, record_id=hit.number, limit=-1)
                self.text.setMaximumHeight(1000)
                def present(key,value):
                    if key.endswith("（分）") and value is not None and not isinstance(value,int):
                        return "待核对"
                    return "—" if value is None else value
                self.text.setPlainText("\n\n".join("\n".join(f"{k}　{present(k,v)}" for k,v in zip(headers,r)) for r in rows))
                return
            self.link_title.show()
            if hit.kind == "SN":
                d = lifecycle(hit.sn,self.path, product_id=hit.number)
                self.title.setText(f"{hit.sn} · 机型 #{hit.number} · {d['status']}" + (" · 已删除" if hit.deleted else ""))
                self.text.setPlainText("\n".join([hit.info, *d["evidence"],
                    *(f"{e['business_date']}  {e['kind']}  批次 #{e['batch_id']}  {e['customer_name']}" for e in d["events"])]))
                links = []
                for e in d["events"]:
                    links.append(Hit("批次",e["batch_id"],e["kind"],day=e["business_date"]))
                    if e["quote_id"]:
                        links.append(Hit("报价",e["quote_id"],e["customer_name"],e["kind"],day=e["business_date"]))
                fill_hits(self.links, links)
                return
            d = read_detail(self.path,hit.kind,hit.number)
            if d["deleted_at"]:
                self.title.setText(f"{hit.kind} #{hit.number} · 已删除或关联资料已删除")
            self.text.setPlainText(summary(hit.kind,d))
            self.link_title.setText("关联业务 · 双击查看原单" if d["links"] else "暂无关联业务")
            fill_hits(self.links,d["links"])
            self.pending.setVisible(hit.kind in ("客户","供应商") and not d["deleted_at"])
            if self.dispatch and not hit.deleted:
                self.actions = action_list(hit.kind, d)
                for label in self.actions:
                    button = QPushButton(label)
                    if self.buttons.count()==0:
                        button.setObjectName("primaryBtn")
                    button.setAutoDefault(False)
                    button.clicked.connect(lambda _, name=label: self.run(name))
                    self.buttons.addWidget(button)
        except Exception as exc:
            self.clear_detail()
            self.current = hit
            self.title.setText(f"{hit.kind} #{hit.number}")
            self.text.setPlainText(f"无法读取详情，请刷新。错误编号 {str(diagnostics.handled(exc))[:8]}")


def show_detail(parent, kind, number, path=None):
    window = parent.window()
    dialog = SearchWindow(parent,path,detail_only=True,dispatch=getattr(window,"dispatch_business",None))
    dialog.display(Hit(kind,number,""))
    dialog.exec()
    dialog.deleteLater()
