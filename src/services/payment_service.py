"""Payments, advances, FIFO allocations, correction, and reversal."""

from __future__ import annotations

from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import date

from src.services.party_service import require_active_party
from src.services.posting_guard import (
    adjust_supplier_balance, check_customer_settlements, check_supplier_settlements, verify_postings,
)
from src.models.connection import connect, transaction
from src.models.finance_repository import (
    BUSINESS_FLOW_CODE,
    account_balance_cents,
    add_supplier_payment_allocation,
    find_ledger_entry_by_key,
    list_payment_refunds,
    list_supplier_payable_batches,
    list_supplier_payment_allocations,
)
from src.models.payment_queries import read_payment_detail
from src.models.repositories import (
    add_allocation,
    add_quote_received_amount,
    audit,
    get_active_entity,
    get_payment,
    insert_payment,
    list_fifo_receivable_quotes,
    list_payment_allocations,
    log_operation,
    payment_has_reversal,
    sync_quote_payment_state,
)
from src.services.business_request import BusinessRequest
from src.services.funds import FundsImpact, funds_audit as _funds_audit
from src.services.exceptions import DataConflictError, NotFoundError, ValidationError
from src.services.ledger_posting_service import LedgerPostingService


@dataclass(frozen=True)
class PaymentReceipt:
    payment_id: int
    allocated_cents: int
    unapplied_cents: int = 0


@dataclass(frozen=True)
class Allocation:
    target_id: int
    before_cents: int
    amount_cents: int
    after_cents: int


@dataclass(frozen=True)
class PaymentPreview:
    customer: bool
    owner_id: int
    name: str
    balance_cents: int
    pay_date: str
    remark: str
    funds: FundsImpact
    rows: tuple[Allocation, ...]
    unapplied_cents: int
    quote_id: int | None
    open_cents: int
    advance_cents: int


class PreviewChanged(DataConflictError):
    def __init__(self, current):
        super().__init__("预览已变化，本次未保存。请核对新结果后重新确认。")
        self.current = current


def _funds(conn, account, amount, customer, original=None):
    before = account_balance_cents(conn, account["id"])
    restored = original["amount_cents"] if original and original["account_id"] == account["id"] else 0
    after = before + (amount - restored if customer else restored - amount)
    if not -2**63 <= after < 2**63:
        raise ValidationError(f"资金账户 #{account['id']} 变动后超出整数分范围")
    return FundsImpact(account["id"], account["name"], before, after, amount,
                       original["id"] if original else None, restored,
                       business_flow=account["code"] == BUSINESS_FLOW_CODE)


def _plan(conn, customer, owner_id, amount, quote_id=None):
    items = (list_fifo_receivable_quotes(conn, owner_id) if customer
             else list_supplier_payable_batches(conn, owner_id))
    rows = []
    remaining = amount
    for item in items:
        pending = (item["net_total_cents"] - item["received_amount_cents"] if customer
                   else item["payable_cents"] - item["allocated_cents"])
        if pending <= 0:
            continue
        applied = min(remaining, pending)
        if applied or item["id"] == quote_id:
            rows.append(Allocation(item["id"], pending, applied, pending - applied))
        remaining -= applied
        if not remaining and quote_id is None:
            break
    if quote_id is not None and not any(row.target_id == quote_id for row in rows):
        quote = get_active_entity(conn, "quotes", quote_id)
        if not customer or not quote or quote["customer_id"] != owner_id or quote["status"] == "已取消":
            raise DataConflictError("入口报价已变化，请重新选择")
        rows.append(Allocation(quote_id, 0, 0, 0))
    return tuple(rows), remaining


def _apply(conn, payment_id, customer, rows):
    allocations = []
    for row in rows:
        if not row.amount_cents:
            continue
        if customer:
            add_allocation(conn, payment_id, row.target_id, row.amount_cents)
            add_quote_received_amount(conn, row.target_id, row.amount_cents)
            sync_quote_payment_state(conn, row.target_id)
        else:
            add_supplier_payment_allocation(conn, payment_id, row.target_id, row.amount_cents)
        allocations.append({"quote_id" if customer else "batch_id": row.target_id,
                            "amount_cents": row.amount_cents, "before_cents": row.before_cents,
                            "after_cents": row.after_cents})
    return allocations


class PaymentService:
    def __init__(self, db_path=None):
        self.db_path = db_path

    @staticmethod
    def _preview(conn, customer, owner_id, amount, pay_date, account_id, remark, quote_id=None):
        if type(amount) is not int or not 0 < amount <= 2**63 - 1:
            raise ValidationError("收付款金额必须为正整数分")
        LedgerPostingService.require_enabled(conn, pay_date)
        account = LedgerPostingService.require_cash_account(conn, account_id)
        party = require_active_party(conn, customer, owner_id)
        if customer:
            summary = check_customer_settlements(conn, owner_id)
        else:
            summary = check_supplier_settlements(conn, owner_id)
        rows, remaining = _plan(conn, customer, owner_id, amount, quote_id)
        return PaymentPreview(customer, owner_id, party["name"], summary["balance_cents"],
                              pay_date, remark, _funds(conn, account, amount, customer), rows, remaining,
                              quote_id, summary["open_cents"], summary["advance_cents"])

    def preview_customer_payment(self, customer_id, amount_cents, pay_date, *, account_id, remark="", quote_id=None):
        with closing(connect(self.db_path, read_only=True)) as conn:
            conn.execute("BEGIN")
            return self._preview(conn, True, customer_id, amount_cents, pay_date, account_id, remark, quote_id)

    def preview_supplier_payment(self, supplier_id, amount_cents, pay_date, *, account_id, remark=""):
        with closing(connect(self.db_path, read_only=True)) as conn:
            conn.execute("BEGIN")
            return self._preview(conn, False, supplier_id, amount_cents, pay_date, account_id, remark)

    def preview_correction(self, payment_id, amount_cents, pay_date, *, account_id):
        if type(amount_cents) is not int or not 0 < amount_cents <= 2**63 - 1:
            raise ValidationError("更正金额必须为正整数分")
        with closing(connect(self.db_path, read_only=True)) as conn:
            conn.execute("BEGIN")
            LedgerPostingService.require_enabled(conn, pay_date)
            original = self._reversible(conn, payment_id)
            account = LedgerPostingService.require_cash_account(conn, account_id)
            return _funds(conn, account, amount_cents, original["type"] == "receivable", original)

    def payment_detail(self, payment_id):
        return read_payment_detail(self.db_path, payment_id)

    def receive_customer_payment(
        self,
        customer_id: int,
        amount_cents: int,
        pay_date: str,
        method: str = "",
        remark: str = "",
        *,
        account_id: int | None = None,
        supersedes_id: int | None = None,
        request_key: str | None = None,
        expected_preview: PaymentPreview | None = None,
    ) -> PaymentReceipt:
        if isinstance(amount_cents, bool) or not isinstance(amount_cents, int):
            raise ValidationError("收款金额必须使用整数分")
        if amount_cents <= 0:
            raise ValidationError("收款金额必须大于 0")
        with transaction(self.db_path) as conn:
            request = BusinessRequest(conn, "customer_receipt", request_key,
                customer_id=customer_id, amount_cents=amount_cents, pay_date=pay_date,
                account_id=account_id, method=method, remark=remark, supersedes_id=supersedes_id)
            old = request.previous
            if old:
                return PaymentReceipt(old["payment_id"], old["allocated_cents"],
                                      amount_cents - old["allocated_cents"])
            if supersedes_id is not None:
                raise ValidationError("请通过收付款更正流程关联原单")
            if account_id is None:
                raise ValidationError("请选择收款资金账户")
            preview = self._preview(conn, True, customer_id, amount_cents, pay_date,
                                    account_id, remark, expected_preview.quote_id if expected_preview else None)
            if expected_preview is not None and preview != expected_preview:
                raise PreviewChanged(preview)
            payment_id = insert_payment(
                conn,
                customer_id=customer_id,
                pay_type="receivable",
                amount_cents=amount_cents,
                pay_date=pay_date,
                method=preview.funds.account_name,
                account_id=account_id,
                remark=remark,
                supersedes_id=supersedes_id,
            )
            allocations = _apply(conn, payment_id, True, preview.rows)
            unapplied = preview.unapplied_cents
            LedgerPostingService.post(
                conn,
                entry_date=pay_date,
                event_type="customer_receipt",
                source_type="payment",
                source_id=payment_id,
                idempotency_key=f"payment:{payment_id}:receive",
                lines=[
                    {
                        "account_id": account_id,
                        "debit_cents": amount_cents,
                        "customer_id": customer_id,
                    },
                    {
                        "account_code": "AR",
                        "credit_cents": amount_cents,
                        "customer_id": customer_id,
                    },
                ],
                remark=remark,
            )
            audit(
                conn,
                "payments",
                payment_id,
                "receive",
                after={
                    "amount_cents": amount_cents,
                    "customer_id": customer_id,
                    "account_id": account_id,
                    **_funds_audit(preview.funds, False),
                    "entry_quote": next((asdict(row) for row in preview.rows if not row.amount_cents), None),
                    "pay_date": pay_date,
                    "allocations": allocations,
                    "unapplied_cents": unapplied,
                },
            )
            log_operation(
                conn, "收款", "payments", payment_id, f"金额分={amount_cents}"
            )
            request.save(payment_id=payment_id, allocated_cents=amount_cents - unapplied)
            verify_postings(conn, payments=(payment_id,))
            check_customer_settlements(conn, customer_id, after_write=True)
            return PaymentReceipt(payment_id, amount_cents - unapplied, unapplied)

    def record_supplier_payment(
        self,
        supplier_id: int,
        amount_cents: int,
        pay_date: str,
        method: str = "",
        remark: str = "",
        *,
        account_id: int | None = None,
        supersedes_id: int | None = None,
        request_key: str | None = None,
        expected_preview: PaymentPreview | None = None,
        confirm_negative: bool = False,
    ) -> int:
        if isinstance(amount_cents, bool) or not isinstance(amount_cents, int):
            raise ValidationError("付款金额必须使用整数分")
        if amount_cents <= 0:
            raise ValidationError("付款金额必须大于 0")
        with transaction(self.db_path) as conn:
            request = BusinessRequest(conn, "supplier_payment", request_key,
                supplier_id=supplier_id, amount_cents=amount_cents, pay_date=pay_date,
                account_id=account_id, method=method, remark=remark, supersedes_id=supersedes_id)
            old = request.previous
            if old:
                return old["payment_id"]
            if supersedes_id is not None:
                raise ValidationError("请通过收付款更正流程关联原单")
            if account_id is None:
                raise ValidationError("请选择付款资金账户")
            preview = self._preview(conn, False, supplier_id, amount_cents, pay_date,
                                    account_id, remark, expected_preview.quote_id if expected_preview else None)
            if expected_preview is not None and preview != expected_preview:
                raise PreviewChanged(preview)
            if (expected_preview and not preview.funds.business_flow
                    and preview.funds.after_cents < 0 and not confirm_negative):
                raise ValidationError("付款后余额为负，请确认后继续")
            payment_id = insert_payment(
                conn,
                supplier_id=supplier_id,
                pay_type="payable",
                amount_cents=amount_cents,
                pay_date=pay_date,
                method=preview.funds.account_name,
                account_id=account_id,
                remark=remark,
                supersedes_id=supersedes_id,
            )
            allocations = _apply(conn, payment_id, False, preview.rows)
            unapplied = preview.unapplied_cents
            adjust_supplier_balance(conn, supplier_id, -amount_cents)
            LedgerPostingService.post(
                conn,
                entry_date=pay_date,
                event_type="supplier_payment",
                source_type="payment",
                source_id=payment_id,
                idempotency_key=f"payment:{payment_id}:pay",
                lines=[
                    {
                        "account_code": "AP",
                        "debit_cents": amount_cents,
                        "supplier_id": supplier_id,
                    },
                    {
                        "account_id": account_id,
                        "credit_cents": amount_cents,
                        "supplier_id": supplier_id,
                    },
                ],
                remark=remark,
            )
            audit(
                conn,
                "payments",
                payment_id,
                "pay",
                after={
                    "amount_cents": amount_cents,
                    "supplier_id": supplier_id,
                    "account_id": account_id,
                    **_funds_audit(preview.funds, confirm_negative),
                    "pay_date": pay_date,
                    "allocations": allocations,
                    "unapplied_cents": unapplied,
                },
            )
            log_operation(
                conn, "付款", "payments", payment_id, f"金额分={amount_cents}"
            )
            request.save(payment_id=payment_id)
            verify_postings(conn, payments=(payment_id,))
            check_supplier_settlements(conn, supplier_id, after_write=True)
            return payment_id

    @staticmethod
    def _reversible(conn, payment_id):
        payment = get_payment(conn, payment_id)
        if not payment:
            raise NotFoundError("收付款记录不存在")
        customer = payment["type"] == "receivable"
        require_active_party(conn, customer, payment["customer_id" if customer else "supplier_id"])
        if payment["entry_kind"] != "payment":
            raise DataConflictError("冲销记录不能再次冲销")
        if payment_has_reversal(conn, payment_id):
            raise DataConflictError("该记录已经冲销")
        refunds = list_payment_refunds(conn, payment_id)
        if refunds:
            dependencies = "、".join(
                f"销售退货#{row['sales_return_id']}" if row["sales_return_id"] is not None
                else f"采购退货#{row['purchase_return_id']}"
                for row in refunds
            )
            total = sum(row["amount_cents"] for row in refunds)
            raise DataConflictError(
                f"收付款#{payment_id} 已用于现金退款 {total} 分，不能作废或更正。"
                f"请核对{dependencies}。"
            )
        if customer:
            check_customer_settlements(conn, payment["customer_id"])
        else:
            check_supplier_settlements(conn, payment["supplier_id"])
        return payment

    def _void_in_transaction(self, conn, payment_id: int, reason: str, reversal_date: str) -> int:
        payment = self._reversible(conn, payment_id)
        original_key = (
            f"payment:{payment_id}:receive"
            if payment["type"] == "receivable"
            else f"payment:{payment_id}:pay"
        )
        original_entry = find_ledger_entry_by_key(conn, original_key)
        if not original_entry:
            raise ValidationError(
                "该历史流水没有资金账户，不能直接作废；请使用资金调整并填写原因"
            )

        reversal_id = insert_payment(
            conn,
            quote_id=payment["quote_id"],
            customer_id=payment["customer_id"],
            supplier_id=payment["supplier_id"],
            pay_type=payment["type"],
            amount_cents=payment["amount_cents"],
            pay_date=reversal_date,
            method=payment["method"],
            account_id=payment["account_id"],
            remark=reason,
            entry_kind="reversal",
            reversal_of_id=payment_id,
        )
        if payment["type"] == "receivable":
            allocations = list_payment_allocations(conn, payment_id)
            for allocation in allocations:
                add_allocation(
                    conn,
                    reversal_id,
                    allocation["quote_id"],
                    -allocation["amount_cents"],
                )
                add_quote_received_amount(
                    conn,
                    allocation["quote_id"],
                    -allocation["amount_cents"],
                )
                sync_quote_payment_state(conn, allocation["quote_id"])
        else:
            allocations = list_supplier_payment_allocations(conn, payment_id)
            for allocation in allocations:
                add_supplier_payment_allocation(
                    conn,
                    reversal_id,
                    allocation["batch_id"],
                    -allocation["amount_cents"],
                )
            adjust_supplier_balance(
                conn, payment["supplier_id"], payment["amount_cents"]
            )
        LedgerPostingService.reverse(
            conn,
            entry_id=original_entry["id"],
            entry_date=reversal_date,
            source_type="payment_reversal",
            source_id=reversal_id,
            idempotency_key=f"payment:{reversal_id}:reversal",
            reason=reason,
        )
        audit(
            conn,
            "payments",
            payment_id,
            "void",
            before=dict(payment),
            after={
                "reversal_id": reversal_id,
                "amount_cents": payment["amount_cents"],
                "allocations": allocations,
            },
            reason=reason,
        )
        log_operation(conn, "作废流水", "payments", payment_id, reason)
        verify_postings(conn, payments=(payment_id, reversal_id))
        if payment["type"] == "receivable":
            check_customer_settlements(conn, payment["customer_id"], after_write=True)
        else:
            check_supplier_settlements(conn, payment["supplier_id"], after_write=True)
        return reversal_id

    def void_payment(
        self,
        payment_id: int,
        reason: str,
        *,
        reversal_date: str | None = None,
    ) -> int:
        if not reason.strip():
            raise ValidationError("作废原因不能为空")
        reversal_date = reversal_date or date.today().isoformat()
        with transaction(self.db_path) as conn:
            LedgerPostingService.require_enabled(conn, reversal_date)
            return self._void_in_transaction(
                conn, payment_id, reason, reversal_date
            )

    def correct_payment(
        self,
        payment_id: int,
        *,
        amount_cents: int,
        pay_date: str,
        method: str = "",
        account_id: int | None = None,
        remark: str,
        reason: str,
        expected_funds: FundsImpact | None = None,
        confirm_negative: bool = False,
    ) -> int:
        if type(amount_cents) is not int or not 0 < amount_cents <= 2**63 - 1 or not reason.strip():
            raise ValidationError("更正金额必须大于 0，且必须填写原因")
        with transaction(self.db_path) as conn:
            LedgerPostingService.require_enabled(conn, pay_date)
            original = get_payment(conn, payment_id)
            if not original:
                raise NotFoundError("收付款记录不存在")
            account_id = original["account_id"] if account_id is None else account_id
            if account_id is None:
                raise ValidationError("请选择更正后的资金账户")
            account = LedgerPostingService.require_cash_account(conn, account_id)
            customer = original["type"] == "receivable"
            impact = _funds(conn, account, amount_cents, customer, original)
            if expected_funds is not None:
                if impact != expected_funds:
                    raise PreviewChanged(impact)
                if not customer and not impact.business_flow and impact.after_cents < 0 and not confirm_negative:
                    raise ValidationError("更正后余额为负，请确认后继续")
            self._void_in_transaction(conn, payment_id, reason, pay_date)
            replacement_id = insert_payment(
                conn,
                quote_id=original["quote_id"],
                customer_id=original["customer_id"],
                supplier_id=original["supplier_id"],
                pay_type=original["type"],
                amount_cents=amount_cents,
                pay_date=pay_date,
                method=account["name"],
                account_id=account_id,
                remark=remark,
                supersedes_id=payment_id,
            )
            owner_id = original["customer_id"] if customer else original["supplier_id"]
            rows, unapplied = _plan(conn, customer, owner_id, amount_cents)
            allocations = _apply(conn, replacement_id, customer, rows)
            if customer:
                lines = [
                    {
                        "account_id": account_id,
                        "debit_cents": amount_cents,
                        "customer_id": original["customer_id"],
                    },
                    {
                        "account_code": "AR",
                        "credit_cents": amount_cents,
                        "customer_id": original["customer_id"],
                    },
                ]
                event_type = "customer_receipt"
            else:
                adjust_supplier_balance(
                    conn, original["supplier_id"], -amount_cents
                )
                lines = [
                    {
                        "account_code": "AP",
                        "debit_cents": amount_cents,
                        "supplier_id": original["supplier_id"],
                    },
                    {
                        "account_id": account_id,
                        "credit_cents": amount_cents,
                        "supplier_id": original["supplier_id"],
                    },
                ]
                event_type = "supplier_payment"
            LedgerPostingService.post(
                conn,
                entry_date=pay_date,
                event_type=event_type,
                source_type="payment",
                source_id=replacement_id,
                idempotency_key=(
                    f"payment:{replacement_id}:receive"
                    if original["type"] == "receivable"
                    else f"payment:{replacement_id}:pay"
                ),
                lines=lines,
                status="corrected",
                supersedes_id=find_ledger_entry_by_key(
                    conn,
                    (
                        f"payment:{payment_id}:receive"
                        if original["type"] == "receivable"
                        else f"payment:{payment_id}:pay"
                    ),
                )["id"],
                remark=remark,
                reason=reason,
            )
            audit(
                conn,
                "payments",
                replacement_id,
                "correct",
                after={
                    "supersedes_id": payment_id,
                    **_funds_audit(impact, confirm_negative),
                    "amount_cents": amount_cents,
                    "account_id": account_id,
                    "pay_date": pay_date,
                    "allocations": allocations,
                    "unapplied_cents": unapplied,
                },
                reason=reason,
            )
            log_operation(
                conn,
                "更正流水",
                "payments",
                replacement_id,
                f"原流水 {payment_id}; {reason}",
            )
            verify_postings(conn, payments=(replacement_id,))
            if customer:
                check_customer_settlements(conn, owner_id, after_write=True)
            else:
                check_supplier_settlements(conn, owner_id, after_write=True)
            return replacement_id
