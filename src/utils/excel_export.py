"""
Excel 导出模块：将报价记录导出为 .xlsx 格式
"""

import os
import re
from pathlib import Path
from uuid import uuid4
from datetime import datetime
from openpyxl import Workbook
from openpyxl.comments import Comment
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from src.utils.quote_profit import quote_profit, summarize_quotes
from src.utils.money import cents_to_decimal, whole_yuan, yuan_to_cents


def excel_yuan(cents):
    """Keep ordinary cells numeric. Avoid rounding a cent past 15 digits."""
    if type(cents) is not int:
        return "待核对"
    value = cents_to_decimal(cents)
    return f"{value:.2f}" if abs(cents) >= 10**15 else float(value)


def format_excel_amount(cell):
    """Apply whole-yuan display only to amount columns, leaving raw values intact."""
    value = cell.value
    if isinstance(value, (int, float)):
        # A negative fraction below half a yuan must not render as -0.
        cell.number_format = "#,##0;#,##0;0" if -0.5 < value < 0 else "#,##0"
    elif isinstance(value, str) and re.fullmatch(r"-?\d+\.\d{2}", value):
        # The fourth section formats text. Preserve all digits in the formula bar.
        rounded = whole_yuan(yuan_to_cents(value, strict=True))
        cell.number_format = f'#,##0;-#,##0;0;"{rounded:,}"'


def format_amount_columns(sheet, columns, start=2):
    for row in sheet.iter_rows(min_row=start):
        for column in columns:
            format_excel_amount(row[column - 1])


def _pending_receipt(status, net, received, sales):
    if status in ("待确认", "已报价", "已取消", "已全退"):
        return "不适用"
    if (status not in ("已出库", "已收款") or type(net) is not int or type(received) is not int
            or sales != net or not 0 <= received <= net):
        return "待核对"
    if not net:
        return "不适用"
    return excel_yuan(net - received) if net > received else "已结清"


def save_workbook_atomically(workbook, output_path):
    for sheet in workbook:
        sheet["A1"].comment = Comment(
            "金额显示到整元，按原值合计。分值超过 15 位时原值存为文本，Excel 求和会忽略这些文本金额。", "StockMate")
    target = Path(output_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".{target.stem}.{uuid4().hex}{target.suffix}")
    try:
        workbook.save(temporary)
        os.replace(temporary, target)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise
    return str(target)


def export_customer_statement(records, party, current, period, output_path=None):
    """Build a separate workbook from customer-facing fields only."""
    if output_path is None:
        safe_name = re.sub(r'[\\/:*?"<>|]', "_", party)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        output_path = Path.home() / "Desktop" / f"客户对账单_{safe_name}_{stamp}.xlsx"

    book = Workbook()
    sheet = book.active
    sheet.title = "客户对账单"
    headers = ["报价单号", "报价日期", "机型", "CPU", "原出库", "已退", "净数量",
               "销售单价", "订单净额", "已分配", "订单未结"]
    for i, text in enumerate((f"客户对账单　{party}", period, f"全部订单往来（不受日期筛选限制）　{current}"), 1):
        sheet.merge_cells(start_row=i, start_column=1, end_row=i, end_column=len(headers))
        cell = sheet.cell(i, 1, text)
        cell.font = Font(size=15 if i == 1 else 10, bold=i == 1, color="173B59")
        sheet.row_dimensions[i].height = 28 if i == 1 else 21
    sheet.append(headers)
    sold = returned = total = received = 0
    for item in records:
        if item["status"] not in ("已出库", "已收款", "已全退"):
            continue
        count, back = item["quote_quantity"], item["returned_quantity"]
        net, paid = item["net_total_cents"], item["received_amount_cents"]
        if not (0 <= back <= count and 0 <= paid <= net and net == item["actual_sales_cents"]):
            raise ValueError(f"报价 #{item['id']} 的销售或分配待核对，未生成客户对账单。")
        sheet.append([str(item["id"]), item["quote_date"], item["series"], item["cpu"],
                      count, back, count - back, excel_yuan(item["quote_price_cents"]),
                      excel_yuan(net), excel_yuan(paid), excel_yuan(net - paid)])
        sold += count
        returned += back
        total += net
        received += paid
    sheet.append(["出库合计", None, None, None, sold, returned, sold - returned, None,
                  excel_yuan(total), excel_yuan(received), excel_yuan(total - received)])
    for cell in sheet[4]:
        cell.fill = PatternFill("solid", fgColor="245574")
        cell.font = Font(bold=True, color="FFFFFF")
    for cell in sheet[sheet.max_row]:
        cell.fill = PatternFill("solid", fgColor="E4F1F1")
        cell.font = Font(bold=True, color="173B59")
    for col, width in zip("ABCDEFGHIJK", (14, 15, 25, 16, 10, 9, 10, 24, 24, 24, 24)):
        sheet.column_dimensions[col].width = width
    for row in sheet.iter_rows(min_row=5):
        # Treat model descriptions as literal text even if they start with '='.
        for cell in row[:4]:
            if isinstance(cell.value, str):
                cell.data_type = "s"
        for cell in row[7:]:
            format_excel_amount(cell)
    sheet.freeze_panes = "C5"
    return save_workbook_atomically(book, output_path)


def export_quotes_to_excel(quotes, output_path=None):
    """
    将报价记录导出为 Excel 文件。
    
    quotes: list of dict, 包含字段:
        quote_date, customer_name, series, cpu, ram, storage, gpu,
        purchase_price, quote_price, remark, paid
    
    output_path: 输出路径，默认桌面
    """
    if not output_path:
        desktop = os.path.join(os.path.expanduser("~"), "Desktop")
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        output_path = os.path.join(desktop, f"报价记录_{timestamp}.xlsx")

    wb = Workbook()
    ws = wb.active
    ws.title = "报价记录"

    # 表头
    headers = ["日期", "客户", "机型系列", "CPU", "内存", "硬盘", "显卡",
               "上游", "报价批次进价", "数量", "对外报价", "净金额", "毛利", "状态",
               "已收款", "待收款", "SN", "备注", "是否打款", "毛利口径"]
    
    header_font = Font(bold=True, size=11, color="FFFFFF")
    header_fill = PatternFill(start_color="4472C4", end_color="4472C4", fill_type="solid")
    header_alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    thin_border = Border(
        left=Side(style="thin"),
        right=Side(style="thin"),
        top=Side(style="thin"),
        bottom=Side(style="thin"),
    )

    for col_idx, header in enumerate(headers, 1):
        cell = ws.cell(row=1, column=col_idx, value=header)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = header_alignment
        cell.border = thin_border

    # 数据
    data_font = Font(size=10)
    data_alignment = Alignment(vertical="center")
    profit_font_good = Font(size=10, color="008000", bold=True)
    profit_font_bad = Font(size=10, color="D32F2F", bold=True)
    alt_fill = PatternFill(start_color="D9E2F3", end_color="D9E2F3", fill_type="solid")


    for row_idx, q in enumerate(quotes, 2):
        purchase_price = q.get("purchase_price_cents")
        quote_price = q.get("quote_price_cents")
        quantity = q.get("quote_quantity", 1)
        net_total = q.get("net_total_cents")
        if "net_total_cents" not in q and type(quote_price) is int and type(quantity) is int:
            net_total = quote_price * quantity
        basis, profit = quote_profit(q)
        received = q.get("received_amount_cents", 0)
        status_val = q.get("status", "待确认")

        row_data = [
            q.get("quote_date", ""),
            q.get("customer_name", ""),
            q.get("series", ""),
            q.get("cpu", ""),
            q.get("ram", ""),
            q.get("storage", ""),
            q.get("gpu", ""),
            q.get("supplier_name", "") or "",
            excel_yuan(purchase_price),
            quantity,
            excel_yuan(quote_price),
            excel_yuan(net_total),
            excel_yuan(profit) if profit is not None else None,
            status_val,
            excel_yuan(received),
            _pending_receipt(status_val, net_total, received, q.get("actual_sales_cents")),
            q.get("sn_list", "") or "",
            q.get("remark", ""),
            q.get("paid", "否"),
            basis,
        ]

        for col_idx, val in enumerate(row_data, 1):
            cell = ws.cell(row=row_idx, column=col_idx, value=val)
            cell.font = data_font
            cell.alignment = data_alignment
            cell.border = thin_border
            if row_idx % 2 == 0:
                cell.fill = alt_fill

        # 毛利列特殊着色
        profit_cell = ws.cell(row=row_idx, column=13)
        if profit is not None and profit > 0:
            profit_cell.font = profit_font_good
        elif profit is not None and profit < 0:
            profit_cell.font = profit_font_bad

        # 状态列着色
        status_cell = ws.cell(row=row_idx, column=14)
        status_colors = {
            "待确认": "9E9E9E", "已报价": "1976D2", "已出库": "F57C00",
            "已收款": "388E3C", "已全退": "7B1FA2", "已取消": "BDBDBD",
        }
        if status_val in status_colors:
            status_cell.fill = PatternFill(start_color=status_colors[status_val], end_color=status_colors[status_val], fill_type="solid")
            status_cell.font = Font(size=10, color="FFFFFF", bold=True)

    # 汇总行
    summary_row = len(quotes) + 2
    totals = summarize_quotes(quotes)
    ws.cell(summary_row, 8, "实际合计")
    ws.cell(summary_row, 9, excel_yuan(totals["cost"]))
    ws.cell(summary_row, 12, excel_yuan(totals["sales"]))
    ws.cell(summary_row, 13, excel_yuan(totals["actual"]))
    ws.cell(summary_row + 1, 8, "预计合计")
    ws.cell(summary_row + 1, 13, excel_yuan(totals["estimated"]))
    ws.cell(summary_row + 2, 8, "待核对笔数")
    ws.cell(summary_row + 2, 10, totals["pending_count"])

    amount_columns = (9, 11, 12, 13, 15, 16)
    format_amount_columns(ws, amount_columns)
    # 列宽
    col_widths = [12, 12, 16, 14, 8, 8, 10, 10, 10, 8, 10, 10, 10, 10, 10, 10, 15, 20, 10, 12]
    for i, w in enumerate(col_widths, 1):
        if i in amount_columns:
            w = 24
        ws.column_dimensions[chr(64 + i)].width = w

    # 冻结首行
    ws.freeze_panes = "A2"

    return save_workbook_atomically(wb, output_path)


def export_finance_to_excel(
    output_path,
    *,
    date_from: str,
    date_to: str,
    db_path=None,
):
    """Export the operating ledger, counterparties, profit, and audit summary."""
    from src.models.finance_queries import finance_export_snapshot

    data = finance_export_snapshot(date_from, date_to, db_path)
    wb = Workbook()
    wb.remove(wb.active)
    header_fill = PatternFill(
        start_color="4472C4", end_color="4472C4", fill_type="solid"
    )
    header_font = Font(color="FFFFFF", bold=True)

    def sheet(name, headers, rows):
        ws = wb.create_sheet(name)
        ws.append(headers)
        for cell in ws[1]:
            cell.fill = header_fill
            cell.font = header_font
        for row in rows:
            ws.append(row)
        ws.freeze_panes = "A2"
        for column in ws.columns:
            width = min(
                max(len(str(cell.value or "")) for cell in column) + 2,
                36,
            )
            if column[0].value.endswith("（元）") or (name == "利润明细" and column[0].column > 1):
                for cell in column[1:]:
                    format_excel_amount(cell)
                width = max(width, 24)
            ws.column_dimensions[column[0].column_letter].width = width
        return ws

    dashboard = data["dashboard"]
    sheet(
        "经营总览",
        ["指标", "金额（元）"],
        [
            *([["原资金账户合计", excel_yuan(dashboard["funds_cents"])]] if data["accounts"] else []),
            ["客户应收", excel_yuan(dashboard["receivable_cents"])],
            ["客户预收", excel_yuan(dashboard["customer_advance_cents"])],
            ["供应商应付", excel_yuan(dashboard["payable_cents"])],
            ["供应商预付", excel_yuan(dashboard["supplier_advance_cents"])],
            ["销售额", excel_yuan(dashboard["sales_cents"])],
            ["商品成本", excel_yuan(dashboard["cogs_cents"])],
            ["毛利润", excel_yuan(dashboard["gross_profit_cents"])],
            ["费用", excel_yuan(dashboard["expense_cents"])],
            ["净利润", excel_yuan(dashboard["net_profit_cents"])],
            ["期间净收支", excel_yuan(dashboard["cash_change_cents"])],
        ],
    )
    if data["accounts"]:
        sheet(
            "资金账户",
            ["账户", "余额（元）", "状态"],
            [
                [
                    row["name"],
                    excel_yuan(row["balance_cents"]),
                    "正常" if row["is_active"] else "已停用",
                ]
                for row in data["accounts"]
            ],
        )
    sheet(
        "账户流水",
        ["日期", "账户", "类型", "关联对象", "收入（元）", "支出（元）", "状态", "备注/原因"],
        [
            [
                row["entry_date"],
                row["account_name"],
                row["event_type"],
                row.get("customer_name") or row.get("supplier_name") or "",
                excel_yuan(row["debit_cents"]),
                excel_yuan(row["credit_cents"]),
                row["status"],
                row.get("reason") or row.get("remark") or "",
            ]
            for row in data["transactions"]
        ],
    )
    entries = data["entries"]
    sheet(
        "日常收支",
        ["日期", "类型", "来源", "客户", "供应商", "资金变化（元）", "状态", "备注", "原因"],
        [
            [
                row["entry_date"],
                row["event_type"],
                f"{row['source_type']}#{row.get('source_id') or ''}",
                row.get("customer_name") or "",
                row.get("supplier_name") or "",
                excel_yuan(row["cash_change_cents"]),
                row["status"],
                row.get("remark") or "",
                row.get("reason") or "",
            ]
            for row in entries
            if row["event_type"] in ("manual_income", "manual_expense")
        ],
    )
    sheet(
        "审计摘要",
        ["账本ID", "日期", "业务类型", "业务来源", "借贷总额（元）", "状态", "原因", "备注"],
        [
            [
                row["id"],
                row["entry_date"],
                row["event_type"],
                f"{row['source_type']}#{row.get('source_id') or ''}",
                excel_yuan(row["debit_total_cents"]),
                row["status"],
                row.get("reason") or "",
                row.get("remark") or "",
            ]
            for row in entries
        ],
    )
    for kind, name in (("customer", "客户往来"), ("supplier", "供应商往来")):
        sheet(
            name,
            ["对象", "主体 ID", "未结金额（元）", "可用预收 / 预付（元）", "净往来（元）", "性质", "未结项目", "最早未结日", "微信", "电话"],
            [
                [
                    row["name"],
                    row["id"], excel_yuan(row["open_cents"]),
                    excel_yuan(row["advance_cents"]), excel_yuan(row["balance_cents"]),
                    row["status"],
                    row.get("open_item_count") or 0,
                    row.get("oldest_open_date") or "",
                    row.get("wechat") or "",
                    row.get("phone") or "",
                ]
                for row in data[kind]
            ],
        )
    sheet(
        "利润明细",
        ["报价", "销售额", "成本", "毛利润", "费用", "其他收入", "净利润"],
        [
            [
                row["label"],
                excel_yuan(row["sales_cents"]),
                excel_yuan(row["cogs_cents"]),
                excel_yuan(row["sales_cents"] - row["cogs_cents"]),
                excel_yuan(row["expense_cents"]),
                excel_yuan(row["other_income_cents"]),
                excel_yuan(row["sales_cents"] - row["cogs_cents"]
                            - row["expense_cents"] + row["other_income_cents"]),
            ]
            for row in data["profit"]
        ],
    )
    return save_workbook_atomically(wb, output_path)
