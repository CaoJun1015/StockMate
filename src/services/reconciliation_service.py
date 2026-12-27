"""Automatic inventory and ledger reconciliation."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from src.models.queries import collect_reconciliation_snapshots
from src.utils.money import format_yuan


@dataclass(frozen=True)
class ReconciliationIssue:
    code: str
    message: str
    entity_type: str | None = None
    entity_id: int | None = None
    difference_cents: int | None = None
    evidence: str = ""
    recommendation: str = ""


@dataclass(frozen=True)
class ReconciliationReport:
    checked_at: str
    issues: tuple[ReconciliationIssue, ...] = ()
    metrics: dict[str, object] = field(default_factory=dict)
    zero_prices: tuple[str, ...] = ()
    notices: tuple[str, ...] = ()

    @property
    def is_clean(self) -> bool:
        return not self.issues

    def format_text(self) -> str:
        counts = self.metrics.get("table_counts", {})
        count_text = "、".join(f"{name} {value}" for name, value in counts.items())
        lines = [
            f"检查时间：{self.checked_at}",
            f"基础记录：{count_text}",
            (
                "历史库存差异："
                f"{self.metrics.get('historical_stock_batches', 0)} 个批次 / "
                f"{self.metrics.get('historical_stock_units', 0)} 台"
                "（仅记录，不视为故障）"
            ),
        ]
        if self.notices:
            lines.append(f"需人工核实或关注 {len(self.notices)} 项，不自动更改历史。")
            lines.extend(self.notices)
        if self.is_clean and self.notices:
            lines.append("结果：未发现阻断项，以上提示仍需核实。")
        elif self.is_clean:
            lines.append("结果：库存、账务、外键和金额一致性检查全部通过。")
        else:
            lines.append(f"结果：发现 {len(self.issues)} 个需要处理的问题：")
            for index, issue in enumerate(self.issues, 1):
                detail = f"{index}. [{issue.code}] {issue.message}"
                if issue.difference_cents is not None:
                    detail += f"；差异 {issue.difference_cents} 分"
                if issue.evidence:
                    detail += f"；证据：{issue.evidence}"
                if issue.recommendation:
                    detail += f"；建议：{issue.recommendation}"
                lines.append(detail)
        if self.zero_prices:
            lines.append(f"零报价或零成本共 {len(self.zero_prices)} 条，请核对是否符合原单。未自动改价。")
            lines.extend(self.zero_prices)
        return "\n".join(lines)


class ReconciliationService:
    def __init__(self, db_path=None):
        self.db_path = db_path

    def run(self, *, conn=None, require_current=False) -> ReconciliationReport:
        snapshot, finance = collect_reconciliation_snapshots(
            self.db_path, conn=conn, require_current=require_current)
        issues: list[ReconciliationIssue] = []
        price_issues, zero_prices, notices = snapshot["prices"]
        posting_issues, posting_notes = snapshot["postings"]
        notices.extend(posting_notes)
        for code, table, number, message in posting_issues:
            issues.append(ReconciliationIssue(code, message, table, number,
                recommendation="请比对收付原单、出库分配、退款凭证和可信备份，不要直接改账"))
        for code, table, number, message in price_issues:
            issues.append(ReconciliationIssue(code, message, table, number,
                recommendation="核对历史备份、原单和最近一次价格变更记录，不要直接改价"))

        for result in snapshot["integrity"]:
            if result != "ok":
                issues.append(
                    ReconciliationIssue(
                        "SQLITE_INTEGRITY",
                        f"SQLite 完整性检查失败：{result}",
                    )
                )
        for row in snapshot["foreign_keys"]:
            issues.append(
                ReconciliationIssue(
                    "FOREIGN_KEY",
                    f"外键失联：表 {row['table']}，行 {row['rowid']}，父表 {row['parent']}",
                    row["table"],
                    row["rowid"],
                )
            )
        for row in snapshot["inventory"]:
            issues.append(
                ReconciliationIssue(
                    "INVENTORY_BALANCE",
                    (
                        f"批次 {row['id']} 库存不守恒：缓存剩余 {row['remaining']}，"
                        f"流水余额 {row['movement_balance']}"
                    ),
                    "batches",
                    row["id"],
                )
            )
        for row in snapshot["quote_allocations"]:
            received, allocated = row["received_amount_cents"], row["allocated_cents"]
            amounts_valid = type(received) is int and type(allocated) is int
            detail = (f"显示已收 {format_yuan(received, decimals=2)}，分配记录合计 "
                      f"{format_yuan(allocated, decimals=2)}，相差 {format_yuan(abs(received-allocated), decimals=2)}"
                      if amounts_valid else "已收或分配金额格式异常")
            issues.append(
                ReconciliationIssue(
                    "QUOTE_ALLOCATION",
                    f"报价 #{row['id']} {detail}",
                    "quotes",
                    row["id"],
                    received - allocated if amounts_valid else None,
                    recommendation="请先核对原收款及退款记录，勿补录收款或退款来抵消差异",
                )
            )
        for row in snapshot["payment_allocations"]:
            issues.append(
                ReconciliationIssue(
                    "PAYMENT_ALLOCATION",
                    (
                        f"收款 {row['id']} 应分配 {row['expected_cents']} 分，"
                        f"实际分配 {row['allocated_cents']} 分"
                    ),
                    "payments",
                    row["id"],
                )
            )
        for row in snapshot["supplier_balances"]:
            issues.append(
                ReconciliationIssue(
                    "SUPPLIER_BALANCE",
                    (
                        f"上游 {row['id']}（{row['name']}）余额 {row['balance_cents']} 分，"
                        f"按采购与付款重算应为 {row['expected_cents']} 分"
                    ),
                    "suppliers",
                    row["id"],
                )
            )
        for row in snapshot["amounts"]:
            issues.append(
                ReconciliationIssue(
                    "CENTS_TYPE",
                    f"{row['entity_type']}#{row['id']} 的 {row['field']} 不是有效整数分",
                    row["entity_type"],
                    row["id"],
                )
            )
        for row in snapshot["receivables"]:
            issues.append(
                ReconciliationIssue(
                    "RECEIVABLE_RANGE",
                    f"报价 {row['id']} 净应收 {row['net_cents']} 分，"
                    f"已收 {row['received_amount_cents']} 分",
                    "quotes",
                    row["id"],
                    row["received_amount_cents"] - row["net_cents"],
                    f"原额 {row['total_cents']} 分，退货 {row['returned_cents']} 分",
                    "核对退货、收款分配和订单结清状态",
                )
            )
        for row in snapshot["net_allocations"]:
            issues.append(
                ReconciliationIssue(
                    "QUOTE_NET_ALLOCATION",
                    f"报价 {row['id']} 的收款分配超过净应收上限",
                    "quotes",
                    row["id"],
                    row["allocated_cents"] - row["net_cents"],
                    f"原额 {row['total_cents']} 分，退货 {row['returned_cents']} 分，"
                    f"分配 {row['allocated_cents']} 分",
                    "核对退货释放的收款来源，再按净应收重建分配",
                )
            )
        for row in snapshot["business_requests"]:
            issues.append(ReconciliationIssue(
                "BUSINESS_REQUEST", f"请求记录 #{row['id']} 与原业务记录不一致",
                "business_requests", row["id"],
            ))
        for row in snapshot["payment_owners"]:
            issues.append(
                ReconciliationIssue(
                    "PAYMENT_OWNER",
                    f"流水 {row['id']} 类型或关联对象无效",
                    "payments",
                    row["id"],
                )
            )

        subledger_matches_batches = (
            finance["movement_inventory_cents"]
            == finance["inventory"]["business_cents"]
        )
        if not finance["enabled"]:
            for key in (
                "unbalanced_entries",
                "customer_balances",
                "supplier_balances",
                "shipment_snapshots",
                "sales_returns",
                "customer_allocations",
                "supplier_allocations",
                "refund_sources",
                "invalid_refund_sources",
                "shipment_allocations",
                "inventory_movements",
                "inventory_sns",
                "sn_ownership",
                "quote_statuses",
            ):
                finance[key] = []
            finance["inventory"] = {"business_cents": 0, "ledger_cents": 0}
        for row in finance["unbalanced_entries"]:
            issues.append(
                ReconciliationIssue(
                    "LEDGER_UNBALANCED",
                    f"账本#{row['id']}借方与贷方不平衡",
                    "ledger_entries",
                    row["id"],
                )
            )
        for row in finance["customer_balances"]:
            issues.append(
                ReconciliationIssue(
                    "CUSTOMER_LEDGER",
                    f"客户#{row['id']}业务余额与账本余额不一致",
                    "customers",
                    row["id"],
                )
            )
        for row in finance["supplier_balances"]:
            issues.append(
                ReconciliationIssue(
                    "SUPPLIER_LEDGER",
                    f"供应商#{row['id']}业务余额与账本余额不一致",
                    "suppliers",
                    row["id"],
                )
            )
        inventory = finance["inventory"]
        if inventory["business_cents"] != inventory["ledger_cents"]:
            issues.append(
                ReconciliationIssue(
                    "INVENTORY_LEDGER",
                    "库存业务金额与账本库存金额不一致",
                )
            )
        for row in finance["refund_sources"]:
            entity = "sales_returns" if row["owner_type"] == "customer" else "purchase_returns"
            issues.append(
                ReconciliationIssue(
                    "REFUND_SOURCE",
                    (
                        f"{row['owner_type']}#{row['owner_id']} 的退货#{row['id']}"
                        f"现金退款 {row['cash_refund_cents']} 分，"
                        f"仅能解释 {row['attributed_cents']} 分"
                    ),
                    entity,
                    row["id"],
                    row["cash_refund_cents"] - row["attributed_cents"],
                    f"退款来源已归因 {row['attributed_cents']} 分",
                    "补充原付款来源后再允许自动抵扣",
                )
            )
        for row in finance["invalid_refund_sources"]:
            document = (
                f"销售退货#{row['sales_return_id']}" if row["sales_return_id"] is not None
                else f"采购退货#{row['purchase_return_id']}"
            )
            if row["reversal_id"] is not None:
                code = "REFUND_SOURCE_VOIDED"
                reason = f"已被流水#{row['reversal_id']} 冲销"
            elif row["entry_kind"] != "payment":
                code = "REFUND_SOURCE_INVALID"
                reason = "不是原收付款记录"
            else:
                code = "REFUND_SOURCE_OWNER"
                reason = "与退货的收付款方向或往来主体不符"
            issues.append(ReconciliationIssue(
                code,
                f"{document} 的现金退款来源无效，流水#{row['payment_id']} {reason}",
                "payment_refund_allocations",
                row["id"],
                row["amount_cents"],
                f"退款分配#{row['id']} 引用流水#{row['payment_id']}，金额 {row['amount_cents']} 分",
                "请人工核对原收付款、冲销凭证和退货单，保留原始记录",
            ))
        for rows, code, label in (
            (finance["customer_allocations"], "CUSTOMER_PAYMENT_NET", "客户收款"),
            (finance["supplier_allocations"], "SUPPLIER_PAYMENT_NET", "供应商付款"),
        ):
            for row in rows:
                limit = (
                    -row["amount_cents"]
                    if row["entry_kind"] == "reversal"
                    else row["amount_cents"] - row["refunded_cents"]
                )
                issues.append(
                    ReconciliationIssue(
                        code,
                        f"{label}#{row['id']} 的可分配净额不足",
                        "payments",
                        row["id"],
                        row["allocated_cents"] - limit,
                        f"付款 {row['amount_cents']} 分，退款 {row['refunded_cents']} 分，"
                        f"实际分配 {row['allocated_cents']} 分",
                        "核对退款来源和付款分配，避免已退款金额再次抵扣",
                    )
                )
        for row in finance["quote_statuses"]:
            issues.append(
                ReconciliationIssue(
                    "QUOTE_STATUS",
                    f"报价#{row['id']} 状态“{row['status']}”缺少对应业务事实",
                    "quotes",
                    row["id"],
                    None,
                    f"出库快照={row['shipment_snapshot_id'] or '无'}，"
                    f"出库账本={'有' if row['shipment_ledger'] else '无'}，"
                    f"已收 {row['received_amount_cents']} / 净应收 {row['net_cents']} 分",
                    "通过出库、收款或退货事务更正；迁移历史请先人工核对证据",
                )
            )
        for row in finance["sn_ownership"]:
            issues.append(
                ReconciliationIssue(
                    "RETURN_SN_OWNERSHIP",
                    f"销售退货#{row['sales_return_id']} 的回库SN无法确认原出库归属",
                    "sales_return_allocations",
                    row["id"],
                    row["difference"],
                    f"原出库分配#{row['shipment_allocation_id']} SN={row['shipment_sn_list']}，"
                    f"退货SN={row['return_sn_list'] or '未知'}",
                    "核对实物SN；确认前不要把该设备作为可售SN处理",
                )
            )
        if not subledger_matches_batches:
            issues.append(
                ReconciliationIssue(
                    "INVENTORY_SUBLEDGER",
                    "库存流水成本余额与批次库存金额不一致",
                )
            )
        for key, code, entity in (
            ("shipment_snapshots", "SHIPMENT_SNAPSHOT", "quotes"),
            ("sales_returns", "RETURN_QUANTITY", "quotes"),
            ("shipment_allocations", "SHIPMENT_ALLOCATION", "shipment_snapshots"),
            ("inventory_movements", "INVENTORY_MOVEMENT", "batches"),
            ("inventory_sns", "INVENTORY_SN", "shipment_allocations"),
        ):
            for row in finance[key]:
                entity_id = row.get("id", row.get("quote_id"))
                issues.append(
                    ReconciliationIssue(
                        code,
                        f"{entity}#{entity_id}账务关系不守恒",
                        entity,
                        entity_id,
                    )
                )

        return ReconciliationReport(
            checked_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            issues=tuple(issues),
            zero_prices=zero_prices, notices=tuple(notices),
            metrics={
                "table_counts": snapshot["table_counts"],
                "historical_stock_batches": snapshot["historical_stock_batches"],
                "historical_stock_units": snapshot["historical_stock_units"],
            },
        )
