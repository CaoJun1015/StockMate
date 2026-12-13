"""Signed account impacts. Callers recheck under the owning write lock."""
from contextlib import closing
from dataclasses import asdict, dataclass

from src.models.connection import connect
from src.models.finance_repository import account_balance_cents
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


def funds_audit(impact, confirmed):
    return {"funds": asdict(impact), "negative_confirmed": bool(confirmed and impact.after_cents < 0)}


def impact_for(conn, account_id, delta_cents, *, actual=False):
    if type(delta_cents) is not int:
        raise ValidationError("账户变动必须为整数分")
    account = LedgerPostingService.require_cash_account(conn, account_id)
    before = account_balance_cents(conn, account_id)
    after = delta_cents if actual else before + delta_cents
    return FundsImpact(account_id, account["name"], before, after, abs(after - before))


def preview_funds(db_path, account_id, delta_cents, *, actual=False):
    with closing(connect(db_path, read_only=True)) as conn:
        conn.execute("BEGIN")
        return impact_for(conn, account_id, delta_cents, actual=actual)


def verify_funds(current, expected, confirmed=False, *, adjustment=False):
    # Legacy callers without a desktop preview retain their original contract.
    if expected is None:
        return {}
    if current != expected:
        raise DataConflictError("账户或实付金额已变化，请重新核对。")
    negative = current.after_cents < 0 and current.after_cents < current.before_cents
    if negative and not adjustment and not confirmed:
        raise ValidationError("扣款后账户余额为负，请先确认。")
    return funds_audit(current, negative and confirmed)
