"""LLM 网关单测：token 限制 + 工具过滤（越权）+ 熔断半开。"""
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
import pytest


# ── token 限制（输入程序控制）──

def test_estimate_tokens(gateway):
    """字符 ×1.5：'你好' 2 字 -> 3"""
    assert gateway._estimate_tokens([{"role": "user", "content": "你好"}]) == 3

def test_estimate_tokens_empty(gateway):
    assert gateway._estimate_tokens([]) == 0

def test_truncate_no_limit(gateway):
    """max_input=None 不截断"""
    msgs = [{"role": "user", "content": "你好"}]
    assert gateway._truncate_messages(msgs, None) == msgs

def test_truncate_under_limit(gateway):
    """不超限原样返回"""
    msgs = [{"role": "user", "content": "你好"}]
    assert gateway._truncate_messages(msgs, 100) == msgs

def test_truncate_over_limit_single(gateway):
    """单条超限截断内容到 max*2//3=66"""
    msgs = [{"role": "user", "content": "a" * 1000}]
    r = gateway._truncate_messages(msgs, 100)
    assert len(r[0]["content"]) == 66

def test_truncate_keep_system_latest(gateway):
    """超限保留 system + 最新，删中间历史"""
    msgs = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "old1" * 100},
        {"role": "assistant", "content": "old2" * 100},
        {"role": "user", "content": "new"},
    ]
    r = gateway._truncate_messages(msgs, 50)
    roles = [m["role"] for m in r]
    assert "system" in roles
    assert r[-1]["content"] == "new"

def test_check_input_chars_ok(gateway):
    gateway._check_input_chars([{"role": "user", "content": "x" * 100}])

def test_check_input_chars_reject(gateway):
    """超 50 万字符拒"""
    with pytest.raises(ValueError):
        gateway._check_input_chars([{"role": "user", "content": "x" * 500001}])


# ── 工具过滤（角色白名单 + 越权拒）──

def test_filter_viewer_read_only(gateway):
    tools = gateway._filter_tools("viewer", None)
    names = [t["function"]["name"] for t in tools]
    assert "query_position" not in names   # 批207：财务工具收口到 live_control
    assert "query_pnl" not in names
    assert "get_astock_analysis" not in names  # 批211：研判收口到 strategy_control
    assert "emergency_halt" not in names
    assert "risk_resume" not in names

def test_filter_viewer_cannot_override(gateway):
    """越权：viewer 传 emergency_halt 应被拒（交集空）"""
    from src.llm_gateway.gateway import Tool
    evil = [Tool(name="emergency_halt", description="", input_schema={})]
    assert gateway._filter_tools("viewer", evil) == []

def test_filter_empty_list_means_no_tools(gateway):
    """三档 analyze 踩到（2026-08-20）：[] = 显式无工具；None = 角色默认白名单。

    原 `if tools:` 把空列表意图无视 → LLM 看到工具集自发请求查询，非循环 chat 吐过渡语。
    """
    assert gateway._filter_tools("viewer", []) == []
    assert gateway._filter_tools("admin", []) == []
    assert gateway._filter_tools("viewer", None) != []   # None 语义不变

def test_filter_trader_no_halt_no_resume(gateway):
    """批 77 续（2026-10-01 用户裁定）：`halt` 与 `live_trading_control` 收回 admin 独占
    ⇒ trader **不再**有 `emergency_halt`（原钉 `assert "emergency_halt" in names` 按新裁定反转，
    非删除——保留「此处曾有过裁定」的痕迹）。trader 保留实盘面工具（live_control）。"""
    tools = gateway._filter_tools("trader", None)
    names = [t["function"]["name"] for t in tools]
    assert "emergency_halt" not in names, "halt 已收回 admin 独占（trader 不得有全站急停权）"
    assert "strategy_start" in names
    assert "risk_resume" not in names
    # 批 77：解冻/起停策略挂 live_control ⇒ trader 亦可（同实盘面档）
    assert "task_unfreeze" in names

def test_filter_trader_halt_requires_halt_key_not_trade(gateway):
    """批 77 续关键钉：`emergency_halt` 的放行键是 `halt` **而非** `trade`。

    修前条件 `"trade" in perms or "halt" in perms` 使任何能下单的角色连坐获得全站急停权
    ——halt 收回 admin 后该连坐必须断开，否则「收回」是假的：trader 仍有 trade ⇒ 仍有 halt。"""
    from src.llm_gateway.gateway import TRADER_TOOLS
    halt_tools = {t.name for t in TRADER_TOOLS}
    assert "emergency_halt" in halt_tools
    # 仅有 trade 不成 ⇒ 不放行
    names = {t["function"]["name"]
             for t in gateway._filter_tools("viewer", None, perms={"read", "trade"})}
    assert not (names & halt_tools), "只有 trade 键不应放行 emergency_halt（连坐已断）"
    # 有 halt 才放行
    names = {t["function"]["name"]
             for t in gateway._filter_tools("viewer", None, perms={"read", "halt"})}
    assert halt_tools <= names, "halt 键应放行 emergency_halt"

def test_filter_admin_has_resume(gateway):
    tools = gateway._filter_tools("admin", None)
    names = [t["function"]["name"] for t in tools]
    assert "risk_resume" in names
    assert "task_unfreeze" in names   # 批 76：解冻（live_control 档，admin/trader 皆可）
    assert "emergency_halt" in names  # 批 77 续：halt 收回 admin 独占 ⇒ admin 有

def test_filter_analyst_read_only(gateway):
    tools = gateway._filter_tools("analyst", None)
    names = [t["function"]["name"] for t in tools]
    assert "emergency_halt" not in names


# ── 熔断（closed/open/half_open）──

def test_circuit_closed(gateway):
    """未达 threshold 不熔断"""
    assert gateway._is_circuit_open("deepseek") is False

def test_circuit_open(gateway):
    """达 threshold(5) 熔断"""
    for _ in range(5):
        gateway._record_fail("deepseek")
    assert gateway._is_circuit_open("deepseek") is True

def test_circuit_half_open(gateway):
    """达 threshold + pause 过期 -> 半开放一个试探"""
    for _ in range(5):
        gateway._record_fail("deepseek")
    gateway._last_fail_time["deepseek"] = time.time() - gateway._failover_params()["cooldown_min"] * 60 - 1  # 批50：> cooldown（自适应读值——B-P1-2，原 301 硬编码对 30min 缺省恒 open）
    assert gateway._is_circuit_open("deepseek") is False  # 放试探
    assert gateway._half_open["deepseek"] is True
    assert gateway._is_circuit_open("deepseek") is True  # 半开中其他跳过

def test_circuit_reset_on_success(gateway):
    """试探成功 -> closed"""
    for _ in range(5):
        gateway._record_fail("deepseek")
    gateway._reset_fail("deepseek")
    assert gateway._is_circuit_open("deepseek") is False
    assert gateway._failed_counts["deepseek"] == 0

def test_circuit_half_open_fail_back_to_open(gateway):
    """半开试探失败 -> 回 open"""
    for _ in range(5):
        gateway._record_fail("deepseek")
    gateway._last_fail_time["deepseek"] = time.time() - gateway._failover_params()["cooldown_min"] * 60 - 1
    gateway._is_circuit_open("deepseek")  # 进半开
    gateway._record_fail("deepseek")  # 试探失败
    assert gateway._half_open["deepseek"] is False  # 回 open


def test_n_row_chain_third_model_tried(gateway):
    """批50 N 行链钉（方案 §三明列——盲审 A-P2-1）：三模型前两失败熔断，第三行被尝试。
    原实现 [primary, fallback] 二级硬编码=拖到第 3 行起永不参与（方案盲审 A-P1-1 实锤）。"""
    gateway._models = [
        {"id": i, "provider": f"p{i}", "model": f"m{i}", "api_key": "k", "base_url": "http://x",
         "context_window": 8192, "supports_tools": True, "max_input_tokens": None,
         "max_output_tokens": None, "temperature": None} for i in (1, 2, 3)
    ]
    tried = []

    class _Resp:
        content = "ok"
        usage = {}

    def fake_get_client(conf):
        tried.append(conf["id"])
        if conf["id"] < 3:
            raise RuntimeError("down")   # 前两行失败
        mc = MagicMock()
        mc.chat.completions.create.return_value = _Resp()
        return mc, conf["model"]

    with patch.object(gateway, "_get_client", side_effect=fake_get_client),          patch.object(gateway, "_parse_response", side_effect=lambda r: r),          patch.object(gateway, "_log_usage"),          patch.object(gateway, "_failover_params",
                      return_value={"cooldown_min": 30, "fail_threshold": 1, "retry_wait_s": 0, "_ts": 0}):
        resp = gateway._do_chat([{"role": "user", "content": "hi"}], [], 30, 0, caller="test")
    assert tried == [1, 2, 3] and resp.content == "ok"   # 第三行被尝试且成功（原二级硬编码下 3 号永不入列）


# ── D35 P0-3：核心结构化失败信号与旧链冻结 ──

def _signal_model(gateway):
    gateway._models = [{"id": 1, "provider": "p1", "model": "m1", "api_key": "k",
                        "base_url": "http://x", "max_input_tokens": None,
                        "max_output_tokens": None}]
    gateway._failed_counts.clear()
    gateway._last_fail_time.clear()
    gateway._half_open.clear()


def test_llmfailure_signal_serialization():
    from src.llm_gateway.gateway import LLMFailureSignal
    sig = LLMFailureSignal()
    assert sig.to_dict() == {"reason": "all_providers_unavailable",
                             "detail": "（所有 provider 不可用）"}


def test_chat_stream_signaled_single_failure_signal(gateway):
    import asyncio
    from src.llm_gateway.gateway import LLMFailureSignal
    _signal_model(gateway)
    async def _run():
        with patch.object(gateway, "_is_circuit_open", return_value=False), \
                patch("src.llm_gateway.gateway.AsyncOpenAI", side_effect=RuntimeError("down")), \
                patch.object(gateway, "_record_fail"), \
                patch.object(gateway, "_log_usage"):
            return [x async for x in gateway.chat_stream_signaled(
                [{"role": "user", "content": "hi"}], caller="test")]
    items = asyncio.run(_run())
    assert len(items) == 1 and isinstance(items[0], LLMFailureSignal)


def test_legacy_chat_stream_frame_frozen(gateway):
    import asyncio
    _signal_model(gateway)
    async def _run():
        with patch.object(gateway, "_is_circuit_open", return_value=False), \
                patch("src.llm_gateway.gateway.AsyncOpenAI", side_effect=RuntimeError("down")), \
                patch.object(gateway, "_record_fail"), \
                patch.object(gateway, "_log_usage"):
            return [x async for x in gateway.chat_stream(
                [{"role": "user", "content": "hi"}], caller="test")]
    assert asyncio.run(_run()) == ["（所有 provider 不可用）"]


def test_success_stream_has_no_failure_signal(gateway):
    import asyncio
    from src.llm_gateway.gateway import LLMFailureSignal

    class _Chunk:
        def __init__(self, content, usage=None):
            self.choices = [SimpleNamespace(delta=SimpleNamespace(content=content))]
            self.usage = usage

    class _FakeCompletions:
        async def create(self, **kwargs):
            async def _gen():
                yield _Chunk("hello")
            return _gen()

    class _FakeClient:
        chat = SimpleNamespace(completions=_FakeCompletions())

    _signal_model(gateway)
    async def _run():
        with patch.object(gateway, "_is_circuit_open", return_value=False), \
                patch("src.llm_gateway.gateway.AsyncOpenAI", return_value=_FakeClient()), \
                patch.object(gateway, "_reset_fail"), \
                patch.object(gateway, "_log_usage"):
            signaled = [x async for x in gateway.chat_stream_signaled(
                [{"role": "user", "content": "hi"}], caller="test")]
            legacy = [x async for x in gateway.chat_stream(
                [{"role": "user", "content": "hi"}], caller="test")]
            return signaled, legacy
    items, legacy = asyncio.run(_run())
    assert items == ["hello"] and not any(isinstance(x, LLMFailureSignal) for x in items)
    assert legacy == ["hello"]


def test_chat_additive_failure_signal(gateway):
    from src.llm_gateway.gateway import LLMFailureSignal
    _signal_model(gateway)
    with patch.object(gateway, "_is_circuit_open", return_value=False), \
            patch.object(gateway, "_get_client", side_effect=RuntimeError("down")), \
            patch.object(gateway, "_record_fail"), \
            patch.object(gateway, "_log_usage"), \
            patch.object(gateway, "_failover_params",
                         return_value={"cooldown_min": 30, "fail_threshold": 5,
                                       "retry_wait_s": 0, "_ts": 0}):
        resp = gateway.chat([{"role": "user", "content": "hi"}], retries=0, caller="test")
    assert resp.content == "" and resp.usage == {"error": "所有 provider 不可用"}
    assert isinstance(resp.failure, LLMFailureSignal)

