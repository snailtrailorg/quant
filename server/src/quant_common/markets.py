"""批55-0:市场/交易所/品类/能力 维度注册表(全系统单源——批33b perm_registry 同模式)。

概念立法(2026-09-19 用户终裁方案一 v2; D25 v2 2026-09-25 能力集重构):
- 行的边界=账号(连接身份);列的语义=能力集;配置页签=能力筛选(D25:页签合并为单列表)
- 能力真源=DataKind(contract.py 27 词);能力集=派生归类视图(KIND_CAP_CLASS 单源映射,
  非独立建模);配置列恒为「用户启用子集」(写侧校验 ⊆)
- 词表三层(D25):代码层 sync_id(品类×粒度复合串) → DataKind(细粒度能力) → 能力集 token(5 类)
- token 立法:trading 保词(**能力集 token 名不动**);批 83a 拆表后 `'trading' = ANY(capabilities)`
  域谓词在表层面退役(域=表,见 DOMAIN_* 段)——只剩能力集校验用途
- daily/minute/snapshot/quote 四旧词退役(SQL 消费唯 routing._CAP_KIND_ALIASES 一处随派生表重写)
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

# MarketSpec（批 66c，D26 §3.2 纯数据声明——骨架层；market_hours/market_session 表=运营真源不变）：
#   trading_day_anchor：交易日翻转锚（natural=自然日〔A 股 C4 跨日清累计〕/utc0/night_open——期货夜盘预留）
#   sessions_skeleton：时段骨架（列表=日盘分段 [(open,close)...]；"24x7"=全天候）——session.py 无配置
#     fallback 与 worker ts 缺口检测的段判定单源；精确到分钟/节假日归 market_session 表
#   channels：数据通道旋钮（per-market stream_maxlen 上界——hub STREAM_MAXLEN 缺省同源）
#   flush_policy：分钟桶收口策略（three_window=A股三窗 finalize〔11:29/14:59/15:01〕；
#     stale_5min=加密每 5 分钟 flush_stale）——hub main._flush 消费点注释挂靠此声明（值不动）
MARKETS: dict[str, dict] = {
    "astock": {"name_zh": "A股", "timezone": "+08:00",
               "trading_day_anchor": "natural",
               "session_id": "astock_main", "calendar": "trade_cal",
               "calendar_exchange": "SSE", "anchor": "15:00",
               "sessions_skeleton": [("09:31", "11:30"), ("13:01", "15:00")],
               "channels": {"bar": {"stream_maxlen": 5000}},
               "flush_policy": "three_window"},
    "crypto": {"name_zh": "加密", "timezone": "UTC",
               "trading_day_anchor": "utc0",
               "session_id": "crypto_247", "calendar": "none",
               "calendar_exchange": "", "anchor": "00:00",
               "sessions_skeleton": "24x7",
               "channels": {"bar": {"stream_maxlen": 5000}},
               "flush_policy": "stale_5min"},
}


# 执行策略默认 5 键声明（批235 / 方案 §3.1、批241 §11.3 B；单源，不在策略/引擎写市场名分支）：
#   deferred_policy：auto 判定闭市时采用的市场默认延迟策略
#   vwap_minutes：MarketSpec 声明的默认窗口分钟数（仅喂 MarketSpec.default_vwap_minutes，
#     与 execution_rules 的规则键 exec_vwap_min 不是同一口径——后者两市场公共默认恒 5）
#   t_plus：InstrumentSpec.t_plus 不可用时的市场兜底声明（非品种真源；T+0 转债/基金以品种声明为准）
#   volume_type / order_validity：市场默认下单规则（由 execution_rules._market_defaults 派生）
MARKET_EXECUTION_DEFAULTS: dict[str, dict] = {
    "astock": {"deferred_policy": "next_vwap", "vwap_minutes": 5, "t_plus": 1,
               "volume_type": "SHARES", "order_validity": "DAY"},
    "crypto": {"deferred_policy": "immediate", "vwap_minutes": 0, "t_plus": 0,
               "volume_type": "PERCENT", "order_validity": "GTC"},
}
DEFAULT_MARKET = "astock"

# 分钟 bar 时间戳单源方言（批242 U-4，与 A03:182-183 / sessions_skeleton / databus._is_slot 一致）：
# end-slot = 分钟末标注，A 股 09:31..15:00（240 根/日）；09:30 为历史 PG 开盘竞价统计条，
# 读边界由 quant_common.bar_ts.normalize_minute_bars 并入 09:31。
BAR_TS_CONVENTION: dict[str, str] = {"bar_1min": "end"}


def _market_tz(market: str):
    """从 MARKETS[market]["timezone"] 声明推导时区（层0 无业务依赖，不写死市场名/偏移）。"""
    raw = str((MARKETS.get(market) or {}).get("timezone") or "UTC")
    if raw.upper() == "UTC":
        return timezone.utc
    sign = -1 if raw.startswith("-") else 1
    parts = raw.lstrip("+-").split(":")
    return timezone(sign * timedelta(hours=int(parts[0]), minutes=int(parts[1]) if len(parts) > 1 else 0))


def bar_slot_valid(market: str, dt: datetime) -> bool:
    """dt（aware datetime）是否落在该市场声明的分钟末交易槽内（end-slot）。"""
    if dt is None:
        return False
    skel = (MARKETS.get(market) or {}).get("sessions_skeleton")
    if skel == "24x7":
        return True
    if not skel:
        return False
    local = dt.astimezone(_market_tz(market))
    hm = local.hour * 60 + local.minute
    return any(o <= hm <= c for o, c in _skeleton_hm(skel))


def _skeleton_hm(skel) -> list[tuple[int, int]]:
    out = []
    for s, e in skel:
        sh, sm = str(s).split(":")[:2]
        eh, em = str(e).split(":")[:2]
        out.append((int(sh) * 60 + int(sm), int(eh) * 60 + int(em)))
    return out


def market_of_symbol_or_none(symbol: str) -> str | None:
    """symbol 后缀（.XSHG/.XBIN 等）→ 市场域；未知/缺失后缀返回 None（供热路径 fail-closed 跳过）。"""
    if not isinstance(symbol, str) or "." not in symbol:
        return None
    suffix = symbol.rsplit(".", 1)[-1]
    return EXCHANGES.get(suffix, {}).get("market")


def market_of_symbol(symbol: str) -> str:
    """严格版：未知/缺失后缀 fail-closed 抛 ValueError（批241 删静默 astock 回退）。"""
    market = market_of_symbol_or_none(symbol)
    if market is None:
        raise ValueError(f"未知 symbol 市场后缀: {symbol!r}")
    return market

EXCHANGES: dict[str, dict] = {
    # 批177：键 = 内部 canonical venue 码（ISO MIC；crypto 自定义）
    "XSHG": {"market": "astock"}, "XSHE": {"market": "astock"}, "BJSE": {"market": "astock"},
    "XBIN": {"market": "crypto"}, "XOKX": {"market": "crypto"},
}

# 批 127 Step3（contract）：正名完成——单键 listed_fund（etf 键 0153 已清，
# 别名层 CATEGORY_ALIASES 随旧键退役删除）。
ASSET_CATEGORIES = ("stock", "listed_fund", "convertible", "fund", "reits", "perp")

# 配置层能力集 token（D25 v2 立法：5 类；中文名经文案师审校定稿——「行情」撞 cap_quote/
# 「事件」撞事件时间线/「公司事件」不适配 OKX 均已消歧为下述命名）
CAPABILITIES = ("hist_quote", "rt_quote", "trading", "ref_data", "inst_event")

# 能力集中文标签（UI 渲染；ref_data 建议 tooltip：「股票列表、交易日历、财务指标、资金流向、龙虎榜等辅助分析数据」）
CAP_CLASS_LABELS: dict[str, str] = {
    "hist_quote": "历史行情", "rt_quote": "实时行情", "trading": "交易",
    "ref_data": "参考数据", "inst_event": "标的事件",
}

# DataKind → 能力集 派生映射（D25 §四.2 显式映射表——单源；加 DataKind 必加行，
# test_markets_registry 断言 DATA_KINDS 全覆盖且互斥——31 项漏网的根因正是无此断言）
KIND_CAP_CLASS: dict[str, str] = {
    # hist_quote 历史行情（价格·批量：回测/因子/选股）
    "bar_daily": "hist_quote", "bar_minute": "hist_quote", "index_daily": "hist_quote",
    # 批203 频率族（同 hist_quote 类）
    "bar_1min": "hist_quote", "bar_5min": "hist_quote", "bar_15min": "hist_quote",
    "bar_30min": "hist_quote", "bar_1h": "hist_quote", "bar_4h": "hist_quote",
    "adj_factor": "hist_quote",   # 显式挪类（contract.py 原分组=参考）：随 bar 同步拉取、BAR_COLUMNS 旁挂
    # rt_quote 实时行情（价格·实时：实盘决策）
    "snapshot": "rt_quote", "stream_bar": "rt_quote", "stream_tick": "rt_quote", "depth": "rt_quote",
    "tick_trade": "rt_quote", "tick_orderbook": "rt_quote",   # 批203
    # trading 交易（操作面）
    "account_query": "trading", "order_stream": "trading", "trade_exec": "trading", "settlement": "trading",
    # ref_data 参考数据（非价格·辅助）
    "static_list": "ref_data", "trade_cal": "ref_data", "index_constituents": "ref_data",
    "industry_class": "ref_data", "fundamental_daily": "ref_data", "financial_stmt": "ref_data",
    "featured_daily": "ref_data", "stk_limit": "ref_data", "funding_rate": "ref_data",
    "holder_structure": "ref_data",
    "open_interest": "ref_data", "liquidation": "ref_data", "fx_rate": "ref_data",  # 占位归类，消费落地重裁
    # inst_event 标的事件（时点：跨市场——A股停复牌/除权强赎 + 加密下架/换币/硬分叉）
    "suspend": "inst_event", "corporate_action": "inst_event",
}

# 代码层 sync_id ↔ 能力集 token 映射（键集须 ⊇ sync_config.id ∪ sync_kind_config.sync_id；
# 批 99 起钉「完备性」而非字面量键数——加同步项忘了登记即红。v1 仅 5 项致 31 项能力漏网是前科）
SYNC_ID_CAP_MAP: dict[str, str] = {
    # hist_quote
    "astock_daily": "hist_quote", "listed_fund_daily": "hist_quote", "cb_daily": "hist_quote",
    "index_daily": "hist_quote", "astock_minute": "hist_quote", "astock_minute_5min": "hist_quote",
    # 批 101：加密永续日线（币安批量历史，历史行情类）
    "binance_perp_daily": "hist_quote",
    # 批 101b：同族盘中 bar（小时/1min/15min）——同属历史行情（批量站 T+1 日频发布）
    "binance_perp_hourly": "hist_quote",
    "binance_perp_1min": "hist_quote",
    "binance_perp_15min": "hist_quote",
    # 批 103b：聚宽 A 股历史切片——**独立 sync_id**，不占 `astock_daily` 的切换位
    # （试用窗口无最近 3 个月，不能当 astock_daily 的常规替代源；威廉姆 2026-10-06 裁定）
    "astock_daily_jq": "hist_quote",
    # 批 102b：OKX 永续日线（公共行情 API，历史行情类）——第 2 个 crypto **数据源**
    "okx_perp_daily": "hist_quote",
    # 批 116：OKX 永续盘中 bar（0134 同族功能验证档，manual 调度）
    "okx_perp_hourly": "hist_quote",
    "okx_perp_1min": "hist_quote",
    "okx_perp_15min": "hist_quote",
    # ref_data
    "astock_basic": "ref_data", "astock_list": "ref_data", "listed_fund_list": "ref_data",
    "cb_basic": "ref_data", "stk_limit_sync": "ref_data", "moneyflow_sync": "ref_data",
    "margin_detail_sync": "ref_data", "top_list_sync": "ref_data", "block_trade_sync": "ref_data",
    "cyq_perf_sync": "ref_data", "forecast_sync": "ref_data", "namechange_sync": "ref_data",
    "concept_sync": "ref_data", "trade_cal": "ref_data",
    # ref_data（0106：pool_data per-symbol 族——financial_stmt/featured_daily/holder_structure 派生类均 ref_data）
    "income": "ref_data", "balancesheet": "ref_data", "cashflow": "ref_data",
    "fina_indicator": "ref_data", "cyq_chips": "ref_data", "top10_holders": "ref_data",
    "dividend": "ref_data", "pledge_stat": "ref_data", "share_float": "ref_data",
    "stk_holdernumber": "ref_data",
    # 批 99：补 4 缺项——有 sync_config 行却在归置键/能力声明双双缺席（批 83b 收编 0118/0119
    # 时漏更新；与「清单有·能力无」同族）。补后本表 ⊇ sync_config.id ∪ sync_kind_config.sync_id，
    # 由 tests/test_markets_registry 的完备性钉守（不再是字面量 30 键）。
    "convertible_terms": "ref_data", "static_symbols": "ref_data",
    "pool_data": "ref_data", "pool_data_full_calibrate": "ref_data",
    # 批 117：ST 官方名单快照（featured_daily 族，参考数据类）
    "st_list_sync": "ref_data",
    # 批 171b：停牌日历（suspend 族——KIND_CAP_CLASS["suspend"]="inst_event"）
    "suspend_d_sync": "inst_event",
}
NON_DATA_PROVIDERS = {"tencent": {"rt_quote"}, "xtp": {"trading", "rt_quote"},
                      "binance_perp": {"trading", "rt_quote"}, "okx_perp": {"trading", "rt_quote"},
                      "emt_emq": {"trading", "rt_quote"}}   # 无 adapter 的通道能力（D25 token 化：tencent 分钟已退役 0096，快照/分时均归 rt_quote）
# emt_emq=东方财富 EMT 极速柜台(交易)+EMQ 极速行情(行情)——批 63 插件化首个新 provider，能力直标
# 键=Broker._REGISTRY/同步路由的真实 provider 串（binance_perp/okx_perp 非 binance/okx——
# 55a 修键：与 26 号收尾批 C 对齐，词表键错位会让 ⊆ 校验误拒合法配置）

# provider → 市场（固定归属；55a 写侧校验 market 与 provider 一致，防跨市场错行）
PROVIDER_MARKET: dict[str, str] = {
    "tushare": "astock", "joinquant": "astock", "ricequant": "astock", "tencent": "astock",
    "xtp": "astock", "binance_perp": "crypto", "okx_perp": "crypto",
    "emt_emq": "astock",
    # 批 101：加密**数据源** provider（`binance` = 批量历史 adapter，0 密钥）——注意与交易
    # 通道 `binance_perp`（NON_DATA_PROVIDERS，trading/rt_quote）**是两把键**：一个是拉数面、
    # 一个是下单面。混用会让 `_get_supply_adapter` 找不到 adapter 而静默回落 tushare 拉错源。
    "binance": "crypto",
    # 批 102b：`okx` 数据源（公共行情 adapter，0 密钥）——同 binance 的「两把键」结构，
    # 与交易通道 `okx_perp` 区分。**多加密市场共存**的验证载体。
    "okx": "crypto",
}

# 接口三分类（2026-11-22 用户裁定「彻底拆开」）：能力大类 = 接口类型 = 表 = 端点族 = UI 页签。
# 一个 provider 在每个类各是一个实体（XTP=行情+交易两个，无数据实体）。
IFACE_DATA = "data_source"           # 数据：hist_quote / ref_data / inst_event
IFACE_MARKET = "market_interface"    # 行情：rt_quote
IFACE_TRADE = "trade_interface"      # 交易：trading
IFACES: tuple[str, ...] = (IFACE_DATA, IFACE_MARKET, IFACE_TRADE)

# 三类互斥且并集=CAPABILITIES（test_markets_registry 断言守门）。
IFACE_CAPS: dict[str, tuple[str, ...]] = {
    IFACE_DATA: ("hist_quote", "ref_data", "inst_event"),
    IFACE_MARKET: ("rt_quote",),
    IFACE_TRADE: ("trading",),
}
IFACE_LABELS: dict[str, str] = {
    IFACE_DATA: "数据源", IFACE_MARKET: "行情接口", IFACE_TRADE: "交易接口",
}

# 权限五键 → (market, category, exchange) 无损映射(market_op 三分混一的立法化解)
MARKET_OP_DECOMP: dict[str, tuple] = {
    "astock": ("astock", "stock", None),
    "convertible": ("astock", "convertible", None),
    "binance_perp": ("crypto", "perp", "XBIN"), "okx_perp": ("crypto", "perp", "XOKX"),
    "listed_fund": ("astock", "listed_fund", None),   # 批 127：正名键（etf 0153 清）
}


# 能力查询/校验在 data_platform/capabilities.py(层 0 禁 import 上层——test_layering 铁律;
# 词表与映射是纯数据留此处,消费逻辑在数据层)
