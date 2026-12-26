"""Customer and supplier write use cases."""

from __future__ import annotations

from src import diagnostics
from src.models.connection import transaction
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
from src.services.exceptions import NotFoundError, ValidationError
from src.utils.tax import valid_tax_rate


def _clean_name(name: str, label: str) -> str:
    cleaned = (name or "").strip()
    if not cleaned:
        raise ValidationError(f"{label}名称不能为空")
    return cleaned


class CustomerService:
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
            current = get_active_entity(conn, "customers", customer_id)
            if not current or (name is not None and current["name"] != name):
                raise ValidationError("客户已变更，请重新选择")
            return customer_id
        if not name or not name.strip():
            return None
        name = name.strip()
        matches = customers_named(conn, name)
        active = [c["id"] for c in matches if c["deleted_at"] is None]
        if len(active) == 1:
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

    def delete(self, customer_id: int, reason: str = "用户删除客户") -> bool:
        with transaction(self.db_path) as conn:
            customer = get_active_entity(conn, "customers", customer_id)
            if not customer:
                raise NotFoundError("客户不存在或已删除")
            deleted = soft_delete(conn, "customers", customer_id, reason)
            log_operation(
                conn,
                "删除客户",
                "customers",
                customer_id,
                f"名称={customer['name']}",
            )
            return deleted


class SupplierService:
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
        if len(active) > 1:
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

    def delete(self, supplier_id: int, reason: str = "用户删除供应商") -> bool:
        with transaction(self.db_path) as conn:
            supplier = get_active_entity(conn, "suppliers", supplier_id)
            if not supplier:
                raise NotFoundError("上游不存在或已删除")
            deleted = soft_delete(conn, "suppliers", supplier_id, reason)
            log_operation(
                conn,
                "删除供应商",
                "suppliers",
                supplier_id,
                f"名称={supplier['name']}",
            )
            return deleted
