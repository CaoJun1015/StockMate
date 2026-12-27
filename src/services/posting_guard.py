"""Verify the affected source documents before committing a business request."""
from src.models.posting_checks import PostingChecks
from src.models import repositories
from src.services.exceptions import DataConflictError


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
