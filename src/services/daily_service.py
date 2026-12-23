"""Daily reconciliation view, independent of the capped audit list."""
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import datetime

from src.models.daily_queries import daily_entries


def _amount(row):
    kind = row["event_type"].removesuffix("_reversal")
    if kind == "sales_shipment":
        return row["sales"]
    if kind == "sales_return":
        return -row["sales"]
    if kind == "purchase_return":
        return row["purchase_return_amount"]
    if kind == "opening_payable":
        return row["payable"]
    if kind in ("opening_funds", "account_opening", "funds_adjustment"):
        return -row["cash"] if row["reversal_of_id"] else row["cash"]
    if kind in ("customer_receipt", "supplier_payment", "manual_income", "manual_expense"):
        return abs(row["cash"])
    if kind in ("inventory_receipt", "opening_inventory", "opening_receivable", "account_transfer"):
        return row["debit"]
    return None


@dataclass(frozen=True)
class DailyReport:
    day: str
    by_recorded: bool
    zone: str
    enabled_at: str | None
    unknown_count: int
    records: tuple
    readonly: bool
    kind: str = ""
    party: str = ""
    end: str = ""
    keyword: str = ""

    @property
    def period(self):
        return f"{self.day} 至 {self.end}" if self.end and self.day != self.end else self.day

    @property
    def basis(self):
        return "凭证录入时间" if self.by_recorded else "业务日期"

    @property
    def can_summarize(self):
        return (not self.readonly and bool(self.enabled_at)
                and (self.by_recorded or (self.end or self.day) >= self.enabled_at))

    @property
    def note(self):
        if self.readonly:
            return "只读保护 · 仅可查原始凭证，汇总和导出已暂停"
        if not self.can_summarize:
            return "财务启用前，无完整账本"
        if self.by_recorded:
            return "仅按录入时间核对，经营报表以业务日期为准"
        if self.day <= self.enabled_at:
            return f"财务启用起点 {self.enabled_at}"
        return ""

    def filter(self, kind="", party=""):
        return replace(self, kind=kind, party=party, records=tuple(
            r for r in self.records if (not kind or r["kind"] == kind) and (not party or party in r["parties"])
        ))

    @property
    def breakdown(self):
        if not self.can_summarize:
            return {}
        groups = defaultdict(lambda: dict(count=0, positive=0, reversed=0, net=0, refund=0, restocked=0))
        for row in self.records:
            group = groups[row["kind"]]
            group["count"] += 1
            if row["amount"] is None:
                group.update(positive=None, reversed=None, net=None)
            elif group["net"] is not None:
                group["reversed" if row["reversal_of_id"] else "positive"] += row["amount"]
                group["net"] = group["positive"] - group["reversed"]
            group["refund"] += row["refund"]
            group["restocked"] += row["restocked"] or 0
        return dict(groups)

    @property
    def totals(self):
        if not self.can_summarize:
            return {}
        sales = sum(row["sales"] for row in self.records)
        return {"净销售": sales, "毛利": sales - sum(row["cost"] for row in self.records),
                "客户净收款": sum(row["cash"] for row in self.records
                                 if row["kind"] in ("customer_receipt", "sales_return"))}


def load_day(db_path, day, *, by_recorded=False, readonly=False):
    return load_range(db_path, day, day, by_recorded=by_recorded, readonly=readonly)


def load_range(db_path, day, end, *, by_recorded=False, readonly=False):
    enabled, unknown, rows = daily_entries(db_path, day, by_recorded, end=end)
    if enabled and not by_recorded and day < enabled <= end:
        rows = [row for row in rows if row["entry_date"] >= enabled]
    for row in rows:
        row["kind"] = row["event_type"].removesuffix("_reversal")
        row["amount"] = None if readonly else _amount(row)
        row["refund"] = (abs(row["cash"]) if not readonly and row["kind"] in
                         ("sales_return", "purchase_return") else 0)
    zone = datetime.fromisoformat(day).astimezone().strftime("%Z UTC%z")
    return DailyReport(day, by_recorded, zone, enabled, unknown, tuple(rows), readonly, end=end)
