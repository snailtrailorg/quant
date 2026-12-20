"""预置策略库：strategy_config 只读模板字段 + 10 个开箱即用策略 seed。

管理规则仿预置因子（0197/0208）：
- strategy_config 加 template_key / read_only / derived_from + 唯一部分索引；
- DB 只读 trigger 仅拦受保护配置列变更（放行 enabled/backtest_verified/last_backtest_* 运行态回写）；
- 预置行 template_key=builtin.strategy.<slug>, read_only=true, id=preset_*；
- 同 template_key 迁移合并更新；ID 被用户行占用则拒绝覆盖并中止；
- downgrade 只删本批预置行（GUC 放行），不触碰用户策略副本。

Revision ID: 0224
Revises: 0223
"""
from __future__ import annotations

import json

import sqlalchemy as sa
from alembic import op
from sqlalchemy import text

revision = "0224"
down_revision = "0223"
branch_labels = None
depends_on = None

_LANGS = ("zh", "en", "zh-tw")
_PRESET_PREFIX = "builtin.strategy."

_DUAL_MA_CODE = """def on_bar(ctx):
    fast_n = int(ctx.get_param("fast_n", 5))
    slow_n = int(ctx.get_param("slow_n", 20))
    if fast_n >= slow_n:
        return ctx.hold()
    hist = ctx.get_history(slow_n + 1)
    if len(hist) < slow_n + 1:
        return ctx.hold()
    closes = hist + [ctx.get_bar("close")]
    fast_now = sum(closes[-fast_n:]) / fast_n
    slow_now = sum(closes[-slow_n:]) / slow_n
    fast_prev = sum(closes[-fast_n - 1:-1]) / fast_n
    slow_prev = sum(closes[-slow_n - 1:-1]) / slow_n
    if fast_prev <= slow_prev and fast_now > slow_now:
        if ctx.get_param("use_volume_filter", False) and ctx.get_bar("volume") <= 0:
            return ctx.hold()
        return ctx.buy()
    if fast_prev >= slow_prev and fast_now < slow_now:
        return ctx.sell()
    return ctx.hold()
"""

_BREAKOUT_CODE = """def on_bar(ctx):
    n = int(ctx.get_param("breakout_n", 20))
    stop_pct = float(ctx.get_param("stop_pct", 5)) / 100.0
    hist = ctx.get_full_history(n)
    if len(hist) < n:
        return ctx.hold()
    highs = [h.get("high", 0) for h in hist]
    top = max(highs)
    close = ctx.get_bar("close")
    in_pos = bool(ctx.get_state("in_pos", False))
    hwm = float(ctx.get_state("hwm", 0.0))
    if not in_pos:
        if close > top:
            ctx.set_state("in_pos", True)
            ctx.set_state("hwm", close)
            return ctx.buy()
        return ctx.hold()
    if close > hwm:
        hwm = close
        ctx.set_state("hwm", hwm)
    if hwm > 0 and close <= hwm * (1.0 - stop_pct):
        ctx.set_state("in_pos", False)
        ctx.set_state("hwm", 0.0)
        return ctx.sell()
    return ctx.hold()
"""

_DAILY_FILTER_CODE = """def on_bar(ctx):
    daily = ctx.series("bar_daily", 20)
    if len(daily) < 20:
        return ctx.hold()
    d_closes = [r.get("close", 0) for r in daily]
    d_ma = sum(d_closes) / len(d_closes)
    trend_up = d_closes[-1] > d_ma
    hist = ctx.get_history(20)
    if len(hist) < 20:
        return ctx.hold()
    closes = hist + [ctx.get_bar("close")]
    m5_prev = sum(closes[-6:-1]) / 5
    m20_prev = sum(closes[-21:-1]) / 20
    m5_now = sum(closes[-5:]) / 5
    m20_now = sum(closes[-20:]) / 20
    if trend_up and m5_prev <= m20_prev and m5_now > m20_now:
        ctx.set_state("in_pos", True)
        return ctx.buy()
    if (not trend_up) and ctx.get_state("in_pos", False):
        ctx.set_state("in_pos", False)
        return ctx.sell()
    return ctx.hold()
"""

_MTF_CODE = """def on_bar(ctx):
    freq = ctx.drive_freq
    key = "closes_" + freq
    closes = list(ctx.get_state(key, []))
    closes.append(ctx.get_bar("close"))
    if len(closes) > 20:
        closes = closes[-20:]
    ctx.set_state(key, closes)
    if len(closes) < 20:
        return ctx.hold()
    ma5 = sum(closes[-5:]) / 5
    ma20 = sum(closes[-20:]) / 20
    up = ma5 > ma20
    prev_key = "up_" + freq
    prev_up = bool(ctx.get_state(prev_key, False))
    ctx.set_state(prev_key, up)
    if freq == "bar_15min":
        ctx.set_state("trend_15m", up)
        if prev_up and not up and ctx.get_state("in_pos", False):
            ctx.set_state("in_pos", False)
            return ctx.sell()
        return ctx.hold()
    if freq == "bar_5min":
        if ctx.get_state("trend_15m", False) and up and not prev_up:
            if not ctx.get_state("in_pos", False):
                ctx.set_state("in_pos", True)
                return ctx.buy()
        if not up and ctx.get_state("in_pos", False):
            ctx.set_state("in_pos", False)
            return ctx.sell()
    return ctx.hold()
"""

_FACTOR_SIGNAL_CODE = """def on_bar(ctx):
    buy_th = float(ctx.get_param("buy_threshold", 1.0))
    sell_th = float(ctx.get_param("sell_threshold", -1.0))
    if sell_th >= buy_th:
        return ctx.hold()
    score = ctx.get_factor("zscore_ma_dev")
    if score is None:
        return ctx.hold()
    if score > buy_th:
        return ctx.buy()
    if score < sell_th:
        return ctx.sell()
    return ctx.hold()
"""

_TICK_OBI_CODE = """def on_tick(ctx):
    price = ctx.get_tick("last_price", 0.0)
    bid = ctx.get_tick("bid_vol", 0.0)
    ask = ctx.get_tick("ask_vol", 0.0)
    if price <= 0 or bid + ask <= 0:
        return ctx.hold()
    obi = (bid - ask) / (bid + ask)
    buy_th = float(ctx.get_param("obi_buy", 0.3))
    sell_th = float(ctx.get_param("obi_sell", -0.3))
    if obi > buy_th and not ctx.get_state("in_pos", False):
        ctx.set_state("in_pos", True)
        return ctx.buy()
    if obi < sell_th and ctx.get_state("in_pos", False):
        ctx.set_state("in_pos", False)
        return ctx.sell()
    return ctx.hold()
"""

_CB_DOUBLE_LOW_CODE = """def on_bar(ctx):
    dl = ctx.get_factor("double_low")
    if dl is None:
        return ctx.hold()
    buy_below = float(ctx.get_param("buy_below", 115.0))
    sell_above = float(ctx.get_param("sell_above", 135.0))
    if sell_above <= buy_below or dl <= 0:
        return ctx.hold()
    if not ctx.get_state("in_pos", False) and dl <= buy_below:
        ctx.set_state("in_pos", True)
        return ctx.buy()
    if ctx.get_state("in_pos", False) and dl >= sell_above:
        ctx.set_state("in_pos", False)
        return ctx.sell()
    return ctx.hold()
"""

_CRYPTO_DUAL_MA_CODE = """def on_bar(ctx):
    fast_n = int(ctx.get_param("fast_n", 10))
    slow_n = int(ctx.get_param("slow_n", 30))
    if fast_n >= slow_n:
        return ctx.hold()
    hist = ctx.get_history(slow_n + 1)
    if len(hist) < slow_n + 1:
        return ctx.hold()
    closes = hist + [ctx.get_bar("close")]
    fast_now = sum(closes[-fast_n:]) / fast_n
    slow_now = sum(closes[-slow_n:]) / slow_n
    fast_prev = sum(closes[-fast_n - 1:-1]) / fast_n
    slow_prev = sum(closes[-slow_n - 1:-1]) / slow_n
    if fast_prev <= slow_prev and fast_now > slow_now:
        return ctx.buy()
    if fast_prev >= slow_prev and fast_now < slow_now:
        return ctx.sell()
    return ctx.hold()
"""


def _pdef(name, label, default, lo, hi, step=1, desc=""):
    return {"name": name, "type": "number", "label": label, "default": default,
            "min": lo, "max": hi, "step": step, "description": desc}


def _bdef(name, label, default, desc=""):
    return {"name": name, "type": "boolean", "label": label, "default": default, "description": desc}


def _presets():
    return [
        {
            "id": "preset_combo_ma_dev",
            "slug": "combo_ma_dev",
            "name": "均线偏离趋势（因子组合）",
            "description": "单因子趋势示例：20 周期均线偏离越过阈值发出买卖信号；适合 A股/场内基金，可按任务选择标的与区间。",
            "type": "astock_analysis", "adapter": "xtp",
            "factors": [{"name": "ma_dev", "weight": 1.0, "params": {}}],
            "aggregator": {"method": "weighted_sum", "threshold_buy": 0.01, "threshold_sell": -0.01},
            "params": {"mode": "dsl"}, "drive_freq": "bar_minute", "freqs": [], "subscribes_tick": False,
        },
        {
            "id": "preset_combo_trend_confirm",
            "slug": "combo_trend_confirm",
            "name": "跨频趋势确认（因子组合）",
            "description": "多因子跨频示例：分钟均线偏离 + 日线均线偏离加权确认趋势；演示因子 needs 自动聚合（bar_minute+bar_daily）。",
            "type": "astock_analysis", "adapter": "xtp",
            "factors": [
                {"name": "ma_dev", "weight": 0.6, "params": {}},
                {"name": "cross_daily_ma_dev", "weight": 0.4, "params": {}},
            ],
            "aggregator": {"method": "weighted_sum", "threshold_buy": 0.005, "threshold_sell": -0.005},
            "params": {"mode": "dsl"}, "drive_freq": "bar_minute", "freqs": [], "subscribes_tick": False,
        },
        {
            "id": "preset_py_dual_ma",
            "slug": "py_dual_ma",
            "name": "双均线趋势（Python）",
            "description": "经典双均线金叉买入/死叉卖出；带 parameter_defs 示例（快慢线周期 + 成交量过滤）。",
            "type": "astock_analysis", "adapter": "xtp",
            "factors": [], "aggregator": {},
            "params": {
                "mode": "python",
                "python_code": _DUAL_MA_CODE,
                "parameter_defs": [
                    _pdef("fast_n", "快线周期", 5, 2, 30, 1, "短均线窗口"),
                    _pdef("slow_n", "慢线周期", 20, 5, 60, 1, "长均线窗口"),
                    _bdef("use_volume_filter", "成交量过滤", False, "买入要求当前成交量 > 0"),
                ],
                "needs": {"bar_minute": 65},
            },
            "drive_freq": "bar_minute", "freqs": [], "subscribes_tick": False,
        },
        {
            "id": "preset_py_breakout_trail",
            "slug": "py_breakout_trail",
            "name": "通道突破+移动止损（Python）",
            "description": "日线突破 N 周期高点买入，跟踪最高价回撤止损；演示 ctx.set_state/get_state 跨 bar 状态管理。",
            "type": "astock_analysis", "adapter": "xtp",
            "factors": [], "aggregator": {},
            "params": {
                "mode": "python",
                "python_code": _BREAKOUT_CODE,
                "parameter_defs": [
                    _pdef("breakout_n", "突破周期", 20, 5, 120, 1, "历史高点窗口"),
                    _pdef("stop_pct", "止损回撤%", 5, 0.5, 30, 0.5, "自最高价回撤止损"),
                ],
                "needs": {"bar_daily": 125},
            },
            "drive_freq": "bar_daily", "freqs": [], "subscribes_tick": False,
        },
        {
            "id": "preset_py_daily_filter",
            "slug": "py_daily_filter",
            "name": "日线过滤+分钟择时（Python）",
            "description": "分钟驱动、日线过滤：需策略级 needs 声明 bar_daily:20，通过 ctx.series('bar_daily',20) 取日线趋势。",
            "type": "astock_analysis", "adapter": "xtp",
            "factors": [], "aggregator": {},
            "params": {
                "mode": "python",
                "python_code": _DAILY_FILTER_CODE,
                "parameter_defs": [],
                "needs": {"bar_minute": 60, "bar_daily": 20},
            },
            "drive_freq": "bar_minute", "freqs": [], "subscribes_tick": False,
        },
        {
            "id": "preset_py_mtf_resonance",
            "slug": "py_mtf_resonance",
            "name": "多周期共振（Python）",
            "description": "freqs=[bar_5min,bar_15min] 多周期事件示例：15 分钟趋势向上时 5 分钟金叉入场，15 分钟转弱或 5 分钟死叉离场。",
            "type": "astock_analysis", "adapter": "xtp",
            "factors": [], "aggregator": {},
            "params": {"mode": "python", "python_code": _MTF_CODE, "parameter_defs": [], "needs": {}},
            "drive_freq": "bar_minute", "freqs": ["bar_5min", "bar_15min"], "subscribes_tick": False,
        },
        {
            "id": "preset_py_factor_signal",
            "slug": "py_factor_signal",
            "name": "因子信号调用（Python）",
            "description": "Python 代码通过 ctx.get_factor('zscore_ma_dev') 复用预置因子；阈值由 parameter_defs 注入，needs 声明 bar_minute:20。",
            "type": "astock_analysis", "adapter": "xtp",
            "factors": [], "aggregator": {},
            "params": {
                "mode": "python",
                "python_code": _FACTOR_SIGNAL_CODE,
                "parameter_defs": [
                    _pdef("buy_threshold", "买入阈值", 1.0, -5, 5, 0.1, "z-score 高于此值买入"),
                    _pdef("sell_threshold", "卖出阈值", -1.0, -5, 5, 0.1, "z-score 低于此值卖出"),
                ],
                "needs": {"bar_minute": 20},
            },
            "drive_freq": "bar_minute", "freqs": [], "subscribes_tick": False,
        },
        {
            "id": "preset_py_tick_obi",
            "slug": "py_tick_obi",
            "name": "盘口失衡 tick 策略（Python）",
            "description": "订阅 tick 后在 on_tick 内用盘口买卖量失衡 OBI 触发信号；需 paper/实盘验证（回测不喂 tick）。",
            "type": "astock_analysis", "adapter": "xtp",
            "factors": [], "aggregator": {},
            "params": {
                "mode": "python",
                "python_code": _TICK_OBI_CODE,
                "parameter_defs": [
                    _pdef("obi_buy", "买入 OBI 阈值", 0.3, -1, 1, 0.05, "买卖盘口失衡高于此值买入"),
                    _pdef("obi_sell", "卖出 OBI 阈值", -0.3, -1, 1, 0.05, "买卖盘口失衡低于此值卖出"),
                ],
                "needs": {"tick_orderbook": 100},
            },
            "drive_freq": "bar_minute", "freqs": [], "subscribes_tick": True,
        },
        {
            "id": "preset_py_cb_double_low",
            "slug": "py_cb_double_low",
            "name": "可转债双低（Python）",
            "description": "调用预置 double_low 因子，低价+低溢价区间买入、高双低卖出；needs 声明 static_list+bar_daily。",
            "type": "convertible_t0", "adapter": "xtp",
            "factors": [], "aggregator": {},
            "params": {
                "mode": "python",
                "python_code": _CB_DOUBLE_LOW_CODE,
                "parameter_defs": [
                    _pdef("buy_below", "双低买入下限", 115.0, 80, 250, 1, "双低值低于此值买入"),
                    _pdef("sell_above", "双低卖出上限", 135.0, 80, 300, 1, "双低值高于此值卖出"),
                ],
                "needs": {"static_list": 1, "bar_daily": 20},
            },
            "drive_freq": "bar_minute", "freqs": [], "subscribes_tick": False,
        },
        {
            "id": "preset_py_crypto_dual_ma",
            "slug": "py_crypto_dual_ma",
            "name": "加密永续双均线（Python）",
            "description": "加密永续日线双均线趋势样例（type=crypto_perp/adapter=binance_perp）；实盘行情/下单通道以外部 gate 为准，可先回测。",
            "type": "crypto_perp", "adapter": "binance_perp",
            "factors": [], "aggregator": {},
            "params": {
                "mode": "python",
                "python_code": _CRYPTO_DUAL_MA_CODE,
                "parameter_defs": [
                    _pdef("fast_n", "快线周期", 10, 2, 50, 1, "短均线窗口"),
                    _pdef("slow_n", "慢线周期", 30, 5, 120, 1, "长均线窗口"),
                ],
                "needs": {"bar_daily": 125},
            },
            "drive_freq": "bar_daily", "freqs": [], "subscribes_tick": False,
        },
    ]


def _factor_names_lookup(bind):
    names = {
        "ma_dev": {"zh": "均线偏离", "en": "MA Deviation", "zh-tw": "均線偏離"},
        "cross_daily_ma_dev": {"zh": "跨频日线均线偏离", "en": "Cross-Frequency Daily MA Deviation", "zh-tw": "跨頻日線均線偏離"},
    }
    try:
        for ident, raw in bind.execute(text(
            "SELECT identifier, name FROM factor_def WHERE identifier IN ('ma_dev','cross_daily_ma_dev')"
        )).fetchall():
            nm = raw
            if isinstance(nm, str):
                try:
                    nm = json.loads(nm)
                except ValueError:
                    nm = None
            if isinstance(nm, dict) and nm:
                names[ident] = nm
    except Exception:
        pass
    return names


def _factor_names_for(factors, names):
    parts = {lang: [] for lang in _LANGS}
    for f in factors or []:
        ident = f.get("name", "")
        if not ident:
            continue
        nm = names.get(ident, {})
        for lang in _LANGS:
            v = nm.get(lang) or nm.get("zh") or nm.get("en") or ident
            parts[lang].append(v)
    return json.dumps({k: ", ".join(v) for k, v in parts.items()}, ensure_ascii=False)


def _row_values(p, names):
    return {
        "id": p["id"],
        "name": p["name"],
        "description": p["description"],
        "type": p["type"],
        "symbol": "",
        "adapter": p["adapter"],
        "enabled": True,
        "factors": json.dumps(p["factors"], ensure_ascii=False),
        "aggregator": json.dumps(p["aggregator"], ensure_ascii=False),
        "risk": json.dumps({}, ensure_ascii=False),
        "params": json.dumps(p["params"], ensure_ascii=False),
        "drive_freq": p["drive_freq"],
        "signal_freq": "",
        "exec_freq": "",
        "signal_trigger": "pre_open",
        "intent_ttl_min": 240,
        "freqs": json.dumps(p["freqs"], ensure_ascii=False),
        "subscribes_tick": bool(p["subscribes_tick"]),
        "factor_names": _factor_names_for(p["factors"], names),
        "template_key": _PRESET_PREFIX + p["slug"],
    }


def upgrade() -> None:
    op.add_column("strategy_config", sa.Column("template_key", sa.Text()))
    op.add_column("strategy_config", sa.Column("read_only", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column("strategy_config", sa.Column("derived_from", sa.Text()))
    op.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_strategy_config_template_key "
               "ON strategy_config (template_key) WHERE template_key IS NOT NULL")
    op.execute("""CREATE OR REPLACE FUNCTION strategy_config_readonly_guard() RETURNS trigger AS $$
    BEGIN
        IF OLD.read_only AND coalesce(current_setting('quant.allow_template_write', true), '') <> 'on' THEN
            IF TG_OP = 'DELETE' THEN
                RAISE EXCEPTION 'strategy_config row % is read-only (template)', OLD.id;
            END IF;
            IF NEW.id IS DISTINCT FROM OLD.id
               OR NEW.name IS DISTINCT FROM OLD.name
               OR NEW.description IS DISTINCT FROM OLD.description
               OR NEW.type IS DISTINCT FROM OLD.type
               OR NEW.symbol IS DISTINCT FROM OLD.symbol
               OR NEW.adapter IS DISTINCT FROM OLD.adapter
               OR NEW.factors IS DISTINCT FROM OLD.factors
               OR NEW.aggregator IS DISTINCT FROM OLD.aggregator
               OR NEW.risk IS DISTINCT FROM OLD.risk
               OR NEW.params IS DISTINCT FROM OLD.params
               OR NEW.drive_freq IS DISTINCT FROM OLD.drive_freq
               OR NEW.signal_freq IS DISTINCT FROM OLD.signal_freq
               OR NEW.exec_freq IS DISTINCT FROM OLD.exec_freq
               OR NEW.signal_trigger IS DISTINCT FROM OLD.signal_trigger
               OR NEW.intent_ttl_min IS DISTINCT FROM OLD.intent_ttl_min
               OR NEW.freqs IS DISTINCT FROM OLD.freqs
               OR NEW.subscribes_tick IS DISTINCT FROM OLD.subscribes_tick
               OR NEW.factor_names IS DISTINCT FROM OLD.factor_names
               OR NEW.template_key IS DISTINCT FROM OLD.template_key
               OR NEW.read_only IS DISTINCT FROM OLD.read_only
               OR NEW.derived_from IS DISTINCT FROM OLD.derived_from THEN
                RAISE EXCEPTION 'strategy_config row % is read-only (template)', OLD.id;
            END IF;
        END IF;
        IF TG_OP = 'DELETE' THEN
            RETURN OLD;
        END IF;
        RETURN NEW;
    END $$ LANGUAGE plpgsql""")
    op.execute("""DO $$ BEGIN
        IF NOT EXISTS (SELECT 1 FROM pg_trigger
                       WHERE tgname='strategy_config_readonly'
                         AND tgrelid='strategy_config'::regclass) THEN
            CREATE TRIGGER strategy_config_readonly BEFORE UPDATE OR DELETE ON strategy_config
                FOR EACH ROW EXECUTE FUNCTION strategy_config_readonly_guard();
        END IF;
    END $$""")

    conn = op.get_bind()
    names = _factor_names_lookup(conn)
    conn.execute(text("SET LOCAL quant.allow_template_write='on'"))
    insert_sql = text("""
        INSERT INTO strategy_config
            (id, name, description, type, symbol, adapter, enabled, factors, aggregator, risk,
             params, drive_freq, signal_freq, exec_freq, signal_trigger, intent_ttl_min,
             freqs, subscribes_tick, factor_names, template_key, read_only, derived_from)
        VALUES
            (:id, :name, :description, :type, :symbol, :adapter, :enabled,
             CAST(:factors AS jsonb), CAST(:aggregator AS jsonb), CAST(:risk AS jsonb),
             CAST(:params AS jsonb), :drive_freq, :signal_freq, :exec_freq, :signal_trigger,
             :intent_ttl_min, CAST(:freqs AS jsonb), :subscribes_tick, :factor_names,
             :template_key, true, NULL)
    """)
    update_sql = text("""
        UPDATE strategy_config SET
            name=:name, description=:description, type=:type, symbol=:symbol, adapter=:adapter,
            enabled=:enabled, factors=CAST(:factors AS jsonb), aggregator=CAST(:aggregator AS jsonb),
            risk=CAST(:risk AS jsonb), params=CAST(:params AS jsonb), drive_freq=:drive_freq,
            signal_freq=:signal_freq, exec_freq=:exec_freq, signal_trigger=:signal_trigger,
            intent_ttl_min=:intent_ttl_min, freqs=CAST(:freqs AS jsonb),
            subscribes_tick=:subscribes_tick, factor_names=:factor_names, read_only=true,
            derived_from=NULL, updated_at=now()
        WHERE id=:id
    """)
    for p in _presets():
        vals = _row_values(p, names)
        row = conn.execute(text("SELECT template_key FROM strategy_config WHERE id=:id"),
                           {"id": vals["id"]}).fetchone()
        if row is None:
            conn.execute(insert_sql, vals)
        elif row[0] == vals["template_key"]:
            conn.execute(update_sql, vals)
        else:
            raise RuntimeError(
                f"strategy {vals['id']} exists as user strategy (template_key={row[0]}) — refusing to overwrite")
    conn.execute(text("RESET quant.allow_template_write"))


def downgrade() -> None:
    conn = op.get_bind()
    keys = [_PRESET_PREFIX + p["slug"] for p in _presets()]
    conn.execute(text("SET LOCAL quant.allow_template_write='on'"))
    conn.execute(text("DELETE FROM strategy_config WHERE template_key = ANY(:keys)"), {"keys": keys})
    conn.execute(text("RESET quant.allow_template_write"))
    op.execute("DROP TRIGGER IF EXISTS strategy_config_readonly ON strategy_config")
    op.execute("DROP FUNCTION IF EXISTS strategy_config_readonly_guard()")
    op.execute("DROP INDEX IF EXISTS uq_strategy_config_template_key")
    op.execute("ALTER TABLE strategy_config DROP COLUMN IF EXISTS derived_from")
    op.execute("ALTER TABLE strategy_config DROP COLUMN IF EXISTS read_only")
    op.execute("ALTER TABLE strategy_config DROP COLUMN IF EXISTS template_key")
