"""批55-0:供应商能力查询与 ⊆ 校验(数据层——可向下 import quant_common 词表)。

能力真源=代码(adapter.capabilities sync_id 串,经 SYNC_ID_CAP_MAP 归一为能力集 token);
配置列恒为「用户启用子集」——55a 端点写侧校验+启动/GET 漂移告警共用本函数。

接口三分类维（data_source / market_interface / trade_interface）——写侧声明能力须 ⊆ 该接口类型能力集。
"""
from __future__ import annotations

from src.quant_common.markets import NON_DATA_PROVIDERS, SYNC_ID_CAP_MAP


def provider_capabilities(provider: str) -> set[str]:
    """供应商的代码层能力集(sync_id 归一+无 adapter 通道直标)。"""
    from src.data_platform.adapters.base import _ADAPTERS
    cls = _ADAPTERS.get(provider)
    if cls is not None:
        return {SYNC_ID_CAP_MAP.get(c, c) for c in getattr(cls, "capabilities", set())}
    return set(NON_DATA_PROVIDERS.get(provider, set()))


def check_capability_subset(provider: str, declared: set[str]) -> tuple[bool, str]:
    """配置声明能力 ⊆ 代码能力?(ok, 越集说明)。"""
    code_caps = provider_capabilities(provider)
    excess = set(declared) - code_caps
    if excess:
        return False, f"{provider} 代码能力集 {sorted(code_caps)} 不含 {sorted(excess)}——配置能力须为启用子集"
    return True, ""


# ——— 接口三分类维（2026-11-22：能力大类 = 接口类型）———
_KIND2IFACE = {"ds": "data_source", "md": "market_interface", "td": "trade_interface"}


def iface_capabilities(kind: str) -> set[str]:
    """接口类型的能力集。kind 接受 ds/md/td 或 IFACE_* 值；未知=空集（上层另判）。"""
    from src.quant_common.markets import IFACE_CAPS
    key = _KIND2IFACE.get(kind, kind)
    return set(IFACE_CAPS.get(key, ()))


def iface_kinds_of(provider: str) -> set[str]:
    """provider 覆盖的接口类型集合（XTP={market_interface, trade_interface}；无数据）。

    按三分类返回**集合**——一个 provider 可同时是行情实体和交易实体。
    """
    import src.data_platform.adapters  # noqa: F401 —— 导入即注册（_ADAPTERS 靠 import 副作用填充）
    from src.quant_common.markets import IFACE_CAPS
    caps = provider_capabilities(provider)
    if not caps:
        return set()
    return {k for k, allowed in IFACE_CAPS.items() if caps & set(allowed)}


def check_iface_capabilities(kind: str, declared: set[str]) -> tuple[bool, str]:
    """声明能力 ⊆ 该接口类型的能力集（写侧校验）。"""
    allowed = iface_capabilities(kind)
    excess = set(declared) - allowed
    if excess:
        return False, f"{sorted(excess)} 不属于「{kind}」能力集 {sorted(allowed)}——每行单一接口类型"
    return True, ""

# ——— 事件源级能力（批228）———
_PROVIDER_MANIFEST_MODULES = {
    "xtp": "src.providers.xtp.manifest",
    "emt_emq": "src.providers.emt.manifest",
    "binance_perp": "src.providers.binance_perp.manifest",
    "okx_perp": "src.providers.okx_perp.manifest",
}


def provider_event_sources(provider: str) -> set[str]:
    """provider 支持的事件源 token 集合（manifest.event_sources + 数据源 adapter 能力声明归一）。"""
    from src.quant_common.event_sources import normalize_source
    out: set[str] = set()
    mod_name = _PROVIDER_MANIFEST_MODULES.get(provider)
    if mod_name:
        try:
            import importlib
            mod = importlib.import_module(mod_name)
            for tok in getattr(mod.Manifest(), "event_sources", ()) or ():
                try:
                    out.add(normalize_source(tok))
                except ValueError:
                    pass
        except Exception:
            pass
    try:
        from src.data_platform.adapters.base import _ADAPTERS
        cls = _ADAPTERS.get(provider)
        if cls is not None:
            for d in getattr(cls, "capability_decls", []) or []:
                kind = getattr(d, "kind", None)
                if not kind:
                    continue
                try:
                    out.add(normalize_source(kind))
                except ValueError:
                    pass
    except Exception:
        pass
    return out


def _provider_of_interface_code(iface_code: str) -> str | None:
    from src.data_platform.db import get_conn
    with get_conn() as conn:
        for table in ("market_interface", "trade_interface", "data_source"):
            try:
                row = conn.execute(
                    f"SELECT provider FROM {table} WHERE code=%s", (iface_code,)).fetchone()
            except Exception:
                conn.rollback()
                continue
            if row and row[0]:
                return row[0]
    return None


def interface_event_sources(iface_code: str) -> set[str]:
    """按接口 code 解析 provider → 支持事件源集合（未知/无声明=空集 fail-closed）。"""
    provider = _provider_of_interface_code(iface_code)
    if not provider:
        return set()
    return provider_event_sources(provider)


def validate_event_sources(supported: set[str], required: set[str]) -> list[str]:
    return sorted(set(required) - set(supported))


def assert_event_sources_supported(required, *, md_code: str | None = None,
                                   account_code: str | None = None) -> None:
    """启动/任务能力校验：所需事件源不被实际接口支持则 fail-closed。"""
    from src.registry import UnsupportedCapability
    req = set(required or ())
    supported: set[str] = set()
    if md_code:
        supported |= interface_event_sources(md_code)
    if account_code:
        supported |= interface_event_sources(account_code)
    missing = validate_event_sources(supported, req)
    if missing:
        raise UnsupportedCapability(
            f"接口事件源能力不足：缺少 {missing}（md_code={md_code}, account_code={account_code}）")
