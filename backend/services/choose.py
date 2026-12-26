"""候选选择与槽位补全：接住"还差一点信息"的那一轮。"""
from __future__ import annotations

import re
from decimal import Decimal

from backend.core import cnnum
from backend.nlu.normalize import normalize
from backend.nlu.slots import parse_aa_total, parse_amount, parse_payee, parse_people, parse_when
from backend.planner.executor import Outcome
from backend.session import fsm
from backend.tools import gateway


def settle(s: fsm.Session, intent: str, slots: dict, card: dict | None, out: Outcome) -> None:
    """无论自动执行还是确认后执行，生成礼物候选都要保留同一笔预算。"""
    if card and card.get("kind") == "gift":
        fsm.ask(s, "CHOOSE", {"intent": intent, "kind": "gift",
                              "slots": {**slots, "hold_id": out.results["s1"]["hold_id"]},
                              "options": out.results["s2"]["gifts"]})
    else:
        fsm.reset(s)


def release_budget(slots: dict, trace: str) -> None:
    if hold_id := slots.get("hold_id"):
        gateway.call("hold.release", {"hold_id": hold_id}, trace, "cancel")


def choose_response(kind: str, options: list[dict], intent: str) -> dict:
    if kind == "payee":
        opts = [{"id": str(o["id"]), "label": f"{o['name']}（{o.get('relation')}）",
                 "sub": f"{o.get('bank')} 尾号 {o.get('account_last4')}"} for o in options]
        title, reply = "找到多位可能的收款人", "通讯录里有几位对得上，选一位我再往下办。"
    elif kind == "gift":
        opts = [{"id": o["gift_id"], "label": o["name"], "sub": f"{o['amount']} 元"} for o in options]
        title, reply = "选一个方案", "选一个我来下单。"
    elif kind == "card":
        st_map = {"active": "正常", "frozen": "已冻结", "lost": "已挂失"}
        opts = [{"id": str(o["last4"]), "label": f"尾号 {o['last4']}（{o['brand']}）",
                 "sub": f"{st_map.get(o['status'], o['status'])} · 日限额 {o['daily_limit']} 元"}
                for o in options]
        title = "要操作哪张卡"
        reply = f"您有 {len(options)} 张匹配的卡，请选择一张，也可以直接回复尾号。"
    elif kind == "holding":
        opts = [{"id": str(o["id"]), "label": o["name"],
                 "sub": f"持仓 {o['amount']} 元 · {o['ts'][:10]}"} for o in options]
        title, reply = "选择要赎回的持仓", "有多笔持仓符合条件，请核对金额和买入日期。"
    elif kind == "product":
        opts = [{"id": o["id"], "label": o["name"],
                 "sub": f"{o['risk']} · {o['min_amount']} 元起购"} for o in options]
        title, reply = "选择申购产品", "有多支产品符合条件，请选择一支。"
    elif kind == "sub":
        opts = [{"id": str(o["id"]), "label": o["merchant"],
                 "sub": f"{o['amount']} 元/{o['cycle']}"} for o in options]
        title, reply = "选择要取消的订阅", "有多项订阅符合条件，请核对商户和扣费周期。"
    else:
        opts = [{"id": str(o.get("id", o.get("gift_id", ""))),
                 "label": o.get("name") or o.get("merchant") or str(o.get("id")),
                 "sub": str(o.get("amount", ""))} for o in options]
        title, reply = "找到多个匹配项", "选一个继续。"
    return {"reply": reply, "card": {"type": "choose", "title": title, "kind": kind, "options": opts},
            "debug": {"intent": intent, "ambiguous": kind}}


def pick_option(s: fsm.Session, text: str) -> dict | None:
    """序号必须是完整回答。尾号、姓名和关系只接受唯一命中。"""
    opts = s.stash["options"]
    t = normalize(text).strip(" ,。.!！")
    tail = re.fullmatch(r"(?:尾号\s*)?(\d{4})", t)
    if tail:
        matches = [o for o in opts if (o.get("last4") or o.get("account_last4")) == tail[1]]
    else:
        order = re.fullmatch(r"(?:我?选)?\s*第?\s*(\d{1,2}|[一二两三四五六七八九十]{1,3})\s*[个支款号张笔位]?", t)
        if order:
            n = int(order[1]) if order[1].isdigit() else cnnum.to_int(order[1])
            return opts[n - 1] if n and 1 <= n <= len(opts) else None
        label = t.removeprefix("我选").removeprefix("选").removesuffix("那个")
        matches = [o for o in opts if label in (o.get("name"), o.get("merchant"),
                                                o.get("relation"), o.get("brand"))]
    return matches[0] if len(matches) == 1 else None


def merge_clarify(s: fsm.Session, text: str) -> tuple[str, dict]:
    """只填缺少的字段，例如回答 AA 人数时保留已知总额。"""
    st = s.stash
    intent = st["intent"]
    slots = dict(st["slots"])
    missing = st.get("missing")
    if not missing:  # 已经保存的旧会话没有记录追问字段
        from backend.planner import planner
        missing = planner.build(intent, slots).missing
    t = normalize(text).strip(" ,。.!！")
    amount = parse_aa_total(t) if intent == "transfer.collect" else parse_amount(t)
    number = cnnum.to_int(t)
    if "people" in missing:
        count = parse_people(t)
        if count is None and "amount" not in missing:
            count = int(t) if re.fullmatch(r"\d{1,2}", t) else number
        if count and 2 <= count <= 99:
            slots["people"] = count
    if "amount" in missing or "daily_limit" in missing:
        if amount is None and number:
            amount = Decimal(number)
        if amount is not None:
            slots["amount"] = amount
    if "payee" in missing:
        payee = parse_payee(t)
        if not payee and amount is None and number is None:
            cand = t.removeprefix("给").removeprefix("我")
            if re.fullmatch(r"[\u4e00-\u9fa5]{1,4}", cand):
                payee = cand
        if payee:
            slots["payee_raw"] = payee
    if "when" in missing:
        when = parse_when(t)
        if when["explicit"]:
            slots["when"] = when
    if "product" in missing and amount is None and number is None:
        slots["product_keyword"] = t
    if "merchant" in missing:
        slots["merchant_keyword"] = t
    return intent, slots
