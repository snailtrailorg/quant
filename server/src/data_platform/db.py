"""数据中台 · PostgreSQL 数据库操作。

连接管理（SQLAlchemy 连接池）/ 表创建 / 写入 / 查询。
"""

from __future__ import annotations

import os
from contextlib import contextmanager
from datetime import date
from typing import TYPE_CHECKING

import psycopg
from dotenv import load_dotenv
from sqlalchemy import create_engine

from .schema import BAR_TABLE_INSERT, BAR_TABLE_INSERT_OVERWRITE, BAR_TABLE_SELECT

# 批 9 内存治理：pandas 下沉到唯一使用它的 get_bars/get_index_bars（函数级 import）——
# 本模块被 beat/调度链模块级引用（tasks.py 顶部），模块级 pandas 会拖进整个调度进程
if TYPE_CHECKING:
    import pandas as pd  # 仅注解用（返回类型 pd.DataFrame），运行时不加载

_dotenv_loaded = False
if not _dotenv_loaded:
    load_dotenv()  # 读 .env
    _dotenv_loaded = True


def get_conn_url() -> str:
    """从环境变量获取数据库连接串。"""
    return os.environ.get(
        "QUANT_DB_URL",
        "postgresql://quant@127.0.0.1:5432/quant",
    )


# SQLAlchemy 连接池（pool_size=10 + max_overflow=20，pre_ping 自动检测断连）
# URL 转 postgresql+psycopg:// 给 SQLAlchemy（psycopg3 驱动）
#
# DB 优化防线（2026-08-21，arch-18 文档 §1.7 + 锁链事件根治）：
# - statement_timeout：杀"SQL 本身跑太久"（默认 60s；web 进程由 systemd 环境覆盖 10s）
# - idle_in_transaction_session_timeout：杀"事务开着不干活"（psycopg 非 autocommit +
#   SELECT 不 commit 的读块在全仓普遍存在——服务端兜底比逐点修治本）
# - lock_timeout：杀"等锁闷死"（10s——alembic DDL 被长事务堵时快速失败而非无限排队）
# 注意：statement_timeout 杀不住"等网络/锁"的会话——那由 idle_in_tx/lock_timeout 各管一段。
def _db_session_options() -> dict:
    import os as _os
    stmt_ms = int(_os.environ.get("QUANT_DB_STMT_TIMEOUT_MS", "60000"))
    idle_ms = int(_os.environ.get("QUANT_DB_IDLE_TX_TIMEOUT_MS", "300000"))
    lock_ms = int(_os.environ.get("QUANT_DB_LOCK_TIMEOUT_MS", "10000"))
    return {"options": f"-c statement_timeout={stmt_ms} "
                       f"-c idle_in_transaction_session_timeout={idle_ms} "
                       f"-c lock_timeout={lock_ms} "
                       f"-c TimeZone=UTC"}   # 批 56b：pin UTC（28 §3.2 立法——绝对时刻表示统一；
                       # naive 进库的隐性解释已由 as_utc 收口消灭，pin 只剩显示/字面量语义）


_engine = create_engine(
    get_conn_url().replace("postgresql://", "postgresql+psycopg://", 1),
    pool_size=10,
    max_overflow=20,
    pool_pre_ping=True,
    pool_recycle=1800,  # 30 分钟回收，避免长连接超时
    connect_args=_db_session_options(),
)

# 已校验存在的 freq 集合，避免热路径重复 to_regclass 查询（建表由 alembic 迁移负责）
_verified_tables: set = set()


def get_conn() -> psycopg.Connection:
    """从连接池获取 psycopg 连接（with 退出还池，保留 psycopg 裸 SQL 风格）。"""
    return _engine.raw_connection()


# 批 91：只读重查询的超时放宽值。web 进程的 statement_timeout 由 systemd 环境压到 10s
# （见上方 _db_session_options 注释），对「全表聚合」类看板查询过紧——prod 实测
# /api/data-integrity 与 /api/sync/symbols 的 bar_1d per-symbol 聚合均被 PG 取消
# （psycopg.errors.QueryCanceled: statement timeout）。这里给这类只读聚合更宽的窗口。
HEAVY_READ_STMT_TIMEOUT_MS = 30_000


@contextmanager
def get_conn_for_heavy_read(stmt_timeout_ms: int | None = None):
    """只读重查询专用连接：**本事务内**放宽 statement_timeout，事务结束自动复位。

    用 ``set_config(..., is_local=true)`` = ``SET LOCAL`` 语义——只作用于本事务，退出即
    复位，**不污染池连接、不影响其他请求**（对比：直接 ``SET statement_timeout`` 会把
    放宽值留在还池的连接上，泄漏给后续请求）。

    用途：全表聚合类看板查询（``bar_1d`` per-symbol 统计）。调用方须自行 try/except——
    超时（QueryCanceled）会照常抛出，由调用方决定「报错」还是「降级」。
    """
    ms = HEAVY_READ_STMT_TIMEOUT_MS if stmt_timeout_ms is None else int(stmt_timeout_ms)
    conn = _engine.raw_connection()
    try:
        with conn.transaction():
            conn.execute("SELECT set_config('statement_timeout', %s, true)", (f"{ms}ms",))
            yield conn
    finally:
        conn.close()   # PoolProxiedConnection.close = 还池，非断连


def dispose_fork_inherited_connections() -> None:
    """批26-11（行为冒烟实证根修）：celery prefork 子进程丢弃 fork 继承的池连接。

    池连接非 fork-safe：父子进程共享同一 backend session，psycopg3 auto-prepare（同语句
    5 次触发）在该 session 注册的 prepared statement（_pg3_N）会被继承——后续子进程（重启/
    max-tasks-per-child 回收后）写库撞 "prepared statement already exists" 整批 drop
    （log_sink 冒烟实证：首子进程周期正常、继承连接后 sink 写库全丢）。close=False：只丢弃
    本进程的池引用，不向服务端发 terminate（backend session 为父进程共享，close 会误杀）。"""
    _engine.dispose(close=False)


def ensure_table(freq: str) -> None:
    """校验 K 线表存在（建表由 alembic 迁移负责，运行时不再 CREATE TABLE IF NOT EXISTS）。

    2026-09-03：bar_{freq} 8 表已全部入迁移（0064 补齐 15min/30min/60min/1h/4h）。
    运行时只校验 + 告警——表不存在（迁移未跑）告警，后续 INSERT/SELECT 由 PG 报
    relation does not exist。首次校验成功缓存（键用 lower 后表名，"1H"/"1h" 同表不重复），
    避免热路径重复 to_regclass 查询。
    """
    import logging
    logger = logging.getLogger("data_platform")
    table = f"bar_{freq.lower()}"
    if table in _verified_tables:
        return
    with get_conn() as conn:
        cur = conn.execute("SELECT to_regclass(%s)", (table,))
        if cur.fetchone()[0] is None:
            logger.warning("%s 表不存在（alembic upgrade head 建表，勿运行时 CREATE TABLE）", table)
            return   # 不缓存：下次再校验（迁移可能已跑）
    _verified_tables.add(table)


def validate_bars(rows: list[tuple]) -> list[tuple]:
    """入库前校验（A2 #30）：剔 open/high/low/close=0 的行 + 标 ts 断点 warning（不剔）。

    Args:
        rows: 11 字段元组 (symbol, freq, ts, open, high, low, close, volume, amount, adj_factor, source)
    Returns:
        清洗后 rows（剔 ohlc=0；ts 断点 per-symbol 相邻 >7 天记 warning，不剔）

    批 56b 写收口：ts 统一 as_utc（naive 按上海解释——上游 naive 语义=本地 A 股时刻；
    pin UTC 后 naive 进库会被错解释为 UTC=静默错 8h，本收口一处管全部写路径）。
    """
    import logging
    from collections import defaultdict
    from datetime import datetime as _dt

    from .tz import as_utc
    logger = logging.getLogger("data_platform")
    if not rows:
        return rows
    rows = [(*r[:2], as_utc(r[2]), *r[3:]) if isinstance(r[2], _dt) else r for r in rows]
    # 1. 剔 ohlc=0（坏数据）
    clean = [r for r in rows if not (r[3] == 0 or r[4] == 0 or r[5] == 0 or r[6] == 0)]
    removed = len(rows) - len(clean)
    if removed:
        logger.warning("DIAG validate_bars: 剔除 ohlc=0 的行 %d 条, 输入=%s, 样例=%s",
                       removed,
                       [r[3:7] for r in rows[:3]],
                       [r[3:7] for r in rows if (r[3] == 0 or r[4] == 0 or r[5] == 0 or r[6] == 0)][:2])
    if not clean:
        return clean
    # 2. 标 ts 断点（per-symbol 相邻 >7 天，记 warning 不剔）
    by_symbol: dict = defaultdict(list)
    for r in clean:
        by_symbol[r[0]].append(r)
    for sym, sym_rows in by_symbol.items():
        sym_rows.sort(key=lambda x: x[2])  # 按 ts 排序
        for i in range(1, len(sym_rows)):
            prev_ts, curr_ts = sym_rows[i - 1][2], sym_rows[i][2]
            if hasattr(prev_ts, "date") and hasattr(curr_ts, "date"):
                gap = (curr_ts.date() - prev_ts.date()).days
                if gap > 7:
                    logger.warning(f"validate_bars: {sym} ts 断点 {prev_ts}~{curr_ts} 间隔 {gap} 天")
    return clean


# P2 修复（2026-08-20 双盲审计）：与 schema.Freq Literal（1H/4H/1D）及历史小写口径并存的
# 超集白名单——原两套互斥，按 Literal 传 "1H" 会被 assert 拒（2026-08-18 "1D 被拒断 11 天"同族坑）
_VALID_FREQS = {'1min', '5min', '15min', '30min', '60min', '1h', '4h', '1d',
                '1H', '4H', '1D'}


def save_bars(freq: str, rows: list[tuple]) -> int:
    """批量写入 K 线，冲突跳过。返回**实际插入行数**（批 171f/DEF-12——原 len(rows) 不扣
    冲突；psycopg3 executemany rowcount 三态正确，save_index_bars 同款先例）。

    入库前校验：validate_bars 剔 ohlc=0 + 标 ts 断点（A2 #30）。
    """
    if not rows:
        return 0
    rows = validate_bars(rows)
    if not rows:
        return 0
    # 大小写不敏感（写路径历史用 "1D" 读路径混用 "1d"；表名 PG 折叠同表。
    # 2026-08-18 盲审 F2：a28a5fa 加 assert 后 "1D" 被拒，日线同步静默断 11 天——教训：校验收紧必须 grep 全部调用点）
    assert freq.lower() in _VALID_FREQS, f"非法 freq: {freq}"
    ensure_table(freq)
    insert_sql = BAR_TABLE_INSERT.format(freq=freq)  # freq 是内部值，安全
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.executemany(insert_sql, rows)
            # 批 171f：rowcount 必须在 commit **前**取——psycopg3 commit() 重置 cursor
            # rowcount 为 -1（实测三态 pre-commit 正确 fresh=1/conflict=0/partial=差值；
            # save_index_bars 同位先例恰因 commit 后取被 rc>0 兜成恒 0，未暴露）。
            rc = cur.rowcount
        conn.commit()
        return rc if isinstance(rc, int) and rc > 0 else 0   # 真实插入数（幂等重写=0）


def save_bars_overwrite(freq: str, rows: list[tuple]) -> int:
    """批量写入 K 线，冲突覆盖（回补用，体现手动回补优先级高于增量）。

    2026-08-18 G 审对齐：与 save_bars 同款校验（大小写不敏感 freq + validate_bars）——
    覆盖路径此前零校验（垃圾 freq 直接建野表/脏行直入）。
    批 171f/DEF-12：返回 cur.rowcount（upsert 更新行计入——DO UPDATE 的 rowcount 含
    冲突被更新行，语义＝受影响行数非净新增）。"""
    if not rows:
        return 0
    rows = validate_bars(rows)
    if not rows:
        return 0
    assert freq.lower() in _VALID_FREQS, f"非法 freq: {freq}"
    ensure_table(freq)
    insert_sql = BAR_TABLE_INSERT_OVERWRITE.format(freq=freq)
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.executemany(insert_sql, rows)
            rc = cur.rowcount   # commit 前取（同 save_bars 批 171f 注）
        conn.commit()
        return rc if isinstance(rc, int) and rc > 0 else 0


def save_index_bars(rows: list[tuple]) -> int:
    """批量写入指数日线到 bar_index 表（回测基准数据）。冲突跳过，返回**实际插入行数**。

    rows 11 字段同 save_bars：(symbol, freq, ts, open, high, low, close, volume, amount, adj_factor, source)。
    批 56b 盲审 A：补 validate_bars 收口（原为第四条裸写路径——现调用方已 aware 属防御缺口）。
    """
    if not rows:
        return 0
    rows = validate_bars(rows)
    if not rows:
        return 0
    insert_sql = (
        "INSERT INTO bar_index (symbol, freq, ts, open, high, low, close, volume, amount, adj_factor, source) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (symbol, ts) DO NOTHING"
    )
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.executemany(insert_sql, rows)
            rc = cur.rowcount   # 批 171f：commit 前取（原 commit 后取恒 -1 被 rc>0 兜成恒 0——先例自身 bug）
        conn.commit()
        return rc if isinstance(rc, int) and rc > 0 else 0   # 幂等重同步时真实插入数（非 len(rows)）


def get_index_bars(symbol: str, start, end) -> pd.DataFrame:
    """查询指数日线（bar_index），返回 DataFrame（symbol 为 vt_symbol 如 000300.SHSE）。

    与 get_bars 同款列转换（数值 float64 + ts datetime）。
    批 56b 读收口：start/end as_utc（同 get_bars）。
    """
    import pandas as pd  # 批 9：函数级（调度链不载 pandas，见文件头注释）
    start, end = _win_utc(start), _win_utc(end)
    cols = ["ts", "open", "high", "low", "close", "volume", "amount"]
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT ts, open, high, low, close, volume, amount FROM bar_index "
                "WHERE symbol=%s AND ts >= %s AND ts <= %s ORDER BY ts",
                (symbol, start, end))
            rows = cur.fetchall()
        if not rows:
            return pd.DataFrame(columns=cols)
        df = pd.DataFrame(rows, columns=cols)
        for _col in ("open", "high", "low", "close", "volume", "amount"):
            df[_col] = pd.to_numeric(df[_col], errors='coerce')
        df["ts"] = pd.to_datetime(df["ts"])
        return df



def _win_utc(v):
    """窗口参数归一（批 56b 盲审 B 扩型）：datetime→as_utc；date→当日上海零点→UTC；
    ISO 串→解析→as_utc；解析失败/其他类型原样（PG 铸型兜底）。"""
    from datetime import date as _date
    from datetime import datetime as _dt

    from .tz import as_utc
    if isinstance(v, _dt):
        return as_utc(v)
    if isinstance(v, _date):
        return as_utc(_dt(v.year, v.month, v.day))
    if isinstance(v, str):
        try:
            return as_utc(_dt.fromisoformat(v.replace("Z", "+00:00")))
        except ValueError:
            return v
    return v


def _lazy_repair_on_read(symbol: str, freq: str, start, end) -> None:
    """K 线读取触发 lazy 缺口检测（统一规划 §3.1，层1 端口零上层 import）。
    只覆盖已注册 sync_id 的标的（当前 astock_daily 1D）；形态不认识则不触发。
    入参 start/end 为 as_utc 后的值，统一转 YYYYMMDD 给回调。
    """
    if freq != "1D":
        return
    # 市场判定用 symbology 单一真源（禁在别处新增 SSE 入站映射——test_symbology 守门）
    from src.quant_common.symbology import to_mic
    if to_mic(symbol) not in ("XSHG", "XSHE"):
        return  # 非沪深标的（含裸码/加密/未知后缀）不触发
    def _ymd(v) -> str:
        if hasattr(v, "strftime"):
            return v.strftime("%Y%m%d")
        s = str(v)[:10].replace("-", "")
        return s if len(s) == 8 and s.isdigit() else ""
    s, e = _ymd(start), _ymd(end)
    if not s or not e:
        return
    from .repair_registry import on_bars_read
    on_bars_read("astock_daily", symbol, freq, s, e)


def get_bars(symbol: str, freq: str, start, end, source: str | None = None) -> pd.DataFrame:
    """查询 K 线，返回 DataFrame。

    用 cursor.fetchall 替代 pd.read_sql 避免 pandas/psycopg 不兼容警告。
    批 56b 读收口：start/end as_utc（naive 按上海解释——防 pin UTC 后窗口错 8h）。
    D3：source 非 None 按数据源过滤（bar 表 source 列，加密 per-account 暖机分源）。
    """
    import pandas as pd  # 批 9：函数级（调度链不载 pandas，见文件头注释）
    start, end = _win_utc(start), _win_utc(end)
    _lazy_repair_on_read(symbol, freq, start, end)  # 统一规划 §3.1（层1 端口，未注册 no-op）
    ensure_table(freq)
    select_sql = BAR_TABLE_SELECT.format(freq=freq)
    args: tuple = (symbol, start, end)
    if source is not None:
        # 插到 WHERE 与 ORDER BY 之间（BAR_TABLE_SELECT 以 ORDER BY ts ASC 结尾）
        select_sql = select_sql.replace("ORDER BY ts ASC", "AND source = %s ORDER BY ts ASC")
        args = (symbol, start, end, source)
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(select_sql, args)
            rows = cur.fetchall()
            cols = [d[0] for d in cur.description] if cur.description else []
        if not rows:
            return pd.DataFrame(columns=cols)
        df = pd.DataFrame(rows, columns=cols)
        # 显式转换数值列为 float64（psycopg3 Decimal 可能存为 object dtype）
        _numeric_cols = ['open', 'high', 'low', 'close', 'volume', 'amount', 'adj_factor']
        for _col in _numeric_cols:
            if _col in df.columns:
                df[_col] = pd.to_numeric(df[_col], errors='coerce')
        if "ts" in cols:
            df["ts"] = pd.to_datetime(df["ts"])
        return df


def get_kline_records(symbol: str, freq: str, start, end) -> list[dict]:
    """K 线 records 直查（零 pandas）——web-api 常驻不载 pandas 的关键路径（批10）。

    get_bars 的 DataFrame 版面向分析/回测；K 线图表只要 JSON records，
    DataFrame 往返是纯常驻开销（+57MB RSS）。语义对齐 BAR_TABLE_SELECT
    （同 WHERE/ORDER BY ts ASC，列裁剪为图表所需 6 列）。
    批 56b 读收口：start/end as_utc（同 get_bars）。
    """
    start, end = _win_utc(start), _win_utc(end)
    _lazy_repair_on_read(symbol, freq, start, end)  # 统一规划 §3.1（图表路径也触发）
    from .tz import as_shanghai  # ts 输出=上海业务日（批 56b 盲审 A）
    assert freq.lower() in _VALID_FREQS, f"非法 freq: {freq}"   # 对齐 save_bars 写路径标准（批10 盲审同判）
    ensure_table(freq)
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT ts, open, high, low, close, volume FROM bar_{freq} "
                "WHERE symbol=%s AND ts >= %s AND ts <= %s ORDER BY ts ASC".format(freq=freq),
                (symbol, start, end))
            rows = cur.fetchall()

    def _num(v):
        # NaN→None（v==v 对 Decimal('NaN')/float nan 通用，防列型漂移踩 is_nan 的 Decimal 专属）：
        # PG numeric 可存 NaN，裸 float() 会向 JSON 产出非法 NaN 字面量
        return float(v) if v is not None and v == v else None

    return [{
        "ts": as_shanghai(r[0]).strftime("%Y-%m-%d") if r[0] is not None else None,   # 批 56b 盲审 A：日线锚=上海业务日（pin UTC 下 strftime=UTC 日错一天）
        "open": _num(r[1]), "high": _num(r[2]), "low": _num(r[3]),
        "close": _num(r[4]), "volume": _num(r[5]),
    } for r in rows]


def get_trade_calendar(year: int) -> list[date]:
    """从数据库取 A 股交易日历（来源 Tushare trade_cal）。"""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT cal_date FROM trade_cal WHERE exchange='SSE' AND is_open=1 AND cal_date >= %s AND cal_date < %s ORDER BY cal_date",
            (f"{year}0101", f"{year+1}0101"),
        ).fetchall()
        if rows:
            return [r[0] for r in rows]
    return []


def is_trading_day(d: date | None = None) -> bool:
    """判断某天是否为 A 股交易日。"""
    d = d or date.today()
    cal = get_trade_calendar(d.year)
    return d in cal


def init_trade_calendar(year: int) -> None:
    """初始化交易日历表（表已在 migration 0001 创建，保留接口兼容，不再 DDL）。"""
    return


def load_schema_expectations() -> dict[str, set[str]]:
    """加载链生成的期望清单（schema_expectations.txt，100 表，随迁移增长）。

    生成方式（#48 L-S-A 生成式，禁手写）：
      PGPASSWORD=… psql -d quant -q -c "DROP SCHEMA IF EXISTS chain_scratch CASCADE; CREATE SCHEMA chain_scratch;"
      QUANT_DB_URL=… PGOPTIONS="-c search_path=chain_scratch" python -m alembic upgrade head
      psql -At -c "SELECT table_name||' :: '||string_agg(column_name, ',' ORDER BY ordinal_position)
                   FROM information_schema.columns WHERE table_schema='chain_scratch'
                     AND table_name <> 'alembic_version'
                   GROUP BY table_name ORDER BY table_name;" > src/data_platform/schema_expectations.txt
      （用完 DROP SCHEMA chain_scratch CASCADE）——每加迁移重跑并提交。
    注：排除 `alembic_version`（迁移器自身的簿记表，非应用 schema——2026-09-30 批 83a 重跑时
    补进命令，此前靠人工剔除，换人重跑必复发）。比对口径=列集合（set），列序变化不影响判定。
    """
    import os
    exp: dict[str, set[str]] = {}
    path = os.path.join(os.path.dirname(__file__), "schema_expectations.txt")
    try:
        with open(path) as f:
            for line in f:
                if " :: " in line:
                    t, cols = line.strip().split(" :: ", 1)
                    exp[t] = set(c.strip() for c in cols.split(","))
    except FileNotFoundError:
        pass
    return exp


def verify_schema() -> dict[str, list[str]]:
    """列级校验（#48 v2，L 审修正案）：expected ⊆ actual 单向存在性比对。

    - 期望来源=迁移链生成的 schema_expectations.txt（非手写清单——手写必腐，仓内已有实锤）
    - 单条 information_schema 查询拿全部列（非逐表探测）
    - **纯函数返回 findings，不做告警**——db.py 是最底层模块，告警路由归入口层
      （web startup / runner / hub / celery 父进程，复用 monitor 容错范式），避免依赖倒置
    - 只比缺列（0038 类问题）；不比多余列（链外遗留不阻断）
    """
    import logging
    logger = logging.getLogger("data_platform")
    expected = load_schema_expectations()
    if not expected:
        # M-S1：文件缺失=校验被静默禁用，本身必须可见——哨兵交给入口层路由
        logger.warning("schema_expectations.txt 缺失或为空，列级校验被禁用（哨兵上报）")
        return {"missing_tables": [], "missing_columns": {}, "expectations_missing": True}
    with get_conn() as conn:
        cur = conn.execute(
            "SELECT table_name, column_name FROM information_schema.columns "
            "WHERE table_schema='public' AND table_name = ANY(%s)",
            (list(expected.keys()),))
        actual: dict[str, set[str]] = {}
        for t, c in cur.fetchall():
            actual.setdefault(t, set()).add(c)
    missing_tables = sorted(set(expected) - set(actual))
    missing_columns = {t: sorted(expected[t] - actual.get(t, set()))
                       for t in expected if t in actual and expected[t] - actual[t]}
    if missing_tables or missing_columns:
        logger.warning("schema 校验发现缺失（alembic upgrade head 或查迁移链）: 表%s 列%s",
                       missing_tables, missing_columns)
    else:
        logger.info("数据库 schema 列级校验通过（%d 表）", len(expected))
    return {"missing_tables": missing_tables, "missing_columns": missing_columns}
