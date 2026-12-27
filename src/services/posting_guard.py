"""Verify the affected source documents before committing a business request."""
from src.models.posting_checks import PostingChecks
from src.models import repositories
from src.models.connection import pause_business_writes
from src.models.finance_queries import counterparty_rows
from src.models.finance_repository import customer_settlement_conflict, list_unattributed_cash_refunds
from src.services.exceptions import DataConflictError


def check_customer_settlements(conn, customer_id, *, after_write=False):
    """Validate the same snapshot used to calculate a receipt, advance or refund."""
    def reject(detail):
        message = f"客户 #{customer_id} {detail}。本次未保存，请到数据健康与修复中心核对。"
        if not after_write:
            # Only a discrepancy in committed history should suspend the workspace.
            pause_business_writes(conn, message)
        raise DataConflictError(message)

    quote_id = customer_settlement_conflict(conn, customer_id)
    if quote_id is not None:
        reject(f"报价 #{quote_id} 的已收、分配或出库状态不一致")
    if after_write:
        return
    unresolved = list_unattributed_cash_refunds(
        conn, owner_field="customer_id", owner_id=customer_id, pay_type="receivable")
    if unresolved:
        reject(f"退款来源无法确定，请核对销售退货 #{unresolved[0]['id']}")
    summary, = counterparty_rows(conn, "customer", include_settled=True, party_id=customer_id)
    if summary["advance_cents"] < 0 or summary["open_cents"] - summary["advance_cents"] != summary["balance_cents"]:
        reject("未结、可用预收与应收账本不一致")
    return summary


def adjust_supplier_balance(conn, supplier_id, delta_cents):
    try:
        repositories.adjust_supplier_balance(conn, supplier_id, delta_cents)
    except OverflowError as exc:
        raise DataConflictError(f"供应商 #{supplier_id} 应付余额超出整数分范围或不可用") from exc


def verify_postings(conn, *, payments=(), batch_id=None, quote_id=None, sale_id=None, purchase_id=None):
    check = PostingChecks(conn)
    for number in payments:
        payment = check.one("payments", id=number)
        if payment is None:
            raise DataConflictError(f"收付 #{number} 未保存")
        check.payment(payment)
    if batch_id is not None:
        check.purchase(check.one("batches", id=batch_id))
    if quote_id is not None:
        snapshot = check.one("shipment_snapshots", quote_id=quote_id)
        if not snapshot:
            raise DataConflictError(f"报价 #{quote_id} 缺少出库快照")
        check.shipment(snapshot)
    if sale_id is not None:
        check.returned(check.one("sales_returns", id=sale_id), True)
    if purchase_id is not None:
        check.returned(check.one("purchase_returns", id=purchase_id), False)
    if check.issues:
        raise DataConflictError("本次凭证核验失败：" + "；".join(issue[3] for issue in check.issues))
