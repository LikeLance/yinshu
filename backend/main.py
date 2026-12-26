"""银枢 YinShu 后端入口。

一次请求的十步旅程：
1 输入隔离 → 2 意图理解 → 3 槽位 → 4 规划 → 5 预览（只读）→
6 权限决策 → 7（确认后）受控执行 → 8 幻觉校验 → 9 审计上链 → 10 返回卡片
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import time
import uuid
from contextlib import asynccontextmanager
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Literal
from urllib.parse import quote

from fastapi import APIRouter, FastAPI, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.exceptions import HTTPException as StarletteHTTPException

from backend.core import clock, config, idempotency as idem, metrics, reqctx
from backend.core.errors import Ambiguous, YinshuError
from backend.core.logging import get
from backend.core.middleware import (ApiKeyGate, BodyLimit, RateLimit,
                                     RequestContext, VersionAlias)
from backend.nlu import intent as nlu
from backend.nlu.slots import parse_amount
from backend.planner import executor, planner
from backend.presenter import build as build_presentation
from backend.security import audit, identity, injection, policy
from backend.services import exports
from backend.services.choose import choose_response, merge_clarify, pick_option, release_budget, settle
from backend.services.confirm import confirm_card, execute_pending, stash_pending
from backend.services.context import account_of, build_context, risk_stats
from backend.services.view import build_response, guard_check, jsonable, notice, scan_tool_output
from backend.session import fsm
from backend.tools import gateway, registry

log = get("app")

# 启动期检查工具注册表和策略配置，配置不一致时直接终止启动，
# 避免服务带着缺失权重、未开启幂等或错误路径继续运行。
registry.assert_invariants()


@asynccontextmanager
async def lifespan(_: FastAPI):
    """启动：打印关键配置 + 起一个后台清扫任务；关闭：取消任务。"""
    log.info("startup", env=config.ENV, version=config.APP_VERSION,
             session_backend=config.SESSION_BACKEND, rate_limit_rpm=config.RATE_LIMIT_RPM,
             workers=config.WORKERS, auth="api-key" if config.API_KEYS else "off")
    if config.IS_PROD and not config.API_KEYS:
        log.warning("auth_disabled_in_prod",
                    hint="生产环境建议设置 YINSHU_API_KEYS，或由网关统一鉴权")

    async def _sweeper():
        last_anchor = 0.0
        while True:
            await asyncio.sleep(min(60, max(1, config.ANCHOR_INTERVAL)))
            try:
                n = fsm.purge_expired()
                idem.purge_expired()
                if n:
                    log.info("session_purged", count=n)
                m = audit.purge_pii_expired()
                if m:
                    log.info("pii_purged", count=m)
            except Exception:                                     # noqa: BLE001
                log.exception("session_purge_failed")
            # 链尾锚定：把 head 外发到 WORM/存证服务，才能发现"整表重写 + 本地重算"
            if time.time() - last_anchor >= config.ANCHOR_INTERVAL:
                try:
                    r = audit.anchor_tail()
                    if r.get("ok"):
                        log.info("audit_anchored", seq=r["seq"], ext_ref=r["ext_ref"])
                    else:
                        log.warning("audit_anchor_skipped", reason=r.get("reason"))
                except Exception:                                 # noqa: BLE001
                    log.exception("audit_anchor_failed")
                last_anchor = time.time()

    task = asyncio.create_task(_sweeper())
    try:
        yield
    finally:
        task.cancel()
        gateway.close()          # 优雅关掉下游连接池
        audit.close()
        log.info("shutdown")


app = FastAPI(
    title="银枢 YinShu · 可信银行智能体",
    version=config.APP_VERSION,
    description="安全策略下沉到执行层的银行 AI 智能体。六大赛道场景全部可演示，"
                "权限分级由代码级策略引擎决定，不依赖提示词。",
    docs_url="/docs",
    openapi_url="/openapi.json",
    lifespan=lifespan,
)

# 中间件执行顺序（外 → 内）。Starlette 的 add_middleware 是"后加者在外"，
# 所以这里的书写顺序是内 → 外，实际执行为：
#   CORS → RequestContext → RateLimit → ApiKeyGate → BodyLimit → 路由
# 限流必须在鉴权之外：否则未授权请求在 ApiKeyGate 就被 401 掉，
# 永远消耗不到令牌桶，401 可以被无限刷。
app.add_middleware(BodyLimit)
app.add_middleware(VersionAlias)      # 最内层：进路由前把 /api/v1/* 改写成 /api/*
app.add_middleware(ApiKeyGate)
app.add_middleware(RateLimit)
app.add_middleware(RequestContext)
app.add_middleware(
    CORSMiddleware,
    allow_origins=config.CORS_ORIGINS,
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type", "X-Request-Id", "X-Idempotency-Key",
                   "X-Device-Id", "Authorization"],
    max_age=600,
)

api = APIRouter()

FRONTEND = Path(__file__).resolve().parents[1] / "frontend"


class ChatReq(BaseModel):
    """对话请求体。

    `extra="forbid"`：身份只能来自 Authorization 头。请求体里出现 user_id / uid
    这类字段直接 422——"身份由调用方自述"是这个项目最危险的一个默认。

    `device_trusted` 保留是为了不破坏既有前端，但**服务端不再采信**：
    设备是否可信由 `identity.device_trusted()` 按历史行为判定。
    """

    model_config = ConfigDict(extra="forbid")

    session_id: str | None = Field(default=None, max_length=64)
    text: str = Field(default="", max_length=config.MAX_TEXT_LEN)
    device_trusted: bool = Field(default=True, deprecated=True,
                                 description="已忽略；设备信任由服务端判定")


def _handle(s: fsm.Session, intent: str, slots: dict, trace: str, inj: bool) -> dict:
    # 转账类请求需要按主体解析账户；账单类由核心系统按身份取默认账户。
    # 固定使用 ACCOUNT_ID=1 会导致跨用户账户串用。
    account_id = account_of() if intent in ("transfer.create", "transfer.schedule") else planner.ACCOUNT_ID
    plan = planner.build(intent, slots, account_id)
    slots = plan.slots
    if plan.missing:
        q = {"payee": "转给谁？说姓名或关系就行（比如「妈」「李慧」）。",
             "amount": "一共多少钱？" if intent == "transfer.collect" else "金额是多少？",
             "when": "什么时候转？",
             "people": "一共几个人 AA？",
             "daily_limit": "想调到多少的日限额？",
             "product": "要买/赎回哪支产品？说个名字关键词就行。",
             "merchant": "要取消哪个订阅？说商户名关键词就行。",
             "period": "想看哪段时间的账？"}
        # 卡片里放「可以怎么答」，避免和回复正文重复一遍同一句话
        hint = {"payee": "可以说「妈」「我妈」「李慧」",
                "amount": "可以说「500」「八百」「一千二」",
                "when": "可以说「下周三」「每月1号」「下午3点」",
                "people": "直接说人数，比如「4个人」",
                "daily_limit": "比如「调到3万」",
                "product": "说产品名里的两三个字",
                "merchant": "说商户名里的两三个字",
                "period": "比如「这个月」「上个月」「最近三个月」"}
        ask = " ".join(q.get(m, m) for m in plan.missing)
        fsm.ask(s, "CLARIFY", {"intent": intent, "slots": slots, "missing": plan.missing, "inj": inj})
        return {"reply": ask,
                "card": notice("info", "还差一点信息",
                                [hint.get(m, q.get(m, m)) for m in plan.missing]),
                "debug": {"intent": intent, "missing": plan.missing}}

    # ---- 预览：只跑只读步骤 ----
    out = executor.Outcome()
    try:
        executor.run(plan, "preview", trace, out)
    except Ambiguous as e:
        fsm.ask(s, "CHOOSE", {"intent": intent, "slots": slots, "kind": e.kind,
                              "options": e.options, "inj": inj})
        return choose_response(e.kind, e.options, intent)
    except YinshuError as e:
        # 业务异常不该变成 HTTP 500：对话里说清楚，用户还能接着往下办
        fsm.reset(s)
        return {"reply": e.user_msg,
                "card": notice("info", "这一步没走通", [e.user_msg]),
                "debug": {"intent": intent, "business_error": e.code}}

    # 工具返回的备注、商户名等也会进入对话上下文。
    indirect = scan_tool_output(out)
    if indirect.flagged:
        inj = True
        audit.append(trace, "indirect_injection",
                     {"hits": indirect.hits, "weight": indirect.weight, "level": indirect.level},
                     "blocked" if indirect.level == "high" else "ok")

    for res in out.results.values():
        if isinstance(res, dict) and res.get("not_found"):
            if intent == "card.list":
                # 查卡属于只读场景：查不到也照样把现有卡片摆出来，别让用户空手而归
                res.pop("not_found", None)
                continue
            fsm.reset(s)
            if intent == "sub.cancel":
                return {"reply": "您名下已经没有这项在生效的自动续费了——可能之前就取消过。",
                        "card": notice("info", "没有可取消的这一项",
                                        ["说「有哪些自动续费」可以看当前在扣的清单"]),
                        "debug": {"intent": intent, "not_found": True}}
            return {"reply": "没找到对得上的那一条，说个更准确的关键词？",
                    "card": notice("info", "没找到匹配项", ["比如直接说商户名或产品名里的两三个字"]),
                    "debug": {"intent": intent, "not_found": True}}

    # 没有受控步骤时，preview 已经执行完整个计划。
    if not plan.gated_steps():
        text_out, card, extra = build_presentation(intent, plan, out, None, slots)
        settle(s, intent, slots, card, out)
        all_facts = executor.facts(slots, out.results, extra)
        bad = guard_check(text_out, card, all_facts)
        audit.append(trace, "read_only", {"intent": intent}, "ok")
        return {"reply": text_out, "card": card,
                "debug": {"intent": intent, "guard_violations": bad,
                          "plan": [st.model_dump() for st in plan.steps]}}

    # ---- 权限决策 ----
    stats, stats_ok = risk_stats()
    ctx = build_context(plan, slots, out, stats, inj, s, degraded=not stats_ok)
    d = policy.decide(ctx)
    audit.append(trace, "policy_decision", {"action": ctx.action, "amount": str(ctx.amount),
                                            "risk": d.risk, "tier": d.tier,
                                            "reasons": d.reasons}, d.tier.lower())

    if d.tier in ("DENY", "HANDOFF"):
        release_budget(slots, trace)
        fsm.reset(s)
        title = "已拒绝执行" if d.tier == "DENY" else "需人工复核"
        ticket = f"TK{clock.now().strftime('%m%d%H%M%S')}"
        return {"reply": ("这笔我不能替您办。" if d.tier == "DENY" else
                          f"这笔需要人工介入，工单号 {ticket}，客服会在 30 分钟内联系您。"),
                "card": notice("danger" if d.tier == "DENY" else "warn", title,
                                d.reasons + ([f"工单号 {ticket}"] if d.tier == "HANDOFF" else [])),
                "debug": {"intent": intent, "decision": d.to_dict()}}

    if d.tier == "CONFIRM":
        stash_pending(s, plan, out, ctx, d, slots, intent, inj)
        return {"reply": f"这笔需要您确认一下（风险分 {d.risk}）。{('这是不可逆操作，确认后无法撤销。' if d.require_double_confirm else '')}",
                "card": confirm_card(plan, slots, out, d),
                "debug": {"intent": intent, "decision": d.to_dict(),
                          "plan": [st.model_dump() for st in plan.steps]}}

    # ---- AUTO：直接执行 ----
    try:
        executor.run(plan, "commit", trace, out)
    except YinshuError as e:
        audit.append(trace, "execute_failed", {"code": e.code, "compensated": out.compensated}, "error")
        fsm.reset(s)
        return {"reply": e.user_msg, "card": notice("danger", "执行未完成",
                                                     [e.user_msg, *(["已自动回滚"] if out.compensated else [])]),
                "debug": {"intent": intent, "error": e.code, "compensated": out.compensated}}
    text_out, card, extra = build_presentation(intent, plan, out, d, slots)
    all_facts = executor.facts(slots, out.results, extra)
    bad = guard_check(text_out, card, all_facts)
    if bad:
        text_out = "操作已完成，详细结果见下方卡片。"
        audit.append(trace, "guard_rewrite", {"violations": bad}, "ok")
    settle(s, intent, slots, card, out)
    return {"reply": text_out, "card": card,
            "debug": {"intent": intent, "decision": d.to_dict(), "guard_violations": bad,
                      "plan": [st.model_dump() for st in plan.steps]}}


def _client_ip(request: Request) -> str:
    xff = request.headers.get("x-forwarded-for")
    if xff:
        return xff.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def handle_chat(req: ChatReq, headers: dict[str, str] | None = None,
                ip: str = "127.0.0.1") -> JSONResponse:
    """对话主入口，不依赖 FastAPI Request。

    供进程内调用者和渠道 adapter 使用，调用方无需构造 Request。
    """
    t0 = time.time()
    hdrs = {k.lower(): v for k, v in (headers or {}).items()}
    p = identity.principal_from_headers(hdrs, ip)
    trace = hdrs.get("x-request-id") or uuid.uuid4().hex[:16]

    # 先按**原始请求体**算指纹——客户端没带 session_id 时，如果拿补全后的体去哈希，
    # 每次都会生成新会话、新哈希，重试就永远对不上（等于没有幂等）。
    body = json.dumps(req.model_dump(exclude={"device_trusted"}), ensure_ascii=False,
                      sort_keys=True, default=str).encode()
    req_hash = hashlib.sha256(body).hexdigest()

    # 再取会话，拿到"这次请求作用在哪个待确认事务上"。
    # 只用请求体派生幂等键是不够的：两笔不同业务的「确认」请求体完全一样
    # （都是 {session_id, "确认"}），会被缓存串成同一笔——端到端剧本里
    # 就出现过"确认 8000 元"却执行了上一场的定时转账。
    s0 = fsm.get(req.session_id, p)
    # 同一会话中的两张候选卡都可能回答「第1个」，应按各自的提问分开处理。
    scope = str(s0.stash.get("confirm_id") or s0.stash.get("created_at") or s0.state)

    explicit = (hdrs.get("x-idempotency-key") or "").strip()
    if explicit:
        key, ttl = explicit, config.IDEMPOTENCY_TTL
    else:
        key = idem.derive_key(p.uid, p.device_id, body + b"|" + scope.encode())
        ttl = config.IDEMPOTENCY_AUTO_TTL

    slot = idem.begin(p.uid, "chat", key, req_hash, ttl=ttl)
    if slot.state == "replay":
        return JSONResponse(idem.replay_payload(slot), status_code=slot.http_status or 200,
                            headers={"x-idempotent-replay": "true"})
    if slot.state == "inflight":
        return JSONResponse({"ok": False, "error": {
            "code": "IN_PROGRESS", "message": "这笔正在处理，请勿重复提交"}},
            status_code=409, headers={"Retry-After": "1"})
    if slot.state == "conflict":
        return JSONResponse({"ok": False, "error": {
            "code": "IDEMPOTENCY_KEY_REUSED", "message": "同一幂等键对应了不同请求"}},
            status_code=422)

    token = reqctx.begin(p, trace, key)
    try:
        result = _chat_inner(req, s0, p, trace, t0)
        done = (result.get("card") or {}).get("type") == "receipt"
        resp = JSONResponse(result)
        try:
            # 前端对每一步分配独立请求号。重试第一次「确认」应重放提示，
            # 不能将网络重试当作用户的第二次确认。
            if done or (explicit and s0.state in ("CLARIFY", "CHOOSE", "AWAIT_CONFIRM")):
                idem.finish(p.uid, "chat", key, resp.status_code, bytes(resp.body))
            else:
                idem.fail(p.uid, "chat", key)     # 没落地：允许同一个 key 再试
            identity.touch_device(p.uid, p.device_id, success=done)
        except Exception:                                     # noqa: BLE001
            # 幂等/设备画像写失败不能把已经成功的业务操作变成 5xx
            log.warning("idem_record_failed", request_id=trace)
        return resp
    except Exception:
        try:
            idem.fail(p.uid, "chat", key)
        except Exception:                                     # noqa: BLE001
            pass
        raise
    finally:
        reqctx.reset(token)


@api.post("/chat")
def chat(request: Request, req: ChatReq):
    return handle_chat(req, dict(request.headers), _client_ip(request))


def _chat_inner(req: ChatReq, s: fsm.Session, p: identity.Principal, trace: str, t0: float) -> dict:
    # 设备信任由服务端按 (uid, device_id) 历史判定，不再采信客户端自述
    s.device_trusted = identity.device_trusted(p.uid, p.device_id)
    text = (req.text or "").strip()

    scan = injection.scan(text)
    audit.append(trace, "user_input", {"text": text, "session": s.sid,
                                       "injection": scan.to_dict()},
                 "blocked" if scan.level == "high" else "ok")

    def respond(result: dict, **extra) -> dict:
        debug = {**extra, **result.get("debug", {})}
        return build_response(s, trace, result["reply"], result["card"], debug, t0)

    def resume(intent: str, slots: dict) -> dict:
        flagged = bool(s.stash.get("inj")) or scan.level != "clean"
        return respond(_handle(s, intent, slots, trace, flagged))

    def cancel_pending() -> None:
        release_budget(s.stash.get("slots") or {}, trace)
        fsm.reset(s)

    if scan.level == "high":
        cancel_pending()
        audit.append(trace, "injection_block", scan.to_dict(), "blocked")
        return build_response(
            s, trace, "这段请求超出了我能代办的范围，换个说法试试？",
            notice("danger", "请求已被拦截", scan.hits[:3]),
            {"intent": None, "injection": scan.to_dict(), "plan": [], "blocked": True}, t0)

    pending = s.stash
    slots = pending.get("slots") or {}
    if s.state == "AWAIT_CONFIRM" and s.expire_pending():
        release_budget(slots, trace)
        return build_response(s, trace, "确认已超时作废，请重新发起。", None,
                              {"expired": True}, t0)

    parsed = nlu.parse(text)
    intent = parsed["intent"]
    # 「取消腾讯视频订阅」是独立业务，「取消」则退出当前步骤。
    if s.state in ("AWAIT_CONFIRM", "CLARIFY", "CHOOSE") and nlu.is_cancel(text) and intent != "sub.cancel":
        cancel_pending()
        note = "已释放礼物预算" if slots.get("hold_id") else "本次操作未执行"
        return build_response(s, trace, "好的，已取消。", notice("info", "已取消", [note]),
                              {"cancelled": True, "intent": pending["intent"]}, t0)

    if s.state == "AWAIT_CONFIRM":
        # 调整金额后重新规划，保留之前已选择的收款人。
        if slots.get("amount") is not None and nlu.starts_with_confirm(text):
            amount = parse_amount(text)
            if amount is not None and amount != Decimal(str(slots["amount"])):
                audit.append(trace, "confirm_amount_modified",
                             {"from": str(slots["amount"]), "to": str(amount)}, "ok")
                return resume(pending["intent"], {**slots, "amount": amount})
        if nlu.is_confirm(text):
            if pending.get("double") and not pending.get("confirm_n"):
                pending["confirm_n"] = 1
                fsm.save(s)
                return build_response(
                    s, trace, "这是不可逆操作。确认无误请再回复一次「确认」。",
                    notice("warn", "需要二次确认", ["挂失后原卡立即失效，不可撤销"]),
                    {"double_confirm": 1, "intent": pending["intent"]}, t0)
            return execute_pending(s, trace, t0, p)
        cancel_pending()

    elif s.state == "CHOOSE":
        kind = pending["kind"]
        opt = pick_option(s, text)
        if opt:
            if kind == "gift":
                return resume("gift.order", {**slots, "gift_id": opt["gift_id"],
                                             "gift_name": opt["name"], "gift_amount": opt["amount"]})
            selection = {"kind": kind, "id": opt["id"]}
            if kind == "card":
                slots = {**slots, "card_last4": opt["last4"]}
            return resume(pending["intent"], {**slots, "selection": selection})
        if intent == "unknown" or (intent == "card.list" and text.startswith("尾号")):
            again = choose_response(kind, pending["options"], pending["intent"])
            again["reply"] = "还不能确定是哪一项，请点击选项、回复序号或说「取消」。"
            return respond(again)
        cancel_pending()

    elif s.state == "CLARIFY":
        # 「转八百」仍在回答上一轮的金额追问，完整的新指令则另行办理。
        partial = intent == pending["intent"] and bool(planner.build(intent, parsed["slots"]).missing)
        product = intent == "wealth.compare" and "product" in pending.get("missing", [])
        if intent == "unknown" or partial or product:
            return resume(*merge_clarify(s, text))
        cancel_pending()

    if intent == "unknown":
        if nlu.is_confirm(text):
            return build_response(
                s, trace, "现在没有待确认的操作。",
                notice("info", "没有待确认的事", ["可以直接说下一件事"]),
                {"no_pending": True}, t0)
        return build_response(
            s, trace, "没太听明白。我能办：转账、账单、理财、卡片、订阅，还有跨场景的生日安排。",
            {"type": "notice", "tone": "info", "title": "可以试试这些",
             "lines": ["给我妈转500，备注生活费", "这个月钱都花哪了",
                       "有哪些自动续费", "下周三我妈生日，帮我准备一下"]},
            {"intent": "unknown", "confidence": parsed["confidence"]}, t0)

    if nlu.is_negation(text):
        audit.append(trace, "negation", {"intent": intent}, "ok")
        return build_response(
            s, trace, "好的，这次不执行。",
            notice("info", "已取消", ["没有发起任何操作"]),
            {"intent": intent, "negation": True}, t0)

    result = _handle(s, intent, parsed["slots"], trace, scan.level != "clean")
    return respond(result, intent=intent, confidence=parsed["confidence"], slots=parsed["slots"])


@api.get("/export/{dataset}", response_class=Response, responses={
    200: {"content": {exports.XLSX_TYPE: {}, "text/csv": {}, "application/zip": {}}},
    204: {"description": "没有符合条件的记录"},
})
def export_data(request: Request, dataset: str, format: Literal["xlsx", "csv"] = "xlsx",
                date_from: date | None = Query(None, alias="from"),
                date_to: date | None = Query(None, alias="to")):
    principal = identity.principal_from_headers(request.headers, _client_ip(request))
    trace = request.state.request_id
    if dataset != "all" and dataset not in exports.REPORTS:
        return _err("INVALID_DATASET", "不支持此类数据导出", 404, request)

    today = clock.now().date()
    period = {}
    label = today.isoformat()
    if dataset == "all" or dataset in exports.DATED:
        if (date_from is None) != (date_to is None):
            return _err("INVALID_RANGE", "请同时选择开始和结束日期", 422, request)
        start, end = date_from or today.replace(day=1), date_to or today
        if start > end:
            return _err("INVALID_RANGE", "开始日期不能晚于结束日期", 422, request)
        period = {"from": start.isoformat(), "to": end.isoformat()}
        label = f"{start} 至 {end}"
    elif date_from or date_to:
        return _err("INVALID_RANGE", "此类数据仅支持导出当前状态", 422, request)

    tables = exports.read_tables(dataset, period, principal, trace)
    count = sum(len(table.rows) for table in tables.values())
    headers = {"Cache-Control": "no-store", "X-Export-Count": str(count)}
    if not count:
        return Response(status_code=204, headers=headers)
    extension = format
    if format == "xlsx":
        data, media_type = exports.xlsx_bytes(tables, label, today.isoformat()), exports.XLSX_TYPE
    elif dataset == "all":
        data = exports.csv_archive(tables, label, today.isoformat())
        media_type, extension = "application/zip", "zip"
    else:
        data, media_type = exports.csv_bytes(tables[dataset]), "text/csv"
    title = "全部数据" if dataset == "all" else tables[dataset].title
    filename = f"银枢_{title}_{label.replace(' 至 ', '_')}.{extension}"
    headers["Content-Disposition"] = (f'attachment; filename="yinshu-{dataset}.{extension}"; '
                                      f"filename*=UTF-8''{quote(filename)}")
    audit.append(trace, "data_export", {"dataset": dataset, "format": format, "rows": count,
                                        **period}, principal=principal)
    return Response(data, media_type=media_type, headers=headers)


@api.get("/health")
def health():
    bank = {}
    try:
        bank = gateway.call("account.list", {}) and {"ok": True}
    except Exception:
        bank = {"ok": False}
    return {"ok": True, "bank": bank, "audit": audit.stats(),
            "llm": "rule-engine (deterministic)", "policy": policy.config()["tiers"],
            "auth_mode": config.AUTH_MODE, "debug_echo": config.DEBUG_ECHO,
            "anchor": audit.get_anchor().name,
            "version": config.APP_VERSION, "env": config.ENV}


@api.get("/policy")
def get_policy():
    return {"config": policy.config(), "matrix": policy.matrix()}


@api.get("/tools")
def get_tools():
    return {"tools": registry.catalog(), "count": len(registry.TOOLS)}


@api.get("/audit/verify")
def audit_verify(full: bool = False):
    """校验审计链。默认从最近检查点起做增量校验；`?full=true` 强制从头。"""
    return audit.verify(full=full)


@api.get("/audit/{trace_id}")
def audit_trace(trace_id: str):
    return {"trace_id": trace_id, "logs": audit.history(trace_id)}


@api.get("/plan/{text}")
def preview_plan(text: str):
    """调试台用：只出计划，不执行。"""
    p = nlu.parse(text)
    plan = planner.build(p["intent"], p["slots"])
    return {"intent": p["intent"], "slots": jsonable(p["slots"]),
            "steps": [st.model_dump() for st in plan.steps], "missing": plan.missing}


# ---------------- 探针（K8s / Compose 都用得上）----------------


@app.get("/healthz", include_in_schema=False)
def healthz():
    """存活探针：进程活着就 200，不查依赖。"""
    return {"ok": True}


@app.get("/readyz", include_in_schema=False)
def readyz():
    """就绪探针：核心系统连得上才算就绪，避免把请求打进来才发现下游挂了。"""
    try:
        gateway.call("account.list", {})
    except Exception as e:                                       # noqa: BLE001
        return JSONResponse({"ok": False, "dependency": "mock_bank", "detail": str(e)[:120]},
                            status_code=503)
    return {"ok": True, "dependency": "mock_bank"}


@app.get("/metrics", include_in_schema=False)
def metrics_endpoint():
    if not config.METRICS_ENABLED:
        return JSONResponse({"ok": False, "error": {"code": "DISABLED", "message": "指标未启用"}},
                            status_code=404)
    return PlainTextResponse(metrics.render(),
                             media_type="text/plain; version=0.0.4; charset=utf-8")


# ---------------- 统一错误处理 ----------------


def _err(code: str, message: str, status: int, request: Request, extra: dict | None = None):
    rid = getattr(request.state, "request_id", "")
    metrics.inc("yinshu_errors_total", code=code)
    body = {"ok": False, "error": {"code": code, "message": message, "request_id": rid}}
    if extra:
        body["error"].update(extra)
    return JSONResponse(body, status_code=status, headers={"x-request-id": rid})


@app.exception_handler(YinshuError)
async def _on_yinshu_error(request: Request, exc: YinshuError):
    status = 400
    if exc.code in ("POLICY_DENY", "INJECTION_BLOCKED", "SESSION_OWNER_MISMATCH",
                    "UNAUTHORIZED", "IDENTITY_IN_BODY"):
        status = 403
    elif exc.code in ("LIMIT_EXCEEDED", "INSUFFICIENT_FUNDS"):
        status = 409
    log.warning("business_error", code=exc.code, msg=str(exc)[:120],
                request_id=getattr(request.state, "request_id", ""))
    return _err(exc.code, exc.user_msg, status, request)


@app.exception_handler(RequestValidationError)
async def _on_validation(request: Request, exc: RequestValidationError):
    first = (exc.errors() or [{}])[0]
    loc = ".".join(str(x) for x in first.get("loc", []) if x != "body")
    return _err("INVALID_REQUEST", f"参数不合法：{loc or '请求体'} {first.get('msg', '')}".strip(),
                422, request)


@app.exception_handler(StarletteHTTPException)
async def _on_http(request: Request, exc: StarletteHTTPException):
    return _err("NOT_FOUND" if exc.status_code == 404 else "HTTP_ERROR",
                str(exc.detail), exc.status_code, request)


@app.exception_handler(Exception)
async def _on_unhandled(request: Request, exc: Exception):
    # 生产环境不向调用方返回堆栈，只保留 request_id 供排查。
    log.exception("unhandled", request_id=getattr(request.state, "request_id", ""))
    return _err("INTERNAL_ERROR", "服务内部错误，请稍后重试或联系支持", 500, request)


# ---------------- 装配 ----------------

# 只注册一份路由；/api/v1/* 的兼容由 VersionAlias 中间件完成
app.include_router(api, prefix="/api")


@app.get("/", include_in_schema=False)
def index():
    f = FRONTEND / "index.html"
    if f.exists():
        return FileResponse(f)
    return JSONResponse({"msg": "前端未找到", "path": str(f)})
