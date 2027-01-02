"""M14 工具注册表与通道能力矩阵（D35 P0-4，层2 唯一可执行声明）。

- TOOLS：工具名 → 风险层（M04 字面量）/权限键（M03 派生符号校验）/MCP input_schema；
- CHANNEL_CAPABILITIES：与 SessionAnchor.channel 同源的原始 channel 串 → 通道能力与群聊只读钳；
- TOOLS_DIGEST_TTL：tools_digest 有效期秒数唯一可执行声明常量（L2 只引用常量名）。

枚举字面量导入 M04，权限键取值校验 M03 派生符号；零 SQL、零 crypto、零业务流程。
"""
from __future__ import annotations

from dataclasses import dataclass

from src.data_platform import agent_event_vocab as vocab
from src.data_platform.perm_registry import API_PERM_KEYS

# tools_digest 有效期秒数唯一可执行声明
TOOLS_DIGEST_TTL: int = 300

# 只读工具唯一声明：风险层 l0_read；权限键取 M03 派生符号
TOOLS: dict[str, dict] = {
    # 持仓/盈亏属财务面数据，与核心 _filter_tools 的 live_control 档位对齐，
    # 避免 M14/M16 放行后核心二次裁剪造成工具集漂移（核心 frozen、M13 永不传 perms）。
    "query_position": {
        "risk_tier": vocab.TOOL_RISK_TIERS[0],
        "perm": "live_control",
        "description": "查当前持仓",
        "input_schema": {"type": "object", "properties": {}, "required": []},
    },
    "query_pnl": {
        "risk_tier": vocab.TOOL_RISK_TIERS[0],
        "perm": "live_control",
        "description": "查盈亏",
        "input_schema": {"type": "object", "properties": {"from": {"type": "string"}}, "required": []},
    },
    "query_strategy_status": {
        "risk_tier": vocab.TOOL_RISK_TIERS[0],
        "perm": "read",
        "description": "查策略运行状态",
        "input_schema": {"type": "object", "properties": {"id": {"type": "string"}}, "required": []},
    },
    "query_risk_state": {
        "risk_tier": vocab.TOOL_RISK_TIERS[0],
        "perm": "read",
        "description": "查风控状态",
        "input_schema": {"type": "object", "properties": {}, "required": []},
    },
    "get_astock_analysis": {
        "risk_tier": vocab.TOOL_RISK_TIERS[0],
        "perm": "strategy_control",
        "description": "查 A 股研判结论",
        "input_schema": {"type": "object", "properties": {"symbol": {"type": "string"}}, "required": []},
    },
}

for _name, _spec in TOOLS.items():
    if _spec["risk_tier"] not in vocab.TOOL_RISK_TIERS:
        raise ValueError(f"M14 工具风险层非法: {_name}")
    if _spec["perm"] not in API_PERM_KEYS:
        raise ValueError(f"M14 工具权限键非法: {_name}")


@dataclass(frozen=True)
class ChannelCapability:
    """通道能力声明：raw channel 串 → 类别、可用工具、群聊只读钳与卡片/身份锚开关。"""
    channel_kind: str
    tools: frozenset[str]
    group_readonly: bool = False
    interactive_cards: bool = False
    identity_anchor: bool = False


_READONLY_TOOLS = frozenset(TOOLS)
_WEB_TOOLS = _READONLY_TOOLS

CHANNEL_CAPABILITIES: dict[str, ChannelCapability] = {
    "web": ChannelCapability(vocab.CHANNEL_KINDS[0], _WEB_TOOLS, False, False, False),
    "im_bot": ChannelCapability(vocab.CHANNEL_KINDS[1], _READONLY_TOOLS, False, True, True),
    "feishu_group": ChannelCapability(vocab.CHANNEL_KINDS[1], _READONLY_TOOLS, True, True, True),
    "dingtalk": ChannelCapability(vocab.CHANNEL_KINDS[2], _READONLY_TOOLS, False, False, True),
    "dingtalk_group": ChannelCapability(vocab.CHANNEL_KINDS[2], _READONLY_TOOLS, True, False, True),
    "wecom": ChannelCapability(vocab.CHANNEL_KINDS[3], _READONLY_TOOLS, False, False, True),
    "wecom_group": ChannelCapability(vocab.CHANNEL_KINDS[3], _READONLY_TOOLS, True, False, True),
}

for _channel, _cap in CHANNEL_CAPABILITIES.items():
    if _cap.channel_kind not in vocab.CHANNEL_KINDS:
        raise ValueError(f"M14 通道类别非法: {_channel}")
    if not _cap.tools <= _READONLY_TOOLS:
        raise ValueError(f"M14 通道工具越界: {_channel}")


def authorized_tools(perms: set[str], channel: str, *, group_readonly: bool = False) -> list[str]:
    """按 M03 权限集与 M14 通道能力钳取已授权工具集（按工具名排序，供 M02.tools_hash 单源推导）。"""
    cap = CHANNEL_CAPABILITIES.get(channel)
    if cap is None:
        return []
    allowed = cap.tools
    if group_readonly or cap.group_readonly:
        allowed = allowed & _READONLY_TOOLS
    return sorted(name for name in allowed if TOOLS[name]["perm"] in perms)
