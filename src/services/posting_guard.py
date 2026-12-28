"""Verify the affected source documents before committing a business request."""
from src.models.posting_checks import PostingChecks
from src.models import repositories
from src.models.connection import pause_business_writes
from src.models.finance_queries import counterparty_rows
from src.models.finance_repository import (
    customer_settlement_conflict, list_unattributed_cash_refunds, payment_source_conflict,
    supplier_settlement_conflict,
)
from src.services.exceptions import DataConflictError


def check_customer_settlements(conn, customer_id, *, after_write=False):
    return _check_settlements(conn, True, customer_id, after_write)


def check_supplier_settlements(conn, supplier_id, *, after_write=False):
    return _check_settlements(conn, False, supplier_id, after_write)


def _check_settlements(conn, customer, party_id, after_write):
    """Validate the same snapshot used to calculate a receipt, advance or refund."""
    def reject(detail):
        party = "客户" if customer else "供应商"
        message = f"{party} #{party_id} {detail}。本次未保存，请到数据健康与修复中心核对。"
        if not after_write:
            # Only a discrepancy in committed history should suspend the workspace.
            pause_business_writes(conn, message)
        raise DataConflictError(message)

    if customer:
        quote_id = customer_settlement_conflict(conn, party_id)
        if quote_id is not None:
            reject(f"报价 #{quote_id} 的已收、分配或出库状态不一致")
    else:
        batch_id = supplier_settlement_conflict(conn, party_id)
        if batch_id is not None:
            reject(f"批次 #{batch_id} 的应付、分配或冲销不一致")
    if after_write:
        return
    kind = "customer" if customer else "supplier"
    unresolved = list_unattributed_cash_refunds(conn, owner_field=f"{kind}_id", owner_id=party_id,
                                                pay_type="receivable" if customer else "payable")
    if unresolved:
        label = "销售退货" if customer else "采购退货"
        reject(f"退款来源无法确定，请核对{label} #{unresolved[0]['id']}")
    payment_id = payment_source_conflict(conn, customer, party_id)
    if payment_id is not None:
        reject(f"流水 #{payment_id} 的原款、分配或退款来源不一致")
    summary, = counterparty_rows(conn, kind, include_settled=True, party_id=party_id)
    if summary["advance_cents"] < 0 or summary["open_cents"] - summary["advance_cents"] != summary["balance_cents"]:
        reject("未结、可用预收与应收账本不一致" if customer else "未结、可用预付与应付账本不一致")
    if not customer:
        supplier = repositories.get_active_entity(conn, "suppliers", party_id)
        if type(supplier["balance_cents"]) is not int or supplier["balance_cents"] != summary["balance_cents"]:
            reject("档案应付余额与应付账本不一致")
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
