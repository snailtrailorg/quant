"""聊天/LLM · 路由（自然语言查询、WS 流式、LLM 模型/用量/预算、A股选股）"""

from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, Body, Depends, Query, WebSocket

from src.data_platform.db import get_conn

from ..auth import audit_log, require_perm
from ..errors import ApiError
from ..models import ChatReq, LLMModelReq

logger = logging.getLogger("web_api")

router = APIRouter(tags=["chat"])


# ——— 自然语言查询 ———


@router.post("/api/chat")
def chat(req: ChatReq, payload: dict = Depends(require_perm("strategy_control"))):
    """自然语言查询 → LLM 网关（只读工具直执闭环，P1-4）。"""
    try:
        from src.llm_gateway.gateway import gateway
        from src.llm_gateway.gateway import READ_TOOLS
        messages = [{"role": "user", "content": req.message}]
        resp = None
        for _ in range(3):  # max 3 轮工具调用
            resp = gateway.chat(
                messages=messages, tools=READ_TOOLS,
                role=payload.get("db_role") or payload.get("role", "viewer"),   # 批11B：DB role（JWT 旧声明的工具面 24h 不缩问题，盲审 A P1-5）
                timeout=30, retries=0, caller="web_chat",
            )
            if resp is None:
                return {"reply": "LLM 返回空", "usage": {}}
            if not resp.tool_calls:
                break
            # 执行工具 + 结果回填（P1-4 闭环）
            messages.append({"role": "assistant", "content": resp.content or ""})
            for tc in resp.tool_calls:
                result = _execute_readonly_tool(tc["name"], tc.get("arguments", "{}"))
                messages.append({"role": "user", "content": f"[工具 {tc['name']} 结果] {result}"})
        return {"reply": resp.content or "（LLM 无响应，请检查 API key）", "usage": resp.usage}
    except Exception as e:
        return {"reply": f"（LLM 暂不可用: {e}）", "usage": {}}


def _execute_readonly_tool(tool_name: str, args: str) -> str:
    """执行只读工具，返回结果文本（P1-4 LLM 工具闭环）。

    args 预留：当前 readonly 工具均无参，未来参数化工具消费 args 时再解析。
    """
    try:
        if tool_name == "query_risk_state":
            from src.risk_control import RiskControl
            rc = RiskControl.get()
            return f"熔断: {rc.is_halted()}, 原因: {rc.halt_reason()}"
        elif tool_name == "get_astock_analysis":
            from src.astock_analysis import DailySelectionEngine
            import json as _json
            if isinstance(args, str):
                try:
                    _a = _json.loads(args) or {}
                except (ValueError, TypeError):
                    _a = {}   # 复审 P1-1：非法 JSON 回退全市场，不落外层 except
            else:
                _a = args if isinstance(args, dict) else {}
            sym = str(_a.get("symbol") or "").strip()
            results = DailySelectionEngine(top_n=5).run(symbol=sym or None)
            items = [{"symbol": r.symbol, "rating": r.rating, "score": r.score} for r in results]
            if sym:   # 复审 P1-2：按标的附 conclusion，与 handlers/astock_selection 同口径
                items = [{**it, "conclusion": getattr(r, "conclusion", "")}
                         for it, r in zip(items, results)]
            return str(items)
        elif tool_name == "query_position":
            with get_conn() as conn:
                cur = conn.execute(
                    "SELECT DISTINCT ON (a.account_code) a.account_code, a.total_value, e.name "
                    "FROM account_snapshot a JOIN trade_interface e ON e.code=a.account_code "
                    "ORDER BY a.account_code, a.ts DESC")
                rows = cur.fetchall()
            if not rows:
                return "无持仓数据"
            return "总资产（按交易账号）: " + "; ".join(
                f"{r[2] or r[0]}: {float(r[1]) if r[1] else 0}" for r in rows)
        elif tool_name == "query_pnl":
            with get_conn() as conn:
                cur = conn.execute(
                    "SELECT DISTINCT ON (a.account_code) a.account_code, a.total_value, a.daily_pnl, a.initial_capital, e.name "
                    "FROM account_snapshot a JOIN trade_interface e ON e.code=a.account_code "
                    "ORDER BY a.account_code, a.ts DESC")
                rows = cur.fetchall()
            if not rows:
                return "无盈亏数据"
            return "盈亏（按交易账号）: " + "; ".join(
                f"{r[4] or r[0]}: 总资产{float(r[1]) if r[1] else 0}, 今日盈亏{float(r[2]) if r[2] else 0}, 初始资金{float(r[3]) if r[3] else 0}"
                for r in rows)
        elif tool_name == "query_strategy_status":
            with get_conn() as conn:
                cur = conn.execute("SELECT id, name, enabled FROM strategy_config ORDER BY id")
                rows = cur.fetchall()
            return str([{"id": r[0], "name": r[1], "enabled": r[2]} for r in rows])
        return f"工具 {tool_name} 未实现"
    except Exception as e:
        return f"工具执行失败: {e}"


# ——— WS 流式聊天 ———


@router.websocket("/ws/chat")
async def ws_chat(ws: WebSocket, token: str = Query(None)):
    """WS 流式聊天（P0-8/P2 修复：ws 注解补齐；token 支持 query 或首帧 {"type":"auth","token"}
    双通道——前端 AIChat 发首帧 auth 不带 query，原契约只认 query 导致流式握手必败静默降级 POST）。"""
    from ..auth import verify_jwt
    await ws.accept()
    if not token:
        # 首帧认证（5s 超时防挂连接）
        try:
            first = await asyncio.wait_for(ws.receive_json(), timeout=5)
            if first.get("type") == "auth":
                token = first.get("token")
        except Exception:
            token = None
    try:
        payload = verify_jwt(token or "")
    except Exception:
        await ws.close(code=4001, reason="token 无效")
        return
    role = payload.get("db_role") or payload.get("role", "viewer")   # 批27-11：对齐 POST 面批11B（降级/改组即时生效）
    from src.llm_gateway.gateway import gateway
    try:
        while True:
            data = await ws.receive_json()
            messages = data.get("messages", [])
            async for chunk in gateway.chat_stream(messages, role=role, caller="web_chat"):
                await ws.send_text(chunk)
            await ws.send_text("[DONE]")
    except Exception:  # 失败不阻断（fail-open 降级）  # noqa: S110
        pass


@router.websocket("/ws/market")
async def ws_market(ws: WebSocket, token: str = Query(...)):
    """P3-18 WS 行情推送（占位，实盘后推送实时行情）。
    P0-8：ws 参数缺 WebSocket 注解时被当 query 参数--accept() 对 str 调用必炸。"""
    from ..auth import verify_jwt
    try:
        verify_jwt(token)   # 仅验证有效性（异常=token 无效），不消费 payload 内容
    except Exception:
        await ws.close(code=4001, reason="token 无效")
        return
    await ws.accept()
    try:
        while True:
            await ws.send_json({"type": "ping", "msg": "行情 WS 待实盘数据接入"})
            await asyncio.sleep(30)
    except Exception:  # 失败不阻断（fail-open 降级）  # noqa: S110
        pass


# ——— LLM 模型配置（DB 化，Admin 管理） ———


@router.get("/api/llm-models")
def list_llm_models(payload: dict = Depends(require_perm("llm_config"))):
    """批50：position 接管 priority（拖拽行序=容灾链序）。"""
    with get_conn() as conn:
        cur = conn.execute("SELECT id, name, provider, model, api_key_encrypted, base_url, context_window, supports_tools, max_input_tokens, max_output_tokens, temperature, position, enabled FROM llm_model_config ORDER BY position, id")
        rows = cur.fetchall()
    return [{"id": r[0], "name": r[1], "provider": r[2], "model": r[3], "has_key": bool(r[4]), "base_url": r[5], "context_window": r[6], "supports_tools": r[7], "max_input_tokens": r[8], "max_output_tokens": r[9], "temperature": r[10], "position": r[11], "enabled": r[12]} for r in rows]


@router.post("/api/llm-models")
def create_llm_model(req: LLMModelReq, payload: dict = Depends(require_perm("llm_config"))):
    from src.quant_common.crypto import encrypt
    enc = encrypt(req.api_key) if req.api_key else ""
    with get_conn() as conn:
        cur = conn.execute(
            "INSERT INTO llm_model_config (name, provider, model, api_key_encrypted, base_url, context_window, supports_tools, max_input_tokens, max_output_tokens, temperature, position, enabled) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s, "
            "COALESCE((SELECT MAX(position) FROM llm_model_config), -1) + 1, %s) RETURNING id",   # 批50：position 追加末尾（批43/47 同款）
            (req.name, req.provider, req.model, enc, req.base_url, req.context_window, req.supports_tools, req.max_input_tokens, req.max_output_tokens, req.temperature, req.enabled))
        conn.commit()
    audit_log(payload["username"], "llm_model_create", detail=f"{req.provider}/{req.model}")
    from src.llm_gateway.gateway import gateway
    gateway.reload_models()   # 批50 顺手修既有 bug：create 原缺 reload（新建首条模型网关空列表直到下次编辑）
    return {"id": cur.fetchone()[0]}


@router.post("/api/llm-models/reorder")   # 批50：路由前移防 {mid} int 遮蔽（批43 P0-3 教训）
def llm_models_reorder(body: dict = Body(...), payload: dict = Depends(require_perm("llm_config"))):
    """拖拽重排（批43/47 同款）：全量 id 数组→单事务按下标重编号 position=0..n-1；
    行序即容灾链序（网关 N 行链迭代序）。"""
    ids = body.get("ids")
    if not isinstance(ids, list) or not all(isinstance(i, int) for i in ids):
        raise ApiError(400, "BAD_PARAM", "ids 须为整数数组")
    with get_conn() as conn:
        cur = conn.execute("SELECT id FROM llm_model_config")
        existing = {r[0] for r in cur.fetchall()}
        if set(ids) != existing or len(ids) != len(existing):
            raise ApiError(400, "BAD_PARAM", "ids 必须等于当前全部模型 id（全量序列——防并发丢行）")
        for pos, rid in enumerate(ids):
            conn.execute("UPDATE llm_model_config SET position=%s, updated_at=now() WHERE id=%s", (pos, rid))
        conn.commit()
    audit_log(payload["username"], "llm_model_reorder", detail=f"order={ids}")
    from src.llm_gateway.gateway import gateway
    gateway.reload_models()   # 行序即链序——即时生效
    return {"ok": True}


@router.post("/api/llm-models/{mid}")
def update_llm_model(mid: int, req: LLMModelReq, payload: dict = Depends(require_perm("llm_config"))):
    from src.quant_common.crypto import encrypt
    enc = encrypt(req.api_key) if req.api_key else None
    with get_conn() as conn:
        if enc is not None:
            conn.execute("UPDATE llm_model_config SET name=%s, provider=%s, model=%s, api_key_encrypted=%s, base_url=%s, context_window=%s, supports_tools=%s, max_input_tokens=%s, max_output_tokens=%s, temperature=%s, enabled=%s, updated_at=now() WHERE id=%s",
                (req.name, req.provider, req.model, enc, req.base_url, req.context_window, req.supports_tools, req.max_input_tokens, req.max_output_tokens, req.temperature, req.enabled, mid))
        else:
            conn.execute("UPDATE llm_model_config SET name=%s, provider=%s, model=%s, base_url=%s, context_window=%s, supports_tools=%s, max_input_tokens=%s, max_output_tokens=%s, temperature=%s, enabled=%s, updated_at=now() WHERE id=%s",
                (req.name, req.provider, req.model, req.base_url, req.context_window, req.supports_tools, req.max_input_tokens, req.max_output_tokens, req.temperature, req.enabled, mid))
        conn.commit()
    audit_log(payload["username"], "llm_model_update", detail=f"id={mid}")
    from src.llm_gateway.gateway import gateway
    gateway.reload_models()
    return {"id": mid}


@router.delete("/api/llm-models/{mid}")
def delete_llm_model(mid: int, payload: dict = Depends(require_perm("llm_config"))):
    with get_conn() as conn:
        conn.execute("DELETE FROM llm_model_config WHERE id=%s", (mid,))
        conn.commit()
    audit_log(payload["username"], "llm_model_delete", detail=f"id={mid}")
    from src.llm_gateway.gateway import gateway
    gateway.reload_models()
    return {"id": mid}


@router.post("/api/llm-models/{mid}/test")
def test_llm_model(mid: int, payload: dict = Depends(require_perm("llm_config"))):
    from openai import OpenAI

    from src.quant_common.crypto import decrypt
    with get_conn() as conn:
        cur = conn.execute("SELECT api_key_encrypted, base_url, model FROM llm_model_config WHERE id=%s", (mid,))
        r = cur.fetchone()
    if not r or not r[0]:
        from fastapi import HTTPException
        raise HTTPException(400, "模型未配置 api_key")
    try:
        client = OpenAI(api_key=decrypt(r[0]), base_url=r[1], timeout=15)
        resp = client.chat.completions.create(model=r[2], messages=[{"role": "user", "content": "ping"}], max_tokens=5)
        return {"ok": True, "reply": resp.choices[0].message.content}
    except Exception as e:
        return {"ok": False, "error": str(e)}


# ——— LLM 用量 ——


_LLM_USAGE_CACHE: dict = {}   # 批126p：日粒度聚合 60s 进程缓存（全表三扫实测 1.6s；
                              # 日粒度数据 60s 内「今日」计数变化无感知，快照语义无损）

@router.get("/api/llm-usage/series")
def llm_usage_series(payload: dict = Depends(require_perm("read"))):
    """批50 起/批54 终态(用户裁定:去两档只留日):每模型 {今日汇总+日粒度全历史曲线(补零)}。
    provider+model 双键;左界=数据 min(从有数据时刻起)。原 hour 档/48h 固定窗均退役。"""
    import time as _time
    now = _time.time()
    if now - _LLM_USAGE_CACHE.get("ts", 0) < 60:
        return _LLM_USAGE_CACHE["payload"]
    with get_conn() as conn:
        cur = conn.execute("""
            SELECT provider, model, count(*),
                   COALESCE(sum(input_tokens+output_tokens),0),
                   CASE WHEN count(*)>0 THEN round(sum(CASE WHEN success THEN 1 ELSE 0 END)*100.0/count(*),1) ELSE 0 END
            FROM llm_usage WHERE (ts AT TIME ZONE 'Asia/Shanghai')::date = (now() AT TIME ZONE 'Asia/Shanghai')::date
            GROUP BY provider, model
        """)
        today = {(r[0], r[1]): {"calls": r[2], "tokens": int(r[3]), "success_rate": float(r[4])}
                 for r in cur.fetchall()}
        cur = conn.execute("""
            SELECT provider, model, date_trunc('day', ts AT TIME ZONE 'Asia/Shanghai') AS bucket,
                   count(*), COALESCE(sum(input_tokens+output_tokens),0)
            FROM llm_usage
            GROUP BY provider, model, bucket ORDER BY bucket
        """)
        series = {}
        for prov, model, b, calls, tokens in cur.fetchall():
            series.setdefault((prov, model), []).append(
                {"ts": b.strftime("%Y-%m-%d"), "calls": calls, "tokens": int(tokens)})
        cur = conn.execute("""
            SELECT to_char(gs, 'YYYY-MM-DD') FROM generate_series(
                COALESCE((SELECT date_trunc('day', min(ts) AT TIME ZONE 'Asia/Shanghai') FROM llm_usage), (now() AT TIME ZONE 'Asia/Shanghai')::date),
                date_trunc('day', now() AT TIME ZONE 'Asia/Shanghai'), '1 day') gs
        """)
        grid = [r[0] for r in cur.fetchall()]
    models = []
    for prov, model in set(today) | set(series):
        pts = {p["ts"]: p for p in series.get((prov, model), [])}
        models.append({"provider": prov, "model": model,
                       "today": today.get((prov, model), {"calls": 0, "tokens": 0, "success_rate": 100.0}),
                       "series": [{"ts": ts, "calls": pts[ts]["calls"] if ts in pts else 0,
                                   "tokens": pts[ts]["tokens"] if ts in pts else 0} for ts in grid]})
    models.sort(key=lambda m: -m["today"]["calls"])
    out = {"models": models}
    _LLM_USAGE_CACHE["ts"] = now
    _LLM_USAGE_CACHE["payload"] = out
    return out



# ——— A 股分析 ———


@router.get("/api/astock/selection")
def astock_selection(date: str = "", payload: dict = Depends(require_perm("read"))):
    """当日选股结果（横截面：一档表全市场一次 SQL）。date=YYYYMMDD 历史截面。"""
    import re

    from src.astock_analysis import DailySelectionEngine
    if date and not re.fullmatch(r"\d{8}", date):
        raise ApiError(400, "PARAM_INVALID", "date 需为 YYYYMMDD")
    engine = DailySelectionEngine(top_n=20)
    results = engine.run(trade_date=date or None)
    return [{"symbol": r.symbol, "vt_symbol": r.vt_symbol, "score": r.score,
             "rating": r.rating, "support": r.support, "resistance": r.resistance,
             "conclusion": r.conclusion} for r in results]
