"""批 56a·M0 契约层：数据供给总线全部跨模块类型（28 号蓝图 §三/§十一 的可执行化）。

定位（29 号 §三）：纯类型+纯函数校验，零业务逻辑/零 DB 访问/零注册表实现。
此后每批被本模块钉守着，走形即红（文档契约只是类型的注释）。

分层映射（五层↔项目四层——29 号 §三交付物附录）：
| 蓝图层         | 本仓落位                                    |
|----------------|---------------------------------------------|
| L1 契约        | quant_common（本文件）                      |
| L2 adapter+L3 路由+S 存储 | data_platform（adapters/routing/db） |
| L4 门面        | DataBus 契约在 quant_common、实现在 data_platform；TradeBus 执行链在 strategy_framework |
| L5 消费        | 各消费方（web_api/策略框架/回测）           |

术语速查见 28 号文首；DataKind 词数=27（行情 7+参考 11+事件 2+交易 4+占位 3——D25 加 holder_structure）。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Literal, TypedDict

# ─────────────────────────── 品类与时态（28 §十一） ───────────────────────────

DataKind = Literal[
    # 行情（7）
    # 批203 频率族（对应已有 bar_* 表；bar_minute/bar_daily 保留别名）
    "bar_daily", "bar_minute", "bar_1min", "bar_5min", "bar_15min", "bar_30min",
    "bar_1h", "bar_4h", "index_daily", "snapshot",
    "stream_bar", "stream_tick", "depth",
    # 批203 tick_factor 输入（事件流）
    "tick_trade", "tick_orderbook",
    # 参考数据（11——D25 加 holder_structure：股权结构族有实现（pool_data 在拉）无登记）
    "static_list", "trade_cal", "index_constituents", "industry_class",
    "fundamental_daily", "financial_stmt", "featured_daily",
    "stk_limit", "adj_factor", "funding_rate", "holder_structure",
    #   ↑ adj_factor 归 hist_quote（markets.py KIND_CAP_CLASS 单源；随 bar 同步、BAR_COLUMNS 旁挂列）
    # 事件（2）
    "suspend", "corporate_action",
    # 交易运行时（4）
    "account_query", "order_stream", "trade_exec", "settlement",
    # 占位（3——枚举治理：无消费不实装，先占位防字段歧义）
    "open_interest", "liquidation", "fx_rate",
]

DATA_KINDS: frozenset[str] = frozenset(DataKind.__args__)  # type: ignore[attr-defined]

Temporality = Literal["historical", "snapshot", "streaming"]
TEMPORALITIES: frozenset[str] = frozenset(Temporality.__args__)  # type: ignore[attr-defined]

# 合法组合表（28 §十一——kind→时态是映射非笛卡尔积；类型系统封死非法组合）
KIND_TEMPORALITY: dict[str, frozenset[str]] = {
    "bar_daily":      frozenset({"historical"}),
    "index_daily":    frozenset({"historical"}),
    "bar_minute":     frozenset({"historical", "streaming"}),   # hybrid：盘中流生成、盘后权威回补（28 §8.4）
    # 批203 分钟族 hybrid、日线族 historical（与 bar_minute/bar_daily 同语义）
    "bar_1min":       frozenset({"historical", "streaming"}),
    "bar_5min":       frozenset({"historical", "streaming"}),
    "bar_15min":      frozenset({"historical", "streaming"}),
    "bar_30min":      frozenset({"historical", "streaming"}),
    "bar_1h":         frozenset({"historical", "streaming"}),
    "bar_4h":         frozenset({"historical", "streaming"}),
    "snapshot":       frozenset({"snapshot"}),
    "stream_bar":     frozenset({"streaming"}),
    "stream_tick":    frozenset({"streaming"}),
    "tick_trade":     frozenset({"streaming"}),   # 批203
    "tick_orderbook": frozenset({"streaming"}),
    "depth":          frozenset({"streaming"}),
    "static_list":    frozenset({"historical"}),
    "trade_cal":      frozenset({"historical"}),
    "index_constituents": frozenset({"historical"}),
    "industry_class": frozenset({"historical"}),
    "fundamental_daily":  frozenset({"historical"}),
    "financial_stmt": frozenset({"historical"}),
    "featured_daily": frozenset({"historical"}),
    "stk_limit":      frozenset({"historical"}),
    "adj_factor":     frozenset({"historical"}),
    "funding_rate":   frozenset({"historical", "snapshot"}),    # 历史 + 当期预测费率
    "holder_structure": frozenset({"historical"}),   # D25：股权结构（十大股东/质押/解禁/户数/分红史）
    "suspend":        frozenset({"historical", "snapshot"}),    # 事件史 + 当前状态查询
    "corporate_action": frozenset({"historical", "snapshot"}),
    "account_query":  frozenset({"snapshot", "streaming"}),     # 查询 + 推送
    "order_stream":   frozenset({"streaming"}),
    "trade_exec":     frozenset({"streaming"}),
    "settlement":     frozenset({"historical"}),
    "open_interest":  frozenset({"historical", "snapshot"}),
    "liquidation":    frozenset({"historical", "snapshot"}),
    "fx_rate":        frozenset({"historical", "snapshot"}),
}


def is_legal(kind: str, temporality: str) -> bool:
    """组合合法性纯函数（CI 断言三的消费点）。未知 kind 恒 False。"""
    ts = KIND_TEMPORALITY.get(kind)
    return ts is not None and temporality in ts


# ─────────────────────────── 错误三分类（28 §3.3）+ 批 83b provider 配置错 ───────────────────────────
# 前三类=28 §3.3 原分类（请求错/源故障/无数据）；ProviderConfigError 为批 83b 防串源新增，
# 不计入三分类（它不参与 failover 决策，而是配置不完整时**直接终止**）。

class ContractError(Exception):
    """契约层错误基类。"""


class ParamError(ContractError):
    """请求本身错（未知 symbol/非法区间）→ 不 failover，直接抛。"""


class SourceUnavailable(ContractError):
    """源故障（超时/熔断/限速打满）→ 可 failover 到下一候选。"""


class DataGap(ContractError):
    """源正常但无此数据（停牌/未上市/覆盖外）→ 可降级/换覆盖更广候选。"""


class ProviderConfigError(ContractError):
    """provider 配置错（批 83b P0 防串源）——**永久配置错，不 failover、不回落、不重试**。

    语义对齐 EX_CONFIG(78)（`strategy_runner/main.py` 同口径：永久配置错不自动重启）。
    触发条件=「provider 在 adapter 注册表已注册，但 DataSource 注册表未注册」——这是**串源
    必经之路**：调用方 `get_data_source(p) or TushareDataSource()` 会静默回落到 Tushare，
    于是新源的失败/限速/熔断/用量全记到 tushare 头上（熔断键 `rl:cb:tushare:0` 串源），
    是确定性 bug 而非降级。故此处**必须抛**，把"配置不完整"变成响亮的启动期错误。

    三分域边界（批 83b 用户裁定"按分域分治"，与盲审 A-P2/B-P2 并存）：
    | 情形                                  | 语义                          |
    |---------------------------------------|-------------------------------|
    | adapter 已注册 + DataSource 已注册     | 正常（DB 无行 → None 交调用方）|
    | adapter 已注册 + DataSource 未注册     | **本异常**（防串源）           |
    | provider 完全未知（两边都没注册）      | 维持 A-P2/B-P2：engine 层 fail-soft + 告警 |
    """


# ─────────────────────────── 范围（29 §三——六审软件必问①立法） ───────────────────────────

@dataclass(frozen=True)
class Scope:
    """能力覆盖范围三元组——covers() 按 (market,exchange,category) ∈ scope 匹配（None=通配）。

    markets 立法非空（29 §三：frozenset[str]，仅 exchanges/categories 可 None=通配；
    全市场=显式列全集——防"跨市场通配"非法态被构造，盲审 A/B 契约加宽收回）。
    """
    markets: frozenset[str]                 # {'astock'} / {'crypto'}
    exchanges: frozenset[str] | None        # None=该市场全所（28 号 exchanges NULL 同义）
    categories: frozenset[str] | None       # None=全品类

    def __post_init__(self):
        if not self.markets:
            raise ValueError("Scope.markets 非空（29 §三）——全市场=显式列 frozenset")

    def covers_one(self, market: str, exchange: str, category: str) -> bool:
        """单标的匹配（M2 硬过滤消费；SM 解析标的三元组后调此）。"""
        if market not in self.markets:
            return False
        if self.exchanges is not None and exchange not in self.exchanges:
            return False
        if self.categories is not None and category not in self.categories:
            return False
        return True


ASTOCK_ALL = Scope(frozenset({"astock"}), None, None)
ASTOCK_SHSE_SZSE = Scope(frozenset({"astock"}), frozenset({"XSHG", "XSHE"}), None)  # stk_mins 无 BJSE 的覆盖事实
CRYPTO_ALL = Scope(frozenset({"crypto"}), None, None)


# ─────────────────────────── 请求与事件（28 §3.1 + v3.2 mode 分叉） ───────────────────────────

class AsOf(Enum):
    """PIT 双口径（28 §3.4）：PIT=当时知道什么（回测防前视）/LATEST=现在知道什么（当前决策）。"""
    PIT = "pit"
    LATEST = "latest"


RequestMode = Literal["consume", "supply"]
# consume=消费模式（local_pg 恒第一候选+fetch-on-miss 兜长尾）
# supply=供给模式（同步任务进货：候选链排除 local_pg——仓=对账基准非货源；28 §7.1 v3.2）


@dataclass(frozen=True)
class DataRequest:
    """拉型请求统一形态（get/get_bars/get_snapshot 的内部表达）。"""
    kind: str
    symbols: tuple[str, ...]
    temporality: str
    sub_kind: str | None = None          # 聚合 kind 域判别（featured_daily/financial_stmt 域——29 §三）
    range_: tuple[datetime, datetime] | None = None   # None=全量/当期
    freq: str | None = None              # bar 族必填（"1D"/"1min"/…）
    as_of: AsOf = AsOf.LATEST            # 仅 pit 类 kind 生效
    deadline_ms: int = 10_000
    consumer_tag: str = "default"
    mode: RequestMode = "consume"
    source: str | None = None             # D3：按数据源 provider 过滤（bar 族 source 列）；None=不过滤（A股/默认）
    preserve_current_normalization: bool = True  # 迁移期特征开关（29 §六）：True=竞价条保留现行
    #   原样落库（58 收编期行为等价）；False=启用归一义务①竞价条并入首根（批 58b 数据变更）


FetchRequest = DataRequest  # 语义别名（28 §3.1 沿用）


@dataclass(frozen=True)
class Subscription:
    """推型订阅。from_watermark=None 从现在起；有值=水位线重放（28 §8.3）。

    account_id（批 66b，D26）：per-account 流键路由——hub:bars:{account_id}:{symbol}
    （订阅方传 routing 解析的活跃 trading 行 id；必填，无裸键形态）。"""
    kind: str
    symbols: tuple[str, ...]
    account_id: int
    from_watermark: datetime | None = None
    consumer_tag: str = "default"
    freq: str = ""      # 批203：多周期流键维度（空=默认驱动频率）


Watermark = datetime  # 语义别名：查询窗内最新连续无缺 ts（非最大 ts——中间可能有洞）；分钟级=单交易日窗口内连续（跨日需交易日历，databus 挂账 market_hours），日线=最大 ts


@dataclass(frozen=True)
class ContractEvent:
    """Sink 收到的流上统一信封（28 §3.1）。"""
    kind: str
    gen: int                  # 流世代（worker 检测跳变触发重暖机——28 §8.2）
    seq: int                  # gen 内单调序号
    payload: dict             # BarRow 展开行 / SnapshotRow / OrderEvent / AccountState
    ts_receive: datetime      # 总线接收时刻（延迟观测）


class SnapshotRow(TypedDict, total=False):
    """快照契约字段集（28 §3.1——M0 立为正式类型：CI 列白名单断言的执法对象）。

    crypto scope 必填 mark_price/index_price/funding_rate_next；astock 无关字段缺省 NULL。
    """
    vt_symbol: str
    ts: datetime
    last: float
    bid: float
    ask: float
    bid_vol: float
    ask_vol: float
    volume: float          # 当日累计
    amount: float
    mark_price: float      # crypto 必填——强平锚定（非最新成交价）
    index_price: float     # crypto——标记价的指数成分锚
    funding_rate_next: float  # crypto 当期预测费率
    limit_up: float
    limit_down: float


# ─────────────────────────── 数据形状（24 号 11 字段契约+列白名单） ───────────────────────────

# bar 契约 11 字段（顺序=to_bar_rows/save_bars 元组序；volume=股/币非手，amount=元/USDT）
BAR_COLUMNS: tuple[str, ...] = (
    "symbol", "freq", "ts", "open", "high", "low", "close",
    "volume", "amount", "adj_factor", "source",
)
ALLOWED_BAR_COLUMNS: frozenset[str] = frozenset(BAR_COLUMNS)
# CI 断言二的合法列全集（bar 族；snapshot 族=SnapshotRow.__annotations__）
# 禁复权价列（close_qfq 之类）——28 §3.4 复权立法：库中永远存不复权原始价+adj_factor 旁挂
ALLOWED_SNAPSHOT_COLUMNS: frozenset[str] = frozenset(SnapshotRow.__annotations__.keys())


# ─────────────────────────── 统一帧（28 §5.2 to_contract 产物） ───────────────────────────

@dataclass(frozen=True)
class ContractFrame:
    """fetch 返回的统一帧（28 §5.2 to_contract 产物——同步/消费共用）。

    rows=契约行（元组，列序=columns）；source=数据源 provider；
    freq=bar 族频率（非 bar 族不适用=空串）；fetched_at=摄取时间戳（UTC aware——28 §15.1
    血缘链第二环）；columns=**声明列序**（批 83b 立法）：bar 族恒 BAR_COLUMNS（11 字段），
    非 bar kind（financial_stmt/featured_daily/holder_structure 等）由 adapter 声明其形状
    ——财务/股东/筹码表列数与语义各异，硬套 11 字段=削足适履。columns 是 producer（adapter）
    与 consumer（落库/消费）之间唯一的形状接口：落库侧按 columns 建列清单，零表名硬编码。
    """
    kind: str
    rows: tuple[tuple, ...]
    source: str
    freq: str
    fetched_at: datetime
    columns: tuple[str, ...] = BAR_COLUMNS


def to_contract(rows, *, source: str, kind: str, freq: str = "",
                fetched_at: datetime | None = None,
                columns: tuple[str, ...] | None = None) -> ContractFrame:
    """归一义务④（28 §5.2 结束时刻）：列序校验 + ts UTC aware 校验 + 包帧。

    收编统一出口（29 §三 CI 断言二运行时执法）：任何 adapter 的 fetch 输出都过此关——
    违者抛 ContractError（不 failover，请求/实现错）。

    两条形状律（批 83b 把「11 字段」泛化为「声明列序」——bar 族语义零变化）：
    - **列序律**：columns 省略/给 BAR_COLUMNS（bar 族）= 行恒 11 字段；显式给声明列序
      （非 bar 族）= 行须与声明等长。声明列须非空且不重复（重复列在 SQL 里必然歧义）。
    - **ts 律**：**凡声明列含 "ts" 者**，ts 必须 UTC aware。非 bar 族的时点列是 TEXT 日期
      （ann_date/end_date/trade_date——`sync_kind_config` 归置为 text 型，库中既有表示，
      本批不迁移），故不受此律；此律按列名触发而非按 kind 白名单，无 27 词逐词登记负担。
    """
    from datetime import timezone as _tz
    if fetched_at is None:
        fetched_at = datetime.now(tz=_tz.utc)
    cols = tuple(columns) if columns is not None else BAR_COLUMNS
    if not cols:
        raise ContractError(f"{source} 契约列声明为空（columns 不可为空）")
    if len(set(cols)) != len(cols):
        dup = sorted({c for c in cols if cols.count(c) > 1})
        raise ContractError(f"{source} 契约列声明有重复列: {dup}")
    n = len(cols)
    ts_idx = cols.index("ts") if "ts" in cols else None   # 仅声明含 ts 列的族受 UTC 律
    for r in rows:
        if len(r) != n:
            raise ContractError(f"{source} 输出非 {n} 字段（{len(r)}）: {r[:3]}")
        if ts_idx is not None:
            ts = r[ts_idx]
            if ts is None or ts.tzinfo is None or ts.utcoffset().total_seconds() != 0:
                raise ContractError(f"{source} 输出 ts 非 UTC aware: {ts!r}")
    return ContractFrame(kind=kind, rows=tuple(rows), source=source, freq=freq,
                         fetched_at=fetched_at, columns=cols)


# ─────────────────────────── 注册表声明类型（28 §5.2） ───────────────────────────

@dataclass(frozen=True)
class CapabilityDecl:
    """adapter 能力声明单元（implements 列表元素）。"""
    kind: str
    temporality: str
    scope: Scope
    sub_kinds: frozenset[str] = frozenset()   # 聚合域声明其子类（如 featured_daily 声明五个 sub）
    pit: bool = False


@dataclass(frozen=True)
class Quality:
    """供应商质量档案（resolve 软排序+shadow 预算闸门输入）。"""
    latency: str            # "T+1 盘后" / "实时"
    coverage: float         # 0.0-1.0
    rate_profile: str       # 限速特征描述（派生 bulkhead 初值）
    cost: str               # "按次计积分" / "免费"


def validate_capability_decls(decls) -> list[str]:
    """声明集校验（CI 断言三核心——register_adapter 钩子调用；返回错误清单，空=合法）。

    校验项：kind 已知 / temporality 合法组合 / sub_kinds 非空当且仅当 kind 是聚合域
    （聚合域=featured_daily/financial_stmt/static_list/industry_class/holder_structure）。
    """
    aggregate_kinds = {"featured_daily", "financial_stmt", "static_list", "industry_class", "holder_structure"}
    errors: list[str] = []
    for d in decls:
        if d.kind not in DATA_KINDS:
            errors.append(f"unknown kind: {d.kind}")
            continue
        if not is_legal(d.kind, d.temporality):
            errors.append(f"illegal combo: {d.kind}×{d.temporality}")
        if (d.kind in aggregate_kinds) != bool(d.sub_kinds):
            errors.append(f"sub_kinds mismatch: {d.kind} sub_kinds={sorted(d.sub_kinds)}")
    return errors
