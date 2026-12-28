"""Preview cache repairs on a private snapshot and commit only a clean, audited result."""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from src.models.connection import (
    BackupInfo, DatabaseRestoreError, _allow_database_maintenance, connect, create_backup,
    database_version_and_integrity, file_sha256, get_database_path, isolated_preview, transaction,
)
from src.models.finance_queries import get_missing_supplier_ledger_balances
from src.models.migrations import UnexpectedBusinessTrigger, verify_current_database
from src.models.repair_repository import (
    batch_evidence, maintenance_blocker, quote_evidence, refresh_cache, snapshot_digest,
    supplier_evidence, unused_customer,
)
from src.models.repositories import audit, log_operation
from src.models.schema import SCHEMA_VERSION
from src.services.data_safety import check_backup_file
from src.services.exceptions import DataConflictError, ValidationError
from src.services.reconciliation_service import ReconciliationIssue, ReconciliationReport, ReconciliationService
from src.utils.money import format_yuan


LABELS = {"quotes": "报价", "batches": "库存批次", "suppliers": "供应商", "customers": "客户"}


def _review_guidance(report):
    steps = []
    for issue in report.issues:
        code = issue.code
        if code in {"INVENTORY_SN", "RETURN_SN_OWNERSHIP"}:
            step = "按序列号核对原出库、退货回库和再次出库记录，不能自动选择归属批次。"
        elif code.startswith(("INVENTORY_", "SHIPMENT_")) or code == "RETURN_QUANTITY":
            step = "逐笔核对采购入库、出库分配、退货和库存凭证。缺失的原始流水无法自动补写。"
        elif code.startswith("REFUND_SOURCE") or issue.entity_type == "payments":
            step = "核对收付款主体、原单、冲销和退款来源。请勿重复收付款来抵消差异。"
        elif issue.entity_type == "customers":
            step = "核对客户期初余额、预收和退款。不能直接用应收账本余额填入客户档案。"
        elif issue.entity_type == "suppliers":
            step = "核对同一供应商的采购、退货、付款、退款与应付账本，确认双方金额一致。"
        elif issue.entity_type == "quotes":
            step = "按报价编号核对出库快照、原凭证、同客户收款分配和退货，不能推测缺失的收款。"
        else:
            step = "请保留当前库，导出核对报告，凭原始单据逐项核实下方差异。"
        if step not in steps:
            steps.append(step)
    return "\n".join(f"• {step}" for step in steps)


def display_values(entity, values):
    if entity == "quotes":
        received = values["received_amount_cents"]
        amount = "缺失" if received is None else format_yuan(received, decimals=2)
        return f"{values['status']} · 已收 {amount} · 结清 {values['paid'] or '未标记'}"
    if entity == "batches":
        return f"剩余 {values['remaining']} 台"
    cents = values["balance_cents"]
    if cents is None:
        return "缺失"
    label = "初始余额" if entity == "customers" else (
        "应付" if cents > 0 else "预付或待退" if cents < 0 else "已结清")
    return f"{label} {format_yuan(abs(cents), decimals=2)}"


@dataclass(frozen=True)
class CacheChange:
    entity_type: str
    entity_id: int
    before: dict
    after: dict
    evidence: str
    name: str = ""

    @property
    def title(self):
        return f"{LABELS[self.entity_type]} #{self.entity_id} {self.name}".strip()

    def summary(self):
        return (f"{self.title}   {display_values(self.entity_type, self.before)}"
                f" → {display_values(self.entity_type, self.after)}")


@dataclass(frozen=True)
class HistoricalRepairPlan:
    report: ReconciliationReport
    repairable: tuple[CacheChange, ...] = ()
    path: Path | None = None
    digest: str = ""
    blocked: str = ""

    def format_text(self):
        if self.repairable:
            changes = "\n".join(f"{item.summary()}\n依据：{item.evidence}" for item in self.repairable)
            return (f"可修复 {len(self.repairable)} 项，隔离试算已通过。\n{changes}\n\n"
                    f"只重算显示数据，不补记交易、不改变实物库存或原始凭证。\n{self.report.format_text()}")
        return "\n".join(filter(None, (self.blocked, self.report.format_text())))


@dataclass(frozen=True)
class HistoricalRepairResult:
    backup: BackupInfo
    applied: tuple[CacheChange, ...]
    remaining_report: ReconciliationReport


def _derive(conn, report):
    if maintenance_blocker(conn):
        return ()
    affected = {(i.entity_type, i.entity_id) for i in report.issues
                if i.entity_id is not None and i.entity_type in LABELS}
    changes = []
    for kind, number in sorted(affected):
        if kind == "suppliers":
            row = supplier_evidence(conn, number)
            if row and row["balance_cents"] != row["expected"]:
                changes.append(CacheChange(kind, number, {"balance_cents": row["balance_cents"]},
                    {"balance_cents": row["expected"]},
                    f"应付账本 {row['lines']} 行，按采购、退货、付款和退款独立核对", row["name"]))
        elif kind == "customers":
            row = unused_customer(conn, number)
            if row:
                changes.append(CacheChange(kind, number, {"balance_cents": None}, {"balance_cents": 0},
                    "有建档记录，无报价、收付款或账本分录，仅补回建档初值", row["name"]))
        elif kind == "batches":
            data = batch_evidence(conn, number)
            if data and data[0] != data[1]:
                remaining, expected, count, cost = data
                changes.append(CacheChange(kind, number, {"remaining": remaining}, {"remaining": expected},
                    f"{count} 条库存流水逐笔对应入库、出库分配和退货，原单位成本 {format_yuan(cost, decimals=2)}，"
                    "与库存凭证核对"))
        elif kind == "quotes":
            row = quote_evidence(conn, number)
            if not row:
                continue
            net = row["revenue_cents"] - row["refunds"]
            amount = row["allocated"]
            if (type(amount) is not int or type(net) is not int or not 0 <= amount <= net
                    or (row["received_amount_cents"] is not None and type(row["received_amount_cents"]) is not int)
                    or not 0 <= row["returned"] <= row["quantity"]):
                continue
            paid = net > 0 and amount == net
            status = "已全退" if row["returned"] == row["quantity"] else "已收款" if paid else "已出库"
            after = dict(received_amount_cents=amount, paid="是" if paid else "否", status=status)
            before = {key: row[key] for key in after}
            if before != after:
                changes.append(CacheChange(kind, number, before, after,
                    f"出库快照 #{row['snapshot']}、凭证 #{row['ledger_entry_id']}，"
                    f"出库 {row['quantity']} 台，已退 {row['returned']} 台，净应收 {format_yuan(net, decimals=2)}，"
                    f"同客户分配 {format_yuan(amount, decimals=2)}",
                    f"客户 #{row['customer_id']} {row['name']}"))
    return tuple(changes)


class HistoricalRepairService:
    def __init__(self, db_path=None):
        self.db_path = Path(db_path or get_database_path()).resolve()

    def audit(self) -> HistoricalRepairPlan:
        with closing(connect(self.db_path, read_only=True)) as conn:
            conn.execute("BEGIN")
            try:
                report = ReconciliationService(self.db_path).run(conn=conn, require_current=True)
            except UnexpectedBusinessTrigger as exc:
                issue = ReconciliationIssue("UNEXPECTED_TRIGGER", str(exc))
                return HistoricalRepairPlan(ReconciliationReport("", (issue,)), blocked=str(exc))
            if report.is_clean:
                return HistoricalRepairPlan(report)
            changes = _derive(conn, report)
            if changes:
                with isolated_preview(conn) as trial:
                    for item in changes:
                        refresh_cache(trial, item)
                    remaining = ReconciliationService(self.db_path).run(conn=trial)
                if remaining.is_clean:
                    return HistoricalRepairPlan(report, changes, self.db_path, snapshot_digest(conn))
                return HistoricalRepairPlan(report, blocked=(
                    f"隔离试算仍有 {len(remaining.issues)} 项差异，已暂停全部修复。\n"
                    f"{_review_guidance(remaining)}\n\n以下为当前库的原始检查结果。"))
            if blocker := maintenance_blocker(conn):
                return HistoricalRepairPlan(report, blocked=blocker)
            return HistoricalRepairPlan(report, blocked=(
                f"缺少可独立核实的证据，本次未修改数据。\n{_review_guidance(report)}\n"))

    def _create_verified_backup(self) -> BackupInfo:
        backup = create_backup(self.db_path, prefix="pre_historical_repair", retain=False)
        if backup is None:
            raise DataConflictError("历史修复前安全备份失败：数据库文件不存在")
        try:
            version, integrity = database_version_and_integrity(backup.path)
            if version != SCHEMA_VERSION or integrity != "ok" or file_sha256(backup.path) != backup.sha256:
                raise ValueError("版本、完整性或 SHA-256 校验失败")
        except Exception as exc:
            raise DataConflictError(f"候选备份未通过验证（{backup.path}）。\n{exc}") from exc
        return backup

    def _missing_supplier_balances(self, conn) -> dict[int, int]:
        report = ReconciliationService(self.db_path).run(conn=conn)
        if any(issue.code != "CENTS_TYPE" or issue.entity_type != "suppliers" for issue in report.issues):
            return {}
        balances = get_missing_supplier_ledger_balances(conn)
        if balances.keys() != {issue.entity_id for issue in report.issues}:
            return {}
        return balances

    def preview_missing_supplier_balances(self) -> dict[int, int]:
        with closing(connect(self.db_path, read_only=True)) as conn:
            conn.execute("BEGIN")
            return self._missing_supplier_balances(conn)

    def apply_missing_supplier_balances(self, balances: dict[int, int]) -> BackupInfo:
        """Compatibility entry for the existing supplier-only initialization callback."""
        if not balances:
            raise ValidationError("没有可重算的供应商余额")
        with closing(connect(self.db_path, read_only=True)) as conn:
            conn.execute("BEGIN")
            verify_current_database(conn)
            if self._missing_supplier_balances(conn) != balances:
                raise DatabaseRestoreError("对账结果已变化，请重新启动并核对")
            report = ReconciliationService(self.db_path).run(conn=conn)
            changes = _derive(conn, report)
            if {item.entity_id: item.after["balance_cents"] for item in changes} != balances:
                raise DatabaseRestoreError("供应商证据不足，未执行修复")
            plan = HistoricalRepairPlan(report, changes, self.db_path, snapshot_digest(conn))
        return self.apply(plan, reason="启动时确认按应付账本重算缺失的供应商余额").backup

    def apply(self, plan: HistoricalRepairPlan, *, reason: str) -> HistoricalRepairResult:
        if not reason.strip() or not plan.repairable:
            raise ValidationError("需要已确认的修复项目及审计原因")
        if plan.path != self.db_path:
            raise DataConflictError("当前库与预览不一致，请重新核对")
        try:
            backup = self._create_verified_backup()
        except Exception as exc:
            raise DatabaseRestoreError(f"历史修复前安全备份失败。\n{exc}") from exc
        try:
            with closing(connect(backup.path, read_only=True)) as saved:
                saved.execute("BEGIN")
                verify_current_database(saved)
                if snapshot_digest(saved) != plan.digest:
                    raise DataConflictError("预览后数据已变化，请重新检查")
            with _allow_database_maintenance(self.db_path), transaction(self.db_path) as conn:
                checker = ReconciliationService(self.db_path)
                current = checker.run(conn=conn, require_current=True)
                if snapshot_digest(conn) != plan.digest:
                    raise DataConflictError("备份后数据已变化，请重新检查")
                changes = _derive(conn, current)
                if not changes or changes != plan.repairable:
                    raise DataConflictError("修复依据或项目已变化，请重新核对")
                for item in changes:
                    refresh_cache(conn, item)
                    audit(conn, item.entity_type, item.entity_id, "historical_repair",
                          before=item.before, after=item.after, reason=f"{reason}。{item.evidence}")
                    log_operation(conn, "历史异常修复", item.entity_type, item.entity_id, item.summary())
                remaining = checker.run(conn=conn)
                if not remaining.is_clean:
                    raise DataConflictError(remaining.format_text())
                try:
                    check_backup_file(backup.path, expected=backup.sha256)
                except Exception as exc:
                    raise DatabaseRestoreError(
                        f"备份复核失败，修复未提交。请保留候选文件 {backup.path}\n{exc}") from exc
        except DatabaseRestoreError:
            raise
        except Exception as exc:
            raise DatabaseRestoreError(f"修复未提交，业务数据未更改。\n{exc}", backup) from exc
        return HistoricalRepairResult(backup, changes, remaining)

    @staticmethod
    def export(plan: HistoricalRepairPlan, output_path) -> Path:
        output = Path(output_path)
        output.parent.mkdir(parents=True, exist_ok=True)
        with output.open("x", encoding="utf-8") as stream:
            stream.write(plan.format_text())
        return output
