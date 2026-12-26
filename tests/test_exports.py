"""导出文件要与实际流水、卡片和当前身份一致。"""
import csv
import sqlite3
from datetime import datetime
from decimal import Decimal
from io import BytesIO, StringIO
from urllib.parse import unquote
from zipfile import ZipFile

import pytest
from openpyxl import load_workbook

from backend.core import config
from backend.security import audit, identity
from backend.tools import gateway

RANGE = {"from": "2000-01-01", "to": "2099-12-31"}


def _csv(response):
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    assert response.content.startswith(b"\xef\xbb\xbf")
    return list(csv.DictReader(StringIO(response.content.decode("utf-8-sig"))))


def test_bill_download_matches_bank_and_summary(client, clean_bank):
    params = {**RANGE, "format": "csv"}
    response = client.get("/api/v1/export/bills", params=params)
    rows = _csv(response)
    with sqlite3.connect(config.BANK_DB) as db:
        count = db.execute("SELECT COUNT(*) FROM transactions WHERE account_id=1").fetchone()[0]
    assert len(rows) == count == int(response.headers["X-Export-Count"]) > 50
    assert response.headers["cache-control"] == "no-store"
    assert "银枢_收支账单_2000-01-01_2099-12-31.csv" in unquote(response.headers["content-disposition"])
    assert {t["收支类型"] for t in rows} == {"收入", "支出", "退款"}
    expenses = [Decimal(t["金额（元）"]) for t in rows if t["收支类型"] == "支出"]
    summary = gateway.call("bill.summary", RANGE)
    assert len(expenses) == summary["count"]
    assert sum(expenses) == Decimal(summary["total_out"])
    assert [t["交易时间"] for t in rows] == sorted((t["交易时间"] for t in rows), reverse=True)


def test_excel_types_and_category_totals(client, clean_bank):
    response = client.get("/api/export/bills", params=RANGE)
    assert response.status_code == 200
    assert "spreadsheetml.sheet" in response.headers["content-type"]
    book = load_workbook(BytesIO(response.content))
    assert book.sheetnames == ["收支账单", "支出分类"]
    detail, summary = book.worksheets
    assert detail.freeze_panes == "B6" and detail.auto_filter.ref == f"B5:I{detail.max_row}"
    assert isinstance(detail["B6"].value, datetime)
    assert detail["E6"].data_type == "n" and detail["E6"].number_format == "#,##0.00"
    assert detail.max_row - 5 == int(response.headers["X-Export-Count"])
    expected = gateway.call("bill.summary", RANGE)["categories"]
    actual = {k: (n, Decimal(str(v))) for k, n, v, _ in summary.iter_rows(min_row=6, min_col=2, values_only=True)}
    assert actual == {t["category"]: (t["count"], Decimal(t["amount"])) for t in expected}
    assert sum(c.value for c in summary["E"][5:]) == pytest.approx(1)


def test_card_period_and_inclusive_dates(client, clean_bank):
    card = client.post("/api/chat", json={"text": "上个月钱都花哪了"}).json()["card"]
    assert card["period"]["from"] == "2026-09-01" and card["period"]["to"] == "2026-09-30"
    day = "2026-10-01"
    with sqlite3.connect(config.BANK_DB) as db:
        db.executemany("INSERT INTO transactions(account_id,ts,merchant,category,amount,direction,note)"
                       " VALUES(1,?,'测试,商户','购物','0.01','out',?)",
                       [(day + " 00:00:00", "=1+2"), (day + " 23:59:59", '含"引号"\n换行')])
    params = {"from": day, "to": day}
    rows = _csv(client.get("/api/export/bills", params={**params, "format": "csv"}))
    assert all(r["交易时间"].startswith(day) for r in rows)
    assert rows[0]["备注"] == '含"引号"\n换行' and rows[-1]["备注"] == "'=1+2"
    assert rows[0]["交易对方"] == "测试,商户" and rows[0]["金额（元）"] == "0.01"
    book = load_workbook(BytesIO(client.get("/api/export/bills", params=params).content))
    note = book.active["I"][-1]
    assert note.data_type == "s" and note.value == "=1+2"
    this_month = _csv(client.get("/api/export/bills?format=csv"))
    assert all("2026-10-01" <= row["交易时间"][:10] <= "2026-10-27" for row in this_month)


@pytest.mark.parametrize(("kind", "field", "sample"), [
    ("transfers", "备注", "生活费"), ("anomalies", "交易对方", "星耀互娱"),
    ("subscriptions", "服务商", "腾讯视频VIP"), ("holdings", "产品代码", "P03"),
    ("accounts", "账户尾号", "3921"), ("cards", "卡片尾号", "6621"),
])
def test_other_datasets(client, clean_bank, kind, field, sample):
    period = RANGE if kind in ("transfers", "anomalies") else {}
    path = "/api/export/" + kind
    rows = _csv(client.get(path, params={**period, "format": "csv"}))
    assert sample in {row[field] for row in rows}
    if kind == "transfers":
        created = [row["创建时间"] for row in rows]
        assert created == sorted(created, reverse=True)
    if kind == "anomalies":
        expected = gateway.call("bill.anomalies", period)["anomalies"]
        assert [(r["交易时间"], r["交易对方"], r["判定原因"]) for r in rows] == [
            (t["ts"], t["merchant"], t["reason"]) for t in expected]
    assert not {"id", "user_id", "account_id", "idem_key", "_meta"} & rows[0].keys()
    book = load_workbook(BytesIO(client.get(path, params=period).content))
    assert book.active.max_row == 5 + len(rows)
    assert list(book.active.values)[4][1:] == tuple(rows[0])


def test_transfer_creation_period_not_execution_date(client, clean_bank):
    with sqlite3.connect(config.BANK_DB) as db:
        db.executemany("INSERT INTO transfers(user_id,account_id,payee_id,amount,kind,status,created_at,"
                       "first_run_at,recurrence,memo) VALUES(1,1,1,'200.00','scheduled','pending',"
                       "'2001-08-01 19:15:00','2001-10-05 09:00:00','monthly:5',?)",
                       [(f"预约{i}",) for i in range(12)])
    params = {"from": "2001-08-01", "to": "2001-08-01", "format": "csv"}
    rows = _csv(client.get("/api/export/transfers", params=params))
    assert len(rows) == 12
    assert {r["周期"] for r in rows} == {"每月5日"}
    assert all(r["状态"] == "待执行" and r["凭据"].startswith("SC") for r in rows)


def test_export_scope_and_audit(client, clean_bank, monkeypatch):
    monkeypatch.setattr(config, "AUTH_MODE", "required")
    assert client.get("/api/export/accounts").status_code == 403
    headers = {"Authorization": "Bearer " + identity.issue_token(2, "demo-2")}
    response = client.get("/api/export/accounts?format=csv&user_id=1", headers=headers)
    assert [r["账户尾号"] for r in _csv(response)] == ["5566"]
    log = audit.history(response.headers["X-Request-Id"])[0]
    assert log["actor_id"] == 2 and log["action"] == "data_export"
    assert log["payload"] == {"dataset": "accounts", "format": "csv", "rows": 1}
    empty = client.get("/api/export/bills", params={**RANGE, "account_id": 1}, headers=headers)
    assert empty.status_code == 204 and empty.content == b""
    assert "content-disposition" not in empty.headers


def test_batch_export_keeps_snapshots_separate(client, clean_bank):
    params = {"from": "2000-01-01", "to": "2000-01-02"}
    response = client.get("/api/export/all", params=params)
    book = load_workbook(BytesIO(response.content))
    assert book.sheetnames == ["收支账单", "异常交易", "转账记录", "自动续费", "账户余额", "银行卡清单", "理财持仓"]
    assert book["收支账单"].max_row == 5 and "暂无记录" in book["收支账单"]["B3"].value
    assert "2000-01-01" in book["转账记录"]["B2"].value
    assert "2026-10-27" in book["账户余额"]["B2"].value
    assert book["理财持仓"]["E6"].number_format == "0.00%"
    assert int(response.headers["X-Export-Count"]) == sum(s.max_row - 5 for s in book)


def test_batch_csv_matches_individual_downloads(client, clean_bank):
    response = client.get("/api/v1/export/all", params={**RANGE, "format": "csv"})
    assert response.headers["content-type"] == "application/zip"
    with ZipFile(BytesIO(response.content)) as archive:
        assert len(archive.namelist()) == 7
        accounts = archive.read("账户余额_2026-10-27.csv")
        assert accounts == client.get("/api/export/accounts?format=csv").content
        bills = archive.read("收支账单_2000-01-01 至 2099-12-31.csv")
        assert bills == client.get("/api/export/bills", params={**RANGE, "format": "csv"}).content
        assert b"2.15%" in archive.read("理财持仓_2026-10-27.csv")


def test_invalid_export_parameters(client):
    assert client.get("/api/export/unknown").status_code == 404
    assert client.get("/api/export/bills?format=pdf").status_code == 422
    assert client.get("/api/export/bills?from=2026-06-01").status_code == 422
    assert client.get("/api/export/cards", params=RANGE).status_code == 422
    response = client.get("/api/export/bills?from=2026-07-30&to=2026-07-01")
    assert response.status_code == 422 and response.json()["error"]["code"] == "INVALID_RANGE"
