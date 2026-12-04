"""IM 通用消息处理链（批13 抽取，自 feishu_client.process_message_async 平台无关化）。

职责：首见留痕 → 身份解析（per-bot，fail-closed）→ LLM 网关工具 loop → 回复。
平台差异全部经参数注入：
- reply: Callable[[str], bool]  文本回复（截断规则由各平台闭包自理——B-P2-2/A-P2-6）
- confirm_card: Callable[[tool, args], None] | None  操作确认卡片；None=降级文本拒答
  （读类执行完再拒答操作类，与飞书"发卡后 return"行为对齐——A-P2-2）
- chat_type: 'p2p' | 'group'（runner 侧归一：飞书 p2p / 钉钉 '1' / 企微 'single'——B-P2-3）

批13 五轮：绑定机制全平台取消——自有 bot 由 resolve owner 直通，无平台特例。
"""
from __future__ import annotations

import logging

logger = logging.getLogger("im_bot.handlers")



def _get_max_tool_turns() -> int:
    """从 system_config 表读取 LLM 最大工具调用轮次，默认 5。"""
    try:
        from src.data_platform.db import get_conn
        with get_conn() as conn:
            cur = conn.execute("SELECT value FROM system_config WHERE key='llm_max_tool_turns'")
            row = cur.fetchone()
            if row:
                return int(row[0])
    except Exception:  # 失败不阻断（fail-open 降级）  # noqa: S110
        pass
    return 5


def execute_read_tool(name: str, args: dict, allowed: set | None = None, role: str = "analyst") -> str:
    """执行读类工具（直接查询，无副作用）。操作类走 execute_confirmed_tool（用户确认后）。
    （批13 自 feishu_client 随迁——内容平台无关，留原地会让通用层反向依赖平台实现，A-P2-4）"""
    try:
        # 批210：LLM tool_call 的 arguments 是 JSON 字符串（OpenAI 契约），
        # 直传 dict 仅为兼容旧调用——统一解析，避免 str.get 崩掉所有带参工具。
        import json as _json
        if isinstance(args, str):
            try:
                args = _json.loads(args) or {}
            except (ValueError, TypeError):
                args = {}
        if not isinstance(args, dict):
            args = {}
        if allowed is not None and name not in allowed:
            return f"工具 {name} 本轮未授权"
        if name == "query_risk_state":
            from src.risk_control import RiskControl
            rc = RiskControl.get()
            state = "熔断" if rc.is_halted() else "正常"
            return f"风控状态: {state}; 原因: {rc.halt_reason() or '无'}"
        if name == "query_strategy_status":
            from src.data_platform.db import get_conn
            with get_conn() as conn:
                cur = conn.execute("SELECT id, enabled, backtest_verified FROM strategy_config ORDER BY id")
                rows = cur.fetchall()
            if not rows:
                return "无策略配置"
            return "策略状态: " + "; ".join(
                f"{r[0]}({'启' if r[1] else '停'}/{'已验' if r[2] else '未验'})" for r in rows)
        if name == "query_position":
            from src.data_platform.config_store import exposure_snapshots
            snaps = exposure_snapshots()
            if not snaps:
                return "无持仓数据"
            return "持仓市值（按交易账号）: " + "; ".join(
                f"{acct}: {float(v.get('pos_value') or 0):.2f}"
                for acct, v in sorted(snaps.items()))
        if name == "query_pnl":
            from src.data_platform.config_store import exposure_snapshots
            snaps = exposure_snapshots()
            items = [(acct, v["snap"]) for acct, v in sorted(snaps.items()) if v.get("snap")]
            if not items:
                return "无盈亏数据"
            return "当日盈亏（按交易账号）: " + "; ".join(
                f"{acct}: {float(pnl or 0):+.2f}（总资产 {float(tv or 0):.2f}）"
                for acct, (tv, pnl, _ts) in items)
        if name == "get_astock_analysis":
            # 批211：个股 AI 研判（非全市场选股）——与网页 /stock/{symbol}/analyze 同源
            from src.astock_analysis.stock_ai import (
                LLMUnavailable, SymbolNotFound, analyze_stock_text,
            )
            sym = str(args.get("symbol") or "").strip()
            if not sym:
                return "请告诉我要研判的标的（如 603118 或 共进股份）"
            try:
                text = analyze_stock_text(sym, role=role, caller="im_astock_analysis")
            except SymbolNotFound:
                return f"未识别标的 {sym}"
            except LLMUnavailable as e:
                return f"研判暂不可用: {e}"
            return text[:2000] + ("\n（完整分析见网页个股详情页）" if len(text) > 2000 else "")
        return f"工具 {name} 未实现"
    except Exception as e:
        return f"工具 {name} 执行失败: {e}"


def handle_incoming(provider: str, bot_id: int, im_user_id: str, text: str,
                    reply, chat_type: str, *, confirm_card=None) -> None:
    """平台无关消息处理（在调用方线程里跑——runners 各自起线程）。

    chat_type（'p2p'|'group' 归一）：预留参数——群聊场景化文案/档位控制启用时接线。"""
    # 五轮：首见留痕退役（绑定取消——无待绑定列表可填）
    from src.im_bot.users import resolve_im_identity
    identity = resolve_im_identity(im_user_id, bot_id)
    if not identity:
        # 五轮：绑定机制取消——自有 bot 由 resolve owner 直通，走不到这里的是账号停用等罕见兜底。
        # 平台公共 bot 已迁移归 admin（0073），此分支基本不可达；文案按账号问题处理。
        reply("你的账号当前已停用或不可用，恢复后即可对话。")
        return
    role = identity["role"]
    perms = identity["perms"]
    # 批27-7（用户裁定·群聊限只读）：群聊 perms 钳为 {"read"}——gateway._filter_tools 按 perms
    # 重建工具集，LLM 根本看不到操作工具（不在 tool_calls 层反复尝试烧轮次）；操作确认仅私聊
    # （自有 bot 进群后任何群成员 @bot ≠ owner 全权限——放大面收口，私聊面五轮裁定不变）
    is_group = (chat_type == "group")
    if is_group:
        perms = {"read"}

    try:
        from src.llm_gateway.gateway import gateway
        from src.llm_gateway.gateway import OPERATIONAL_TOOLS
        operational_names = {t.name for t in OPERATIONAL_TOOLS}
        # 本轮工具放行集（gateway 内部按 perms 过滤的同一份）—执行前校验，
        # 防 LLM 幻觉造出未授权的工具调用（双盲审 A-P1-2）。
        allowed_names = {t["function"]["name"] for t in gateway._filter_tools(role, None, perms)}
        messages = [{"role": "user", "content": text}]
        resp = None
        max_turns = _get_max_tool_turns()
        for _ in range(max_turns):
            # caller 参数化（批13 A-P2-1/B-P2-1 双判，arch-19 §4）：审计/观测记真实平台
            # 批29-1（P0）：tools=None=纯按 perms 档位过滤——批13 起 tools=READ_TOOLS 硬编码
            # 与 _filter_tools 交集规则叠加，操作工具永远进不了 LLM 工具集（27-4 真机测试根因）。
            # 群聊安全由 27-7 perms 钳 {read} 保证；viewer/零权限用户档位不变。
            resp = gateway.chat(messages, role=role, tools=None, caller=provider, perms=perms)
            if not resp.tool_calls:
                break
            messages.append({"role": "assistant", "content": resp.content or "",
                             "tool_calls": [{"id": tc["id"], "type": "function",
                                             "function": {"name": tc["name"],
                                                          "arguments": tc.get("arguments", "{}")}}
                                            for tc in resp.tool_calls]})
            has_operational = False
            for tc in resp.tool_calls:
                if tc["name"] in operational_names:
                    if is_group:
                        # 兜底（perms 钳制后的幻觉残余）：群聊不发卡不执行——文案师 A 候选（批27-4 落地）
                        reply("群里只能查询，不能执行操作。需要急停、恢复交易或启停策略，请单独私聊我。")
                        return
                    if confirm_card is not None:
                        confirm_card(tc["name"], tc.get("arguments", {}))
                    has_operational = True
                else:
                    result = execute_read_tool(tc["name"], tc.get("arguments", {}), allowed=allowed_names, role=role)
                    messages.append({"role": "tool", "tool_call_id": tc["id"], "content": result})
            if has_operational:
                if confirm_card is None:
                    # 降级（钉钉/企微 MVP，方案 §2.3）：读类已执行完，操作类文本拒答（与飞书"发卡 return"对齐）
                    reply("聊天里目前只能查询，不能执行操作。停止策略、熔断这类操作，请到网页端完成。")
                return  # 操作类等用户确认（或已降级拒答），不继续 loop
        if resp and resp.content:
            reply(resp.content)
        else:
            reply("刚才没有生成回答，请把消息重新发一遍")
    except Exception as e:
        logger.error("%s 消息处理失败: %s", provider, e)
        reply("处理出了点问题，这条没有成功。请稍后重发一遍；若一直失败，请联系管理员")   # 文案师：异常原文只进日志不进用户面
