"""Confirmation and receipts for customer receipts and supplier payments."""
from uuid import uuid4

from src.ui.controls import DraftDialog
from src.ui.inputs import MoneyEdit, parse_money_text
from src.ui.utils import MoneyItem
from PyQt6.QtCore import QDate, Qt
from PyQt6.QtWidgets import (
    QComboBox, QDateEdit, QDialog, QFormLayout, QHBoxLayout, QHeaderView, QLineEdit,
    QMessageBox, QPushButton, QTextEdit, QVBoxLayout,
)

from src import diagnostics
from src.models.finance_queries import list_financial_accounts
from src.models.daily_queries import read_source_document
from src.models.queries import get_customer, get_supplier
from src.services.exceptions import ServiceError, ValidationError
from src.services.payment_service import PreviewChanged
from src.models.connection import get_database_path
from src.ui.data_center import _fill, _history, _label, _table
from src.ui.document_submission import refresh_saved_document, submit_document, UnknownSubmission
from src.ui.finance_dialogs import _remember_account, _restore_last_account
from src.utils.money import cents_to_decimal, format_yuan, yuan_to_cents


def money(value):
    return format_yuan(value)


def parse_amount(text):
    try:
        amount = yuan_to_cents(parse_money_text(text), strict=True)
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc
    if amount <= 0:
        raise ValidationError("金额必须大于零。")
    return amount


def _impact_text(funds):
    restored = f"　原单冲回 {money(funds.restored_cents)}" if funds.restored_cents else ""
    return (f"{funds.account_name}　当前 {money(funds.before_cents)}{restored}　"
            f"本次 {money(funds.amount_cents)}　预计余额 {money(funds.after_cents)}")


def confirm_negative(parent, funds):
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Icon.Warning)
    box.setWindowTitle("付款后账户余额将为负数")
    box.setTextFormat(Qt.TextFormat.PlainText)
    restored = f"原付款冲回　{money(funds.restored_cents)}\n" if funds.restored_cents else ""
    box.setText(f"付款后余额为负，请核实后再继续。\n\n资金账户　{funds.account_name}\n"
                f"当前余额　{money(funds.before_cents)}\n{restored}本次付款　{money(funds.amount_cents)}\n"
                f"付款后余额　{money(funds.after_cents)}")
    cancel = box.addButton("返回修改", QMessageBox.ButtonRole.RejectRole)
    proceed = box.addButton("确认继续付款", QMessageBox.ButtonRole.AcceptRole)
    box.setDefaultButton(cancel)
    box.setEscapeButton(cancel)
    box.exec()
    return box.clickedButton() == proceed


def check_spending(parent, impact, *, adjustment=False):
    negative = impact.after_cents < 0 and impact.after_cents < impact.before_cents
    if adjustment:
        message = (f"资金账户　{impact.account_name}\n调整前　{money(impact.before_cents)}\n"
                   f"差额　{money(impact.after_cents-impact.before_cents)}\n调整后　{money(impact.after_cents)}")
        answer = QMessageBox.question(parent, "核对资金调整", message,
                                      QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Cancel,
                                      QMessageBox.StandardButton.Cancel)
        if answer != QMessageBox.StandardButton.Ok:
            return None
    elif negative and not confirm_negative(parent, impact):
        return None
    return dict(expected_funds=impact, confirm_negative=negative and not adjustment)


def _summary(preview):
    if not hasattr(preview, "rows"):
        return _impact_text(preview)
    items = "，".join(f"#{r.target_id} {money(r.amount_cents)}（余 {money(r.after_cents)}）"
                     for r in preview.rows)
    return f"{_impact_text(preview.funds)}\n{items}　未分配 {money(preview.unapplied_cents)}"


class PaymentDialog(DraftDialog):
    def __init__(self, parent, service, *, customer, owner_id, quote_id=None, payment=None):
        super().__init__(parent)
        self.service = service
        self.customer = customer
        self.owner_id = owner_id
        self.quote_id = quote_id
        self.payment = payment
        self.request_key = uuid4().hex
        self.preview = self.saved_id = None
        self.busy = False
        title = "客户收款" if customer else "供应商付款"
        self.setWindowTitle(("更正" if payment else "") + title)
        self.resize(760, 520 if not payment else 370)
        layout = QVBoxLayout(self)
        party = (get_customer if customer else get_supplier)(owner_id, service.db_path)
        self.party_label = f"{title}　{party['name'] if party else '已失效'} #{owner_id}"
        self.party = _label(self.party_label)
        self.party.setStyleSheet("font-size:15px;font-weight:bold;color:#164e63;padding:4px 0")
        layout.addWidget(self.party)
        if quote_id:
            layout.addWidget(_label(f"从报价 #{quote_id} 发起。按客户历史订单顺序分配，本单可能只收到部分款项或未分到款项。"))
        form = QFormLayout()
        layout.addLayout(form)
        self.amount = MoneyEdit()
        self.amount.clear()
        self.amount.setPlaceholderText("例如 2500 或 2,500")
        self.account = QComboBox()
        for row in list_financial_accounts(db_path=service.db_path):
            self.account.addItem(row["name"], row["id"])
        _restore_last_account(self.account)
        self.day = QDateEdit(QDate.currentDate())
        self.day.setCalendarPopup(True)
        self.day.setDisplayFormat("yyyy-MM-dd")
        self.remark = QLineEdit()
        for label, field in (("金额（元）", self.amount), ("资金账户", self.account),
                             ("业务日期", self.day), ("备注", self.remark)):
            form.addRow(label, field)
        if payment:
            self.amount.setText(str(cents_to_decimal(payment["amount_cents"])))
            self.account.setCurrentIndex(self.account.findData(payment["account_id"]))
            self.day.setDate(QDate.fromString(payment["pay_date"], "yyyy-MM-dd"))
            self.remark.setText(payment["remark"] or "")
            self.reason = QLineEdit()
            form.addRow("更正原因", self.reason)
            name = payment["customer_name"] if customer else payment["supplier_name"]
            self.party.setText(f"原流水 #{payment['id']}　{name} #{owner_id}　原账户 {payment['method']}")
            self.reason.textChanged.connect(self.invalidate)
        else:
            self.table = _table(["报价" if customer else "采购批次", "分配前待结", "本次分配", "分配后待结"])
            self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
            layout.addWidget(self.table)
        self.message = _label("")
        self.message.setStyleSheet("color:#92400e;font-weight:bold")
        layout.addWidget(self.message)
        buttons = QHBoxLayout()
        layout.addLayout(buttons)
        self.check = QPushButton("核对账户变化" if payment else "预览分配")
        self.submit = QPushButton("确认更正" if payment else "确认" + title)
        self.submit.setObjectName("primaryBtn")
        self.submit.setStyleSheet("QPushButton:disabled {background:#e2e8f0;color:#64748b;border-color:#cbd5e1}")
        cancel = QPushButton("取消")
        for button in (self.check, self.submit, cancel):
            button.setAutoDefault(False)
            buttons.addWidget(button)
        self.check.clicked.connect(self.calculate)
        self.submit.clicked.connect(self.commit)
        cancel.clicked.connect(self.reject)
        for signal in (self.amount.textChanged, self.account.currentIndexChanged,
                       self.day.dateChanged, self.remark.textChanged):
            signal.connect(self.invalidate)
        from src.ui.inputs import guard_inputs
        guard_inputs(self)
        self.amount.setFocus()
        self.amount.selectAll()
        self.amount.returnPressed.connect(self.calculate)
        self.invalidate()

    def invalidate(self):
        self.preview = None
        self.submit.setEnabled(False)
        self.message.setStyleSheet("color:#92400e;font-weight:bold;padding:4px 0")
        self.message.setText("请先核对本次交易。预览不会记账。")
        if not self.payment:
            self.table.setRowCount(0)
            self.party.setText(self.party_label)

    def calculate(self):
        self.invalidate()
        try:
            data = dict(amount_cents=parse_amount(self.amount.text()), account_id=self.account.currentData(),
                        pay_date=self.day.date().toString("yyyy-MM-dd"))
            if data["account_id"] is None:
                raise ValidationError("请选择有效的资金账户。")
            if self.payment:
                if not self.reason.text().strip():
                    raise ValidationError("请填写更正原因。")
                preview = self.service.preview_correction(self.payment["id"], **data)
                self.message.setText(_impact_text(preview))
            else:
                data["remark"] = self.remark.text().strip()
                preview = (self.service.preview_customer_payment(self.owner_id, quote_id=self.quote_id, **data)
                           if self.customer else self.service.preview_supplier_payment(self.owner_id, **data))
                direction = ("应收" if self.customer else "应付") if preview.balance_cents >= 0 else (
                    "预收" if self.customer else "预付")
                self.party.setText(f"{preview.name} #{self.owner_id}　当前未结 {money(preview.open_cents)}　"
                                   f"可用{'预收' if self.customer else '预付'} {money(preview.advance_cents)}　"
                                   f"净往来 {money(preview.balance_cents)}（{direction if preview.balance_cents else '净额为零'}）")
                _fill(self.table, [(f"#{r.target_id}" + (" · 本单" if r.target_id == self.quote_id else ""),
                                    MoneyItem(r.before_cents), MoneyItem(r.amount_cents), MoneyItem(r.after_cents))
                                   for r in preview.rows])
                for i in range(self.table.rowCount()):
                    for j in range(1, 4):
                        cell = self.table.item(i, j)
                        cell.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                        if j == 2:
                            font = cell.font()
                            font.setBold(True)
                            cell.setFont(font)
                extra = "预收" if self.customer else "预付"
                prefix = "无可结项，全额转为" if preview.unapplied_cents == data["amount_cents"] else "本次新增"
                self.message.setText(f"{prefix}{extra} {money(preview.unapplied_cents)}\n{_impact_text(preview.funds)}")
            funds = preview if self.payment else preview.funds
            color = "#b42318" if not self.customer and funds.after_cents < 0 else "#155e75"
            self.message.setStyleSheet(f"color:{color};font-weight:bold;padding:4px 0")
            self.data = dict(data, method=self.account.currentText(), remark=self.remark.text().strip())
            self.preview = preview
            self.submit.setEnabled(True)
        except ServiceError as exc:
            self.message.setText(str(exc))
        except Exception as exc:
            diagnostics.handled(exc)
            self.message.setText("预览失败，未记账。请重新读取。")

    def commit(self):
        if self.busy or self.saved_id or not self.preview:
            return
        self.busy = True
        normal = self.submit.text()
        self.submit.setText("处理中…")
        self.submit.setEnabled(False)
        try:
            impact = self.preview if self.payment else self.preview.funds
            negative = not self.customer and impact.after_cents < 0
            if negative and not confirm_negative(self, impact):
                return
            if self.payment:
                self.saved_id = self.service.correct_payment(
                    self.payment["id"], **self.data, reason=self.reason.text().strip(),
                    expected_funds=impact, confirm_negative=negative)
            else:
                write = self.service.receive_customer_payment if self.customer else self.service.record_supplier_payment
                extra = {} if self.customer else {"confirm_negative": negative}
                result = submit_document(self, write, self.owner_id, **self.data, **extra, check_history=True,
                                         request_key=self.request_key, expected_preview=self.preview)
                self.saved_id = result.payment_id if self.customer else result
        except PreviewChanged as exc:
            old = self.preview
            self.invalidate()
            QMessageBox.warning(self, "交易已变化", f"{exc}\n原预览\n{_summary(old)}\n最新\n{_summary(exc.current)}")
            return
        except UnknownSubmission:
            from src.ui.daily_flow import DailyFlow
            history = DailyFlow(self, self.service.db_path)
            history.day.setDate(self.day.date())
            history.exec()
            self.done(QDialog.DialogCode.Rejected)
            return
        except ServiceError as exc:
            self.invalidate()
            self.message.setText(str(exc))
            return
        except Exception as exc:
            diagnostics.handled(exc)
            QMessageBox.warning(self, "请核对流水", "结果待确认，请先核对原流水，勿重复提交。")
            self.done(QDialog.DialogCode.Rejected)
            return
        finally:
            self.busy = False
            self.submit.setText(normal)
            self.submit.setEnabled(bool(self.preview and not self.saved_id))
        try:
            _remember_account(self.account)
        except Exception as exc:
            diagnostics.handled(exc)
        self.accept()


def receipt_text(detail):
    customer = detail["type"] == "receivable"
    key, label = ("quote_id", "报价") if customer else ("batch_id", "批次")
    state = "有效"
    if detail["reversal_id"]:
        state = f"已冲销 · 流水 #{detail['reversal_id']}"
    if detail["replacement_id"]:
        state += f" · 已更正 · 更正为 #{detail['replacement_id']}"
    if detail["supersedes_id"]:
        state += f" · 更正自 #{detail['supersedes_id']}"
    owner = detail["customer_id"] if customer else detail["supplier_id"]
    lines = [f"{detail['party']} #{owner}　{detail['method']}　{detail['pay_date']}",
             f"流水 #{detail['id']}　凭证 #{detail['entry_id'] or '待核实'}　{state}",
             f"{'收款' if customer else '付款'}金额　{money(detail['amount_cents'])}", "", "提交时分配"]
    original = detail["original"]
    if original is None:
        lines.append("原分配明细不可核实")
    else:
        for row in original["allocations"]:
            after = money(row["after_cents"]) if "after_cents" in row else "待核实"
            lines.append(f"{label} #{row[key]}　分配 {money(row['amount_cents'])}　剩余待结 {after}")
        if original.get("entry_quote"):
            row = original["entry_quote"]
            lines.append(f"入口报价 #{row['target_id']}　分配 {money(0)}　剩余待结 {money(row['after_cents'])}")
        lines.append(f"本次新增{'预收' if customer else '预付'}　{money(original['unapplied_cents'])}")
    lines.extend(["", "当前有效分配"])
    for target, amount in detail["current"].items():
        lines.append(f"{label} #{target}　{money(amount)}")
    for refund in detail["refunds"]:
        number = refund["sales_return_id"] if customer else refund["purchase_return_id"]
        lines.append(f"退货 #{number}　现金退款 {money(refund['amount_cents'])}")
    lines.append(f"本笔当前可用余款　{money(detail['available_cents'])}")
    return "\n".join(lines)


def document_picker(parent, layout, db_path):
    choices = QComboBox()
    open_button = QPushButton("查看原单")
    row = QHBoxLayout()
    row.addWidget(choices, 1)
    row.addWidget(open_button)
    layout.addLayout(row)

    def open_source():
        if not choices.currentData():
            return
        customer, target = choices.currentData()
        try:
            data = read_source_document(db_path, customer, target)
            if not data:
                raise ValueError("找不到原单")
            archived = " · 已删除" if data["deleted_at"] else ""
            box = QMessageBox(parent)
            box.setWindowTitle(choices.currentText() + archived)
            box.setTextFormat(Qt.TextFormat.PlainText)
            box.setText(f"{data['day']}　{data['name'] or '未指定'}\n{data['series']}\n"
                        f"{money(data['price'])} × {data['quantity']} 台\n"
                        f"SN　{data['sn_list'] or '未填写'}\n备注　{data['remark'] or '—'}")
            box.exec()
        except Exception as exc:
            QMessageBox.warning(parent, "原单读取失败", str(exc))

    open_button.clicked.connect(open_source)

    def populate(targets):
        choices.clear()
        for customer, number in targets:
            choices.addItem(f"{'报价' if customer else '采购批次'} #{number}", (customer, number))
        choices.setVisible(bool(choices.count()))
        open_button.setVisible(bool(choices.count()))

    return populate


def show_receipt(parent, service, payment_id, *, saved=False, party=None):
    dialog = QDialog(parent)
    dialog.setWindowTitle(("已保存 · " if saved else "") + f"收付款回执 #{payment_id}")
    dialog.resize(650, 440)
    layout = QVBoxLayout(dialog)
    text = QTextEdit()
    text.setReadOnly(True)
    layout.addWidget(text)
    documents = document_picker(dialog, layout, service.db_path)
    buttons = QHBoxLayout()
    layout.addLayout(buttons)
    view, reload_btn, close = (QPushButton(label) for label in ("查看流水", "重新加载详情", "完成"))
    for button in (view, reload_btn, close):
        buttons.addWidget(button)

    if party:
        customer, owner = party
        more = QPushButton("客户对账单" if customer else "查看供应商应付")
        buttons.insertWidget(1,more)
        def open_party():
            from src.ui.workflow import statement
            from src.ui.search import show_detail
            if customer:
                statement(dialog,owner)
            else:
                show_detail(dialog,"供应商",owner,service.db_path)
        more.clicked.connect(open_party)

    def load():
        view.setEnabled(False)
        documents([])
        try:
            detail = service.payment_detail(payment_id)
            if detail:
                text.setPlainText(receipt_text(detail))
                documents((detail["type"] == "receivable", number) for number in detail["targets"])
                dialog.entry = detail["entry_id"]
                view.setEnabled(dialog.entry is not None)
                return
        except Exception as exc:
            diagnostics.handled(exc)
        text.setPlainText(f"流水 #{payment_id} 详情加载失败，请重新加载，勿重复记账。")

    reload_btn.clicked.connect(load)
    close.clicked.connect(dialog.accept)
    view.clicked.connect(lambda: _history(dialog, service.db_path or get_database_path(), dialog.entry))
    load()
    dialog.exec()


def run_payment(parent, service, refresh, **kwargs):
    dialog = PaymentDialog(parent, service, **kwargs)
    if dialog.exec() and dialog.saved_id:
        show_receipt(parent, service, dialog.saved_id, saved=True, party=(kwargs["customer"], kwargs["owner_id"]))
        refresh_saved_document(parent, refresh)
