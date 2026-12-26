"""通过对话接口检查多轮办理的最终对象、金额和状态。"""
import sqlite3
from contextlib import closing

import pytest

from backend.core import config
from backend.core.errors import ToolFailed
from backend.tools import gateway


@pytest.fixture
def chat(client, clean_bank):
    sid = None

    def send(text):
        nonlocal sid
        res = client.post("/api/chat", json={"session_id": sid, "text": text})
        assert res.status_code == 200, res.text
        body = res.json()
        sid = body["session_id"]
        return body

    return send


def bank(sql):
    with closing(sqlite3.connect(config.BANK_DB)) as db, db:
        return db.execute(sql).fetchall()


def test_selected_payee_survives_confirmation(chat):
    assert chat("给李慧转8000")["state"] == "CHOOSE"
    assert "8842" in dict(chat("第二个")["card"]["rows"])["收款人"]
    done = chat("确认")
    assert done["card"]["type"] == "receipt"
    assert "8842" in done["reply"]
    assert bank("SELECT payee_id, amount FROM transfers ORDER BY id DESC LIMIT 1") == [(2, "8000.00")]
    assert done["debug"]["intent"] == "transfer.create"
    assert len(done["debug"]["plan"]) == 3


def test_choose_needs_an_unambiguous_answer(chat):
    chat("给李慧转8000")
    for answer in ("李慧", "第11个", "500元"):
        assert chat(answer)["state"] == "CHOOSE"
    assert "8842" in dict(chat("尾号8842")["card"]["rows"])["收款人"]


def test_removed_payee_is_not_replaced(chat):
    chat("给李慧转8000")
    chat("同事")
    bank("DELETE FROM payees WHERE id=2")
    before = bank("SELECT COUNT(*) FROM transfers")
    stopped = chat("确认")
    assert stopped["state"] == "IDLE"
    assert stopped["card"]["type"] == "notice"
    assert bank("SELECT COUNT(*) FROM transfers") == before


def test_recheck_handoff_ends_confirmation(chat):
    chat("给我妈转8000")
    bank("UPDATE payees SET cross_border=1 WHERE id=1")
    before = bank("SELECT COUNT(*) FROM transfers")
    stopped = chat("确认")
    assert stopped["debug"]["decision"]["tier"] == "HANDOFF"
    assert stopped["state"] == "IDLE"
    assert chat("确认")["debug"]["no_pending"]
    assert bank("SELECT COUNT(*) FROM transfers") == before


def test_second_choice_selects_the_current_task(chat):
    for amount in (300, 500):
        chat(f"给李慧转{amount}")
        done = chat("第1个")
        assert f"{amount}.00 元" in done["reply"]


def test_same_name_holdings_can_be_selected(chat):
    bank("INSERT INTO holdings (user_id, product_id, amount, ts) VALUES (1, 'P03', '13000.00', '2026-10-01')")
    ask = chat("赎回安心债基 11000 元")
    assert ask["card"]["kind"] == "holding"
    target = ask["card"]["options"][1]["id"]
    assert chat("第2个")["state"] == "AWAIT_CONFIRM"
    assert chat("确认")["card"]["type"] == "receipt"
    assert dict(bank("SELECT id, amount FROM holdings"))[int(target)] == "1000.00"


@pytest.mark.parametrize("start", ["帮我转8000", "给李慧转2000", "把卡挂失"])
def test_cancel_or_switch_task(chat, start):
    chat(start)
    cancel = chat("取消")
    assert cancel["state"] == "IDLE"
    assert cancel["debug"]["cancelled"]
    chat(start)
    assert chat("这个月钱都花哪了")["card"]["type"] == "bill"
    assert chat("确认")["debug"]["no_pending"]


def test_chinese_amount_keeps_the_known_payee(chat):
    assert chat("给我妈转钱")["debug"]["missing"] == ["amount"]
    done = chat("一千二")
    assert done["card"]["type"] == "receipt"
    assert "1200.00 元" in done["reply"]
    assert "3921" in done["reply"]


def test_aa_people_do_not_overwrite_total(chat):
    assert chat("这顿380元，帮我AA")["debug"]["missing"] == ["people"]
    done = chat("4个人")
    assert dict(done["card"]["rows"])["总额"] == "380.00 元"
    assert dict(done["card"]["rows"])["每人"] == "95.00 元"
    assert chat("4个人AA")["debug"]["missing"] == ["amount"]
    done = chat("一百元")
    assert dict(done["card"]["rows"])["每人"] == "25.00 元"


def test_aa_fair_split_in_cents(chat):
    done = chat("6个人AA一百元")
    assert dict(done["card"]["rows"])["分摊明细"] == "4 人各 16.67 元，2 人各 16.66 元"
    assert not done["debug"]["guard_violations"]


def test_partial_answer_can_include_a_verb(chat):
    chat("给我妈转钱")
    assert "8000.00 元" in dict(chat("转八千")["card"]["rows"])["金额"]
    assert chat("确认取消")["card"]["type"] != "receipt"


def test_select_subscription_after_broad_search(chat):
    bank("INSERT INTO subscriptions (id,user_id,merchant,amount,cycle) VALUES (7,1,'腾讯体育','25.00','月')")
    choose = chat("取消腾讯订阅")
    assert choose["card"]["kind"] == "sub"
    assert chat("腾讯体育")["state"] == "AWAIT_CONFIRM"
    assert chat("确认")["card"]["type"] == "receipt"
    assert bank("SELECT status FROM subscriptions WHERE id=1") == [("active",)]
    assert bank("SELECT status FROM subscriptions WHERE id=7") == [("cancelled",)]


def test_product_selection_matches_the_confirmed_purchase(chat):
    ask = chat("买1000元指数")
    assert ask["card"]["kind"] == "product"
    item = ask["card"]["options"][1]
    confirm = chat("第2个")
    assert dict(confirm["card"]["rows"])["产品"] == item["label"]
    assert chat("确认")["card"]["type"] == "receipt"
    assert bank("SELECT product_id FROM holdings ORDER BY id DESC LIMIT 1") == [(item["id"],)]


def test_retry_is_not_a_second_confirmation(chat, client):
    pending = chat("挂失尾号3301的卡")
    headers = {"X-Idempotency-Key": "confirm-once"}
    payload = {"session_id": pending["session_id"], "text": "确认"}
    first = client.post("/api/chat", json=payload, headers=headers).json()
    retry = client.post("/api/chat", json=payload, headers=headers)
    assert retry.headers["x-idempotent-replay"] == "true"
    assert retry.json() == first
    assert bank("SELECT status FROM cards WHERE last4='3301'") == [("active",)]
    assert chat("确认")["card"]["type"] == "receipt"


def test_recheck_reads_session_and_risk_once(chat, monkeypatch):
    from unittest.mock import Mock
    from backend.session import fsm

    chat("给我妈转8000")
    lookup = Mock(wraps=fsm.STORE.load)
    call = Mock(wraps=gateway.call)
    monkeypatch.setattr(fsm.STORE, "load", lookup)
    monkeypatch.setattr(gateway, "call", call)
    done = chat("确认")
    assert done["card"]["type"] == "receipt"
    assert lookup.call_count == 1
    assert [c.args[0] for c in call.call_args_list].count("risk.stats") == 1


@pytest.mark.parametrize("pick", [False, True])
def test_cancel_gift_releases_budget(chat, pick):
    chat("下周三我妈生日")
    if pick:
        assert chat("第2个")["state"] == "AWAIT_CONFIRM"
    assert chat("取消")["state"] == "IDLE"
    assert bank("SELECT status FROM holds") == [("released",)]
    assert bank("SELECT * FROM gift_orders") == []


def test_switch_from_gifts_to_a_balance_query(chat):
    chat("下周三我妈生日")
    assert chat("查余额")["card"]["type"] == "balance"
    assert bank("SELECT status FROM holds") == [("released",)]


def test_expired_order_releases_budget(chat, monkeypatch):
    from backend.session import fsm

    chat("下周三我妈生日")
    chat("第2个")
    monkeypatch.setattr(fsm, "CONFIRM_TTL", -1)
    assert chat("确认")["debug"]["expired"]
    assert bank("SELECT status FROM holds") == [("released",)]


def test_gift_confirmation_continues_to_choices(chat, monkeypatch):
    original = gateway.call

    def without_stats(name, *args, **kwargs):
        if name == "risk.stats":
            raise ToolFailed()
        return original(name, *args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(gateway, "call", without_stats)
        assert chat("下周三我妈生日")["state"] == "AWAIT_CONFIRM"
        assert chat("确认")["state"] == "CHOOSE"
    assert chat("第2个")["state"] == "AWAIT_CONFIRM"
    assert chat("确认")["card"]["type"] == "receipt"
    assert bank("SELECT status FROM holds") == [("settled",)]
    assert bank("SELECT gift_id FROM gift_orders") == [("G02",)]


def test_failed_order_releases_budget(chat, monkeypatch):
    original = gateway.call

    def fail_order(name, *args, **kwargs):
        if name == "gift.order":
            raise ToolFailed()
        return original(name, *args, **kwargs)

    chat("下周三我妈生日")
    chat("第1个")
    monkeypatch.setattr(gateway, "call", fail_order)
    failed = chat("确认")
    assert failed["card"]["type"] == "notice"
    assert failed["debug"]["compensated"]
    assert bank("SELECT status FROM holds") == [("released",)]
    assert bank("SELECT * FROM gift_orders") == []
