"""Customer and supplier write use cases."""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from src import diagnostics
from src.models.connection import connect, pause_business_writes, transaction
from src.models.party_history import party_history, restore_party, archived_ids, unowned_sales
from src.models.repositories import (
    audit,
    get_active_entity,
    insert_customer, customers_named,
    insert_supplier,
    find_suppliers_by_exact_name,
    log_operation,
    soft_delete,
    update_customer,
    update_supplier,
)
from src.services.exceptions import DataConflictError, NotFoundError, ValidationError
from src.utils.tax import valid_tax_rate


def _clean_name(name: str, label: str) -> str:
    cleaned = (name or "").strip()
    if not cleaned:
        raise ValidationError(f"{label}名称不能为空")
    return cleaned


def require_active_party(conn, customer, number):
    table, label = ("customers", "客户") if customer else ("suppliers", "供应商")
    if type(number) is not int or not 0 < number < 2**63:
        raise ValidationError(f"请先在原单选择有效{label}并保存，再重新确认")
    party = get_active_entity(conn, table, number)
    if not party:
        raise NotFoundError(f"{label} #{number} 不存在或已删除（已归档），请先核实并恢复原 ID")
    return party


@dataclass(frozen=True)
class RestorePreview:
    kind: str
    number: int
    name: str
    archived_at: str
    reason: str | None
    archive_event: int | None
    namesakes: tuple
    open_cents: int
    advance_cents: int
    balance_cents: int
    pending: tuple
    outstanding: tuple
    refunds: tuple


def _obligations(state, customer):
    balance, row = state["balance"], state["record"]
    reasons = []
    if state["pending"]:
        reasons.append(f"待履行报价 {state['pending']}，请先改派或取消")
    if state["outstanding"]:
        reasons.append(f"未清{'报价' if customer else '批次'}（ID，分）{state['outstanding']}")
    if state["refunds"]:
        reasons.append(f"退款来源未明，退货单 {state['refunds']}")
    due, available, net = balance["open_cents"], balance["advance_cents"], balance["balance_cents"]
    if due or available or net:
        reasons.append(f"未结 {due} 分，可用款 {available} 分，账本净额 {net} 分")
    if (not customer or not balance["enabled"]) and row["balance_cents"] != 0:
        reasons.append(f"原余额 {row['balance_cents']} 分，须核实")
    return reasons


def check_opening_parties(conn):
    sale = unowned_sales(conn).fetchone()
    if sale:
        raise DataConflictError(f"历史报价 #{sale[0]} 缺少客户，不能建立期初")
    for kind, table in (("customer", "customers"), ("supplier", "suppliers")):
        for row in archived_ids(conn, table):
            state = party_history(conn, kind, row["id"])
            problems = _obligations(state, kind == "customer")
            if problems:
                raise ValidationError(f"请先恢复已归档的 {row['name']} #{row['id']} 并核实期初。"
                                      + "；".join(problems))


class _PartyLifecycle:
    def _check_evidence(self, conn):
        from src.services.reconciliation_service import ReconciliationService
        try:
            report = ReconciliationService(self.db_path).run(conn=conn, require_current=True)
        except Exception:
            pause_business_writes(conn, "档案变更前对账未完成，请重新检查。")
            raise
        if not report.is_clean:
            pause_business_writes(conn, report.issues[0].message)
            raise DataConflictError("对账异常，暂停档案变更。" + report.issues[0].message)

    def _require_settled(self, conn, number):
        state = party_history(conn, self.kind, number)
        problems = _obligations(state, self.kind == "customer")
        if problems:
            raise ValidationError(f"不能归档 #{number}。" + "；".join(problems))
        self._check_evidence(conn)

    def archived(self):
        with closing(connect(self.db_path, read_only=True)) as conn:
            return archived_ids(conn, self.table)

    def _preview(self, conn, number):
        if type(number) is not int or not 0 < number < 2**63:
            raise ValidationError("请选择原档案 ID")
        state = party_history(conn, self.kind, number)
        if not state or state["record"]["deleted_at"] is None:
            raise DataConflictError("原档案已恢复或不存在，请刷新")
        row, balance = state["record"], state["balance"]
        return RestorePreview(self.kind, number, row["name"], row["deleted_at"], row["deleted_reason"],
            state["event"], state["namesakes"], balance["open_cents"], balance["advance_cents"],
            balance["balance_cents"], state["pending"], state["outstanding"], state["refunds"]), row

    def preview_restore(self, number):
        with closing(connect(self.db_path, read_only=True)) as conn:
            conn.execute("BEGIN")
            return self._preview(conn, number)[0]

    def restore(self, preview, *, reason):
        if type(preview) is not RestorePreview or not isinstance(reason, str) or not reason.strip():
            raise ValidationError("请核对原档案并填写恢复理由")
        with transaction(self.db_path) as conn:
            current, before = self._preview(conn, preview.number)
            if current != preview:
                raise DataConflictError("档案、往来或同名记录已变化，请重新确认")
            self._check_evidence(conn)
            if restore_party(conn, self.table, preview.number, preview.archived_at) != 1:
                raise DataConflictError("归档状态已变化，请刷新")
            after = dict(before, deleted_at=None, deleted_reason=None)
            audit(conn, self.table, preview.number, "restore_party", before=before, after=after, reason=reason)
            log_operation(conn, "恢复原档案", self.table, preview.number, reason)
            return preview.number


class CustomerService(_PartyLifecycle):
    kind, table = "customer", "customers"

    def __init__(self, db_path=None):
        self.db_path = db_path

    def create(
        self,
        *,
        name: str,
        wechat: str = "",
        qq: str = "",
        phone: str = "",
        note: str = "",
        default_tax_rate: float | None = None,
    ) -> int:
        name = _clean_name(name, "客户")
        if not valid_tax_rate(default_tax_rate):
            raise ValidationError("客户默认税率须在 0% 到 100% 之间")
        with transaction(self.db_path) as conn:
            customer_id = insert_customer(
                conn,
                name=name,
                wechat=wechat,
                qq=qq,
                phone=phone,
                note=note,
                default_tax_rate=default_tax_rate,
            )
            audit(
                conn,
                "customers",
                customer_id,
                "create",
                after={"name": name},
            )
            log_operation(conn, "新增客户", "customers", customer_id, f"名称={name}")
            return customer_id

    @staticmethod
    def resolve_for_quote(conn, customer_id, name):
        if customer_id is not None:
            current = require_active_party(conn, True, customer_id)
            if not current or (name is not None and current["name"] != name):
                raise ValidationError("客户已变更，请重新选择")
            return customer_id
        if not name or not name.strip():
            return None
        name = name.strip()
        matches = customers_named(conn, name)
        active = [c["id"] for c in matches if c["deleted_at"] is None]
        if len(active) == 1 and len(matches) == 1:
            return active[0]
        if matches:
            raise ValidationError("客户同名或已删除，请选择具体客户并核对 ID")
        customer_id = insert_customer(conn, name=name)
        audit(conn, "customers", customer_id, "create", after={"name": name})
        log_operation(conn, "新增客户", "customers", customer_id, f"名称={name}")
        return customer_id

    def update(
        self,
        customer_id: int,
        *,
        name: str,
        wechat: str = "",
        qq: str = "",
        phone: str = "",
        note: str = "",
        default_tax_rate: float | None = None,
    ) -> None:
        name = _clean_name(name, "客户")
        if not valid_tax_rate(default_tax_rate):
            raise ValidationError("客户默认税率须在 0% 到 100% 之间")
        with transaction(self.db_path) as conn:
            before = get_active_entity(conn, "customers", customer_id)
            if not before:
                raise NotFoundError("客户不存在或已删除")
            update_customer(
                conn,
                customer_id,
                name=name,
                wechat=wechat,
                qq=qq,
                phone=phone,
                note=note,
                default_tax_rate=default_tax_rate,
            )
            audit(
                conn,
                "customers",
                customer_id,
                "update",
                before=before,
                after={
                    "name": name,
                    "wechat": wechat,
                    "qq": qq,
                    "phone": phone,
                    "note": note,
                    "default_tax_rate": default_tax_rate,
                },
            )
            log_operation(conn, "编辑客户", "customers", customer_id, f"名称={name}")

    def delete(self, customer_id: int, reason: str = "用户归档客户") -> bool:
        with transaction(self.db_path) as conn:
            customer = get_active_entity(conn, "customers", customer_id)
            if not customer:
                raise NotFoundError("客户不存在或已删除")
            self._require_settled(conn, customer_id)
            deleted = soft_delete(conn, "customers", customer_id, reason)
            log_operation(
                conn,
                "删除客户",
                "customers",
                customer_id,
                f"名称={customer['name']}",
            )
            return deleted


class SupplierService(_PartyLifecycle):
    kind, table = "supplier", "suppliers"

    def __init__(self, db_path=None):
        self.db_path = db_path

    def create(
        self,
        *,
        name: str,
        wechat: str = "",
        qq: str = "",
        phone: str = "",
        note: str = "",
        **_ignored,
    ) -> int:
        with transaction(self.db_path) as conn:
            return self.create_in_connection(conn, name=name, wechat=wechat,
                                             qq=qq, phone=phone, note=note)

    @staticmethod
    def create_in_connection(conn, *, name, wechat="", qq="", phone="", note=""):
        """Create with existing audit semantics; the caller owns the transaction."""
        name = _clean_name(name, "上游")
        supplier_id = insert_supplier(
            conn,
            name=name,
            wechat=wechat,
            qq=qq,
            phone=phone,
            note=note,
        )
        audit(
            conn,
            "suppliers",
            supplier_id,
            "create",
            after={"name": name},
        )
        log_operation(conn, "新增供应商", "suppliers", supplier_id, f"名称={name}")
        return supplier_id

    @staticmethod
    def resolve_for_receipt(conn, name, supplier_id=None, selected_name=None, *, preview=False):
        if not isinstance(name, str):
            raise ValidationError("供应商名称必须为文本")
        name = name.strip()
        if not name:
            return None
        # A preserved selection is checked against its snapshot, not the live label.
        if supplier_id is not None and selected_name is not None and name == selected_name:
            supplier = get_active_entity(conn, "suppliers", supplier_id)
            if not supplier or supplier["name"] != selected_name:
                raise ValidationError("所选供应商已删除或改名，请重新选择", diagnostic_code="SUPPLIER_DELETED" if not supplier else "SUPPLIER_NAME_ID_MISMATCH")
            diagnostics.emit("supplier.resolved", "selected", entity_id=supplier_id, name_matches=True)
            return supplier_id
        matches = find_suppliers_by_exact_name(conn, name)
        active = [row for row in matches if row["deleted_at"] is None]
        if active and len(matches) > 1:
            raise ValidationError("存在同名供应商，请从列表选择具体供应商（核对 ID）", diagnostic_code="SUPPLIER_AMBIGUOUS")
        if active:
            diagnostics.emit("supplier.resolved", "exact_match", entity_id=active[0]["id"], name_matches=name == selected_name)
            return active[0]["id"]
        if matches:
            raise ValidationError("存在同名已删除供应商，请到供应商管理核实或恢复", diagnostic_code="SUPPLIER_DELETED")
        if preview:
            return None
        created = SupplierService.create_in_connection(conn, name=name)
        diagnostics.emit("supplier.resolved", "created", entity_id=created, name_matches=False)
        return created

    def update(
        self,
        supplier_id: int,
        *,
        name: str,
        wechat: str = "",
        qq: str = "",
        phone: str = "",
        note: str = "",
        **_ignored,
    ) -> None:
        name = _clean_name(name, "上游")
        with transaction(self.db_path) as conn:
            before = get_active_entity(conn, "suppliers", supplier_id)
            if not before:
                raise NotFoundError("上游不存在或已删除")
            update_supplier(
                conn,
                supplier_id,
                name=name,
                wechat=wechat,
                qq=qq,
                phone=phone,
                note=note,
            )
            audit(
                conn,
                "suppliers",
                supplier_id,
                "update",
                before=before,
                after={
                    "name": name,
                    "wechat": wechat,
                    "qq": qq,
                    "phone": phone,
                    "note": note,
                },
            )
            log_operation(conn, "编辑供应商", "suppliers", supplier_id, f"名称={name}")

    def delete(self, supplier_id: int, reason: str = "用户归档供应商") -> bool:
        with transaction(self.db_path) as conn:
            supplier = get_active_entity(conn, "suppliers", supplier_id)
            if not supplier:
                raise NotFoundError("上游不存在或已删除")
            self._require_settled(conn, supplier_id)
            deleted = soft_delete(conn, "suppliers", supplier_id, reason)
            log_operation(
                conn,
                "删除供应商",
                "suppliers",
                supplier_id,
                f"名称={supplier['name']}",
            )
            return deleted
