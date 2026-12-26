"""通过只读工具取数。Excel 和 CSV 共用同一份明细，仅导出业务字段。"""
from __future__ import annotations

import csv
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from io import BytesIO, StringIO
from zipfile import ZIP_DEFLATED, ZipFile

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from backend.presenter import RULE_LABEL
from backend.tools import gateway

XLSX_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
DATED = {"bills", "anomalies", "transfers"}
PERCENTAGES = {"支出占比", "业绩比较基准"}
CARD_STATUS = {"active": "正常", "frozen": "已冻结", "lost": "已挂失"}


@dataclass
class Table:
    title: str
    columns: tuple[str, ...]
    rows: list[tuple]
    summary: str = ""


def _cycle(value: str | None) -> str:
    kind, _, n = (value or "").partition(":")
    if kind == "monthly":
        return f"每月{n}日"
    if kind == "weekly":
        return "每周" + "一二三四五六日"[int(n)]
    return {"daily": "每天", "once": "单次"}.get(kind, "")


def _bills(items: list[dict]) -> Table:
    rows = []
    totals, counts = Counter(), Counter()
    for item in items:
        direction = "支出" if item["direction"] == "out" else "收入"
        if item["direction"] == "in" and item["sub_category"] == "退款":
            direction = "退款"
        amount = Decimal(item["amount"])
        totals[direction] += amount
        counts[direction] += 1
        rows.append((datetime.fromisoformat(item["ts"]), item["merchant"], direction, amount,
                     item["category"], item["sub_category"], item["city"], item["note"]))
    summary = "    ·    ".join(f"{key} {counts[key]} 笔  {totals[key]:,.2f} 元"
                              for key in ("支出", "收入", "退款") if counts[key])
    return Table("收支账单", ("交易时间", "交易对方", "收支类型", "金额（元）", "分类", "子分类", "城市", "备注"),
                 rows, summary)


def _categories(bills: Table) -> Table:
    # 直接使用本次下载的明细，避免两次取数之间有新交易，导致合计和明细对不上。
    amounts, counts = Counter(), Counter()
    for _, _, direction, amount, category, *_ in bills.rows:
        if direction == "支出":
            amounts[category] += amount
            counts[category] += 1
    total = sum(amounts.values(), Decimal("0"))
    rows = [(key, counts[key], amount, amount / total if total else None)
            for key, amount in amounts.most_common()]
    return Table("支出分类", ("分类", "支出笔数", "支出金额（元）", "支出占比"), rows)


def _anomalies(items: list[dict]) -> Table:
    return Table("异常交易", ("交易时间", "交易对方", "金额（元）", "分类", "异常类型", "判定原因"), [
        (datetime.fromisoformat(t["ts"]), t["merchant"], Decimal(t["amount"]), t["category"],
         RULE_LABEL.get(t["rule"], t["rule"]), t["reason"]) for t in items])


def _transfers(items: list[dict]) -> Table:
    rows = []
    for t in items:
        scheduled = t["kind"] == "scheduled"
        rows.append((datetime.fromisoformat(t["created_at"]), ("SC" if scheduled else "TX") + str(t["id"]),
                     t["payee_name"], Decimal(t["amount"]), "定时" if scheduled else "即时",
                     {"done": "已完成", "pending": "待执行"}.get(t["status"], t["status"]),
                     datetime.fromisoformat(t["first_run_at"]) if t["first_run_at"] else None,
                     _cycle(t["recurrence"]), t["memo"]))
    return Table("转账记录", ("创建时间", "凭据", "收款人", "金额（元）", "转账类型", "状态", "首次执行", "周期", "备注"), rows)


def _subscriptions(items: list[dict]) -> Table:
    return Table("自动续费", ("服务商", "扣款金额（元）", "周期", "年化成本（元）", "首次扣款", "最近扣款", "备注"), [
        (t["merchant"], Decimal(t["amount"]), t["cycle"], Decimal(t["annual_cost"]),
         date.fromisoformat(t["first_charge"]), datetime.fromisoformat(t["last_charge"]), t["note"])
        for t in items])


def _accounts(items: list[dict]) -> Table:
    return Table("账户余额", ("账户类型", "账户尾号", "余额（元）"), [
        (t["kind"], t["last4"], Decimal(t["balance"])) for t in items])


def _cards(items: list[dict]) -> Table:
    return Table("银行卡清单", ("卡种", "卡片尾号", "日交易限额（元）", "状态"), [
        (t["brand"], t["last4"], Decimal(t["daily_limit"]), CARD_STATUS.get(t["status"], t["status"]))
        for t in items])


def _holdings(items: list[dict]) -> Table:
    return Table("理财持仓", ("产品代码", "产品名称", "持有金额（元）", "业绩比较基准", "申购时间"), [
        (t["product_id"], t["name"], Decimal(t["amount"]), Decimal(t["annual_rate"]) / 100,
         datetime.fromisoformat(t["ts"])) for t in items if Decimal(t["amount"]) > 0])


REPORTS = {
    "bills": ("bill.transactions", "transactions", _bills),
    "anomalies": ("bill.anomalies", "anomalies", _anomalies),
    "transfers": ("transfer.list", "transfers", _transfers),
    "subscriptions": ("sub.list", "items", _subscriptions),
    "accounts": ("account.list", "accounts", _accounts),
    "cards": ("card.list", "cards", _cards),
    "holdings": ("wealth.holdings", "holdings", _holdings),
}


def read_tables(dataset: str, period: dict, principal, trace: str) -> dict[str, Table]:
    tables = {}
    for name in REPORTS if dataset == "all" else [dataset]:
        tool, key, build = REPORTS[name]
        args = dict(period) if name in DATED else {}
        if name in ("bills", "transfers"):
            args["limit"] = -1  # 模拟银行使用 SQLite 的无限制查询，跳过列表的默认条数。
        result = gateway.call(tool, args, trace_id=trace, principal=principal)
        tables[name] = build(result[key])
    return tables


def _csv_value(label, value):
    if label in PERCENTAGES:
        return f"{value:.2%}"
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


def csv_bytes(table: Table) -> bytes:
    buf = StringIO(newline="")
    writer = csv.writer(buf)
    writer.writerow(table.columns)
    for row in table.rows:
        writer.writerow(_csv_value(k, v) for k, v in zip(table.columns, row))
    return buf.getvalue().encode("utf-8-sig")


def csv_archive(tables: dict[str, Table], period: str, today: str) -> bytes:
    buf = BytesIO()
    with ZipFile(buf, "w", compression=ZIP_DEFLATED) as archive:
        for name, table in tables.items():
            label = period if name in DATED else today
            archive.writestr(f"{table.title}_{label}.csv", csv_bytes(table))
    return buf.getvalue()


def _sheet(book: Workbook, table: Table, period: str) -> None:
    sheet = book.create_sheet(table.title)
    sheet.sheet_view.showGridLines = False
    sheet.column_dimensions["A"].width = 2.5
    sheet.freeze_panes = "B6"
    sheet.print_title_rows = "2:5"
    sheet.sheet_properties.pageSetUpPr.fitToPage = True
    sheet.page_setup.orientation = "landscape"
    sheet.page_setup.fitToWidth, sheet.page_setup.fitToHeight = 1, 0
    last = get_column_letter(len(table.columns) + 1)
    sheet.auto_filter.ref = f"B5:{last}{5 + len(table.rows)}"
    note = table.summary if table.rows else "暂无记录"
    for r, value in [(2, f"银枢 · 模拟数据    {period}"), (3, (table.title + "      " + note).rstrip())]:
        sheet.merge_cells(f"B{r}:{last}{r}")
        cell = sheet.cell(r, 2, value)
        cell.font = Font(name="Microsoft YaHei", size=14 if r == 2 else 11, bold=True, color="21365C")
        cell.alignment = Alignment(vertical="center")
        sheet.row_dimensions[r].height = 28 if r == 2 else 20
    for cell in sheet[2][1:]:
        cell.border = Border(bottom=Side(style="thin", color="94A9CB"))
    sheet.row_dimensions[4].height = 6
    sheet.row_dimensions[5].height = 22
    header = Font(name="Microsoft YaHei", size=10, color="FFFFFF", bold=True)
    body = Font(name="Microsoft YaHei", size=10, color="17233B")
    band = PatternFill("solid", fgColor="F1F5FB")
    text = Alignment(vertical="center", horizontal="left", indent=1)
    number = Alignment(vertical="center", horizontal="right", indent=1)
    widths = {"交易时间": 24, "创建时间": 24, "首次执行": 24, "申购时间": 24, "最近扣款": 24,
              "交易对方": 24, "服务商": 24, "产品名称": 30, "备注": 38, "判定原因": 72}
    for col, label in enumerate(table.columns, 2):
        sheet.column_dimensions[get_column_letter(col)].width = widths.get(label, max(16, len(label) * 2 + 8))
        cell = sheet.cell(5, col, label)
        cell.fill = PatternFill("solid", fgColor="3159D9")
        cell.font, cell.alignment = header, text
    for r, row in enumerate(table.rows, 6):
        sheet.row_dimensions[r].height = 14
        for col, value in enumerate(row, 2):
            cell = sheet.cell(r, col, value)
            cell.font = body
            cell.alignment = number if isinstance(value, (int, Decimal)) else text
            if r % 2:
                cell.fill = band
            if isinstance(value, str):
                cell.data_type = "s"  # 商户、备注等始终按文本写入
            elif isinstance(value, Decimal):
                percent = table.columns[col - 2] in PERCENTAGES
                cell.number_format = "0.00%" if percent else "#,##0.00"
            elif isinstance(value, datetime):
                cell.number_format = "yyyy-mm-dd hh:mm:ss"
            elif isinstance(value, date):
                cell.number_format = "yyyy-mm-dd"


def xlsx_bytes(tables: dict[str, Table], period: str, today: str) -> bytes:
    book = Workbook()
    book.remove(book.active)
    for name, table in tables.items():
        _sheet(book, table, period if name in DATED else today)
        if name == "bills":
            categories = _categories(table)
            if categories.rows:
                _sheet(book, categories, period)
    buf = BytesIO()
    book.save(buf)
    return buf.getvalue()
