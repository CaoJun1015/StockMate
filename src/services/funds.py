"""Signed account impacts. Callers recheck under the owning write lock."""
import sqlite3
from contextlib import closing
from dataclasses import asdict, dataclass

from src.models.connection import connect
from src.models.finance_repository import BUSINESS_FLOW_CODE, account_balance_cents
from src.services.exceptions import DataConflictError, ValidationError
from src.services.ledger_posting_service import LedgerPostingService


@dataclass(frozen=True)
class FundsImpact:
    account_id: int
    account_name: str
    before_cents: int
    after_cents: int
    amount_cents: int
    original_id: int | None = None
    restored_cents: int = 0
    business_flow: bool = False


def funds_audit(impact, confirmed):
    return {"funds": asdict(impact),
            "negative_confirmed": bool(not impact.business_flow and confirmed and impact.after_cents < 0)}


def impact_for(conn, account_id, delta_cents, *, actual=False):
    if type(account_id) is not int or not 0 < account_id < 2**63:
        raise ValidationError("资金账户 ID 必须为正整数")
    if type(delta_cents) is not int or not -2**63 <= delta_cents < 2**63:
        raise ValidationError("账户变动必须为有效的整数分")
    account = LedgerPostingService.require_cash_account(conn, account_id)
    try:
        before = account_balance_cents(conn, account_id)
    except (sqlite3.OperationalError, OverflowError) as exc:
        raise ValidationError(f"账户 #{account_id} 账面金额无法精确汇总：{exc}") from exc
    after = delta_cents if actual else before + delta_cents
    if not -2**63 <= after < 2**63 or abs(after - before) >= 2**63:
        raise ValidationError(f"账户 #{account_id} 余额或变动超出整数分范围")
    return FundsImpact(account_id, account["name"], before, after, abs(after - before),
                       business_flow=account["code"] == BUSINESS_FLOW_CODE)


def preview_funds(db_path, account_id, delta_cents, *, actual=False):
    with closing(connect(db_path, read_only=True)) as conn:
        conn.execute("BEGIN")
        return impact_for(conn, account_id, delta_cents, actual=actual)


def verify_funds(current, expected, confirmed=False, *, adjustment=False):
    # Legacy callers without a desktop preview retain their original contract.
    if expected is None:
        return {}
    if (type(expected) is not FundsImpact
            or any(type(v) is not int for v in (expected.account_id, expected.before_cents,
                   expected.after_cents, expected.amount_cents, expected.restored_cents))
            or (expected.original_id is not None and type(expected.original_id) is not int)):
        raise ValidationError("资金预览数据无效，请重新核对")
    if current != expected:
        raise DataConflictError("账户或实付金额已变化，请重新核对。")
    negative = current.after_cents < 0 and current.after_cents < current.before_cents
    if negative and not current.business_flow and not adjustment and not confirmed:
        raise ValidationError("扣款后账户余额为负，请先确认。")
    return funds_audit(current, negative and confirmed)
