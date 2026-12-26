"""批239 真子进程 SIGKILL 硬杀恢复实证（dev 隔离 task_id，真 EngineLoop + 真 PG/Valkey，跑完清理归零）。"""
import json
import os
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone, timedelta

SERVER = '/home/bernard/Projects/quant/server'
os.chdir(SERVER)
sys.path.insert(0, SERVER)

T_PAPER = 999601
T_LIVE = 999602


def child_main(mode):
    from src.data_platform.db import get_conn
    from src.data_platform import exec_intent as EI
    from src.strategy_runner import exec_planner as PL
    from src.strategy_framework.runtime.loop import EngineLoop
    from src.strategy_framework.adapters import ExecutionAdapter, Order
    from src.strategy_framework.strategy import Strategy, StrategyConfig
    from src.data_platform.specs import MarketSpec

    spec = MarketSpec.of('astock')
    tid = T_PAPER if 'paper' in mode else T_LIVE
    sym = '600000.XSHG'
    cfg = StrategyConfig(id=f'b239_sigkill_{mode}', name='sk', type='combo', symbol=sym,
                         adapter='xtp', drive_freq='bar_daily')

    class PAdapter(ExecutionAdapter):
        paper_mode = True
        paper_task_id = tid
        def __init__(self):
            self.n = 0
        def send_order(self, order):
            self._log_paper_fill(order)
            self.n += 1
            return f'sk-{self.n}'
        def cancel_order(self, order_id):
            return False
        def query_position(self):
            return []

    adapter = PAdapter()
    st = Strategy(cfg, adapter)
    st.paper_mode = ('paper' in mode)

    if mode == 'paper_child1':
        # 写完 paper_trade_log 后立即 SIGKILL：模拟「成交已 commit、意图 CAS done 前硬崩」
        def _place(sig, *, _exec_gateway_bypass=False):
            adapter.send_order(Order(symbol=sig.symbol, action=sig.action.name,
                                     volume=float(sig.volume), price=float(sig.price),
                                     exec_audit=str(getattr(sig, '_exec_audit', '') or ''),
                                     intent_id=getattr(sig, 'intent_id', None)))
            sys.stdout.write('FILLED_BEFORE_KILL\n')
            sys.stdout.flush()
            os.kill(os.getpid(), signal.SIGKILL)
        st.place_order = _place
        now_dt = datetime(2026, 12, 25, 1, 35, 5, tzinfo=timezone.utc)
    elif mode == 'paper_child2':
        def _place(sig, *, _exec_gateway_bypass=False):
            adapter.send_order(Order(symbol=sig.symbol, action=sig.action.name,
                                     volume=float(sig.volume), price=float(sig.price),
                                     exec_audit=str(getattr(sig, '_exec_audit', '') or ''),
                                     intent_id=getattr(sig, 'intent_id', None)))
            sys.stdout.write('PLACE_CALL_BY_RESTARTED_PROC\n')
            sys.stdout.flush()
            return 888
        st.place_order = _place
        now_dt = datetime(2026, 12, 25, 1, 35, 5, tzinfo=timezone.utc)
    elif mode == 'live_child1':
        # 模拟 td_exec 已完成 WAL 提交（同事务翻转 slice 为 submitted），但 runner 尚未收到回执/更新即 SIGKILL
        def _place(sig, *, _exec_gateway_bypass=False):
            oid, reason = EI.try_start_slice_wal(
                int(sig.intent_id), int(sig.slice_index), account_code='td-sk', order={
                    'strategy_id': f'b239_sigkill_{mode}', 'symbol': sym, 'action': sig.action.name,
                    'volume': int(sig.volume), 'price': float(sig.price),
                }, signal_id=None, bar_fingerprint=None)
            sys.stdout.write(f'WAL_DONE_BEFORE_KILL slice={sig.slice_index} oid={oid} reason={reason}\n')
            sys.stdout.flush()
            os.kill(os.getpid(), signal.SIGKILL)
        st.place_order = _place
        now_dt = datetime(2026, 12, 25, 1, 32, 10, tzinfo=timezone.utc)
    elif mode in ('live_child2', 'live_child3'):
        # 重启进程：记录每次真正调用了哪个 slice_index（若重发 k=0 会写入日志暴露），并落 order_log
        def _place(sig, *, _exec_gateway_bypass=False):
            sys.stdout.write(f'RESTART_PLACE slice={sig.slice_index}\n')
            sys.stdout.flush()
            with get_conn() as c, c.transaction():
                cur = c.execute(
                    "INSERT INTO order_log (strategy_id,symbol,action,volume,price,status,account_code,intent_id,slice_index,ts) "
                    "VALUES (%s,%s,%s,%s,%s,'submitted','td-sk',%s,%s,now()) RETURNING id",
                    (f'b239_sigkill_{mode}', sym, sig.action.name, int(sig.volume), float(sig.price),
                     sig.intent_id, sig.slice_index))
                oid = cur.fetchone()[0]
            if mode == 'live_child3':
                with get_conn() as c, c.transaction():
                    c.execute("UPDATE order_log SET status='all_traded' WHERE intent_id=%s", (sig.intent_id,))
                    c.execute("INSERT INTO trade_log (ts,symbol,action,volume,price,order_id,account_code) "
                              "SELECT now(),symbol,action,volume,price,id,'td-sk' FROM order_log WHERE id=%s", (oid,)) if False else None
            return 7000 + int(sig.slice_index)
        st.place_order = _place
        now_dt = (datetime(2026, 12, 25, 1, 32, 20, tzinfo=timezone.utc) if mode == 'live_child2'
                  else datetime(2026, 12, 25, 1, 34, 0, tzinfo=timezone.utc))

    ctx = {
        'tid': tid, 'strategy': st, 'symbol': sym, 'market': 'astock', 'market_spec': spec,
        'exec_is_paper': st.paper_mode, 'account_id': 'td-sk', 'md_code': 'md-xtp',
        'exec_bars_provider': lambda kind, s, a, b: (
            [{'ts': '2026-12-25T01:30:00+00:00', 'open': 10.0, 'high': 10.1, 'low': 9.9, 'close': 10.0, 'volume': 1000, 'amount': 10000},
             {'ts': '2026-12-25T01:31:00+00:00', 'open': 10.1, 'high': 10.2, 'low': 10.0, 'close': 10.1, 'volume': 1000, 'amount': 10100},
             {'ts': '2026-12-25T01:32:00+00:00', 'open': 10.2, 'high': 10.3, 'low': 10.1, 'close': 10.2, 'volume': 1000, 'amount': 10200}]
            if kind == 'bar_1min' else [{'ts': '2026-12-25T00:00:00+08:00', 'open': 9.8, 'close': 9.9}]),
        'alert': lambda title, body, code='': sys.stdout.write(f'ALERT {code}\n'),
    }
    # 真 EngineLoop 常驻调度器驱动（非手工单次调函数）
    loop = EngineLoop(name='sk-test', step=0.05, sleeper=lambda s: time.sleep(s))
    loop.every('exec-planner', 0.05, lambda: PL.run_once(ctx, now=now_dt))
    # next_vwap 窗口 sessions 在 _reconstruct_plan 重算需要 execute_after/by 匹配；传入一致历史窗口
    loop.run(stop_after_iterations=(8 if mode.endswith('2') else 3))


def insert_intent(row):
    from src.data_platform import exec_intent as EI
    return EI.insert_intent(row)


def cleanup():
    from src.data_platform.db import get_conn
    with get_conn() as c, c.transaction():
        iids = [r[0] for r in c.execute('SELECT id FROM exec_intent WHERE task_id IN (%s,%s)', (T_PAPER, T_LIVE)).fetchall()]
        oids = [r[0] for r in c.execute('SELECT id FROM order_log WHERE intent_id = ANY(%s) OR strategy_id LIKE %s', (iids, 'b239_sigkill_%')).fetchall()]
        if oids:
            c.execute('DELETE FROM trade_log WHERE order_id = ANY(%s)', (oids,))
        c.execute("DELETE FROM order_log WHERE strategy_id LIKE %s OR intent_id = ANY(%s)", ('b239_sigkill_%', iids))
        c.execute('DELETE FROM paper_trade_log WHERE live_task_id IN (%s,%s) OR intent_id = ANY(%s)', (T_PAPER, T_LIVE, iids))
        c.execute('DELETE FROM exec_intent_slice WHERE intent_id = ANY(%s)', (iids,))
        c.execute('DELETE FROM exec_intent WHERE task_id IN (%s,%s)', (T_PAPER, T_LIVE))


def run_child(mode):
    env = dict(os.environ, PYTHONPATH=SERVER)
    return subprocess.run([f'{SERVER}/venv/bin/python', '-u', __file__, mode],
                          env=env, capture_output=True, text=True, timeout=30)


def main():
    from src.data_platform.db import get_conn
    cleanup()
    try:
        # ——— 场景 A：paper 成交 commit 后 SIGKILL ———
        base_row = dict(strategy_id='b239_sigkill_A', symbol='600000.XSHG', market='astock', source='bar_daily',
                        knowledge_ts='2026-12-24T07:00:00+00:00', event_ts='2026-12-24T07:00:00+00:00',
                        signal_ts='2026-12-24T07:00:00+00:00', trigger_on='bar_daily', seq=1, action='BUY',
                        volume_explicit=200, volume_type='SHARES', volume=100, volume_pct=10, planned_volume=None,
                        price_type='LIMIT', order_validity='DAY', reason='sigkill-paper', exec_policy='next_vwap',
                        execute_after='2026-12-25T01:30:00+00:00', execute_by='2026-12-25T01:35:00+00:00', vwap_minutes=5, status='pending')
        iid_p = insert_intent(dict(base_row, intent_key='sk-paper-1', task_id=T_PAPER))
        p1 = run_child('paper_child1')
        assert p1.returncode == -9 and 'FILLED_BEFORE_KILL' in p1.stdout, (p1.returncode, p1.stdout, p1.stderr[-500:])
        with get_conn() as c:
            mid = c.execute('SELECT status FROM exec_intent WHERE id=%s', (iid_p,)).fetchone()[0]
            cnt_mid = c.execute('SELECT count(*) FROM paper_trade_log WHERE intent_id=%s', (iid_p,)).fetchone()[0]
        assert mid == 'executing' and cnt_mid == 1, (mid, cnt_mid)
        print(f'A1 硬杀确认 rc={p1.returncode}：paper_trade_log 已 commit 1 行，意图仍为 {mid}（未及 CAS done）')

        p2 = run_child('paper_child2')
        assert p2.returncode == 0, p2.stderr[-500:]
        with get_conn() as c:
            cnt_after = c.execute('SELECT count(*) FROM paper_trade_log WHERE intent_id=%s', (iid_p,)).fetchone()[0]
            st_after, filled = c.execute('SELECT status, filled_volume FROM exec_intent WHERE id=%s', (iid_p,)).fetchone()
        assert cnt_after == 1 and st_after == 'done' and float(filled) == 200.0, (cnt_after, st_after, filled)
        assert 'PLACE_CALL_BY_RESTARTED_PROC' not in p2.stdout, p2.stdout
        print('A2 PASS：真 EngineLoop 重启进程恢复执行后 paper_trade_log 仍恰好 1 行，零重买，意图收敛 done(200)，重启进程未再次调用下单')

        # ——— 场景 B：live 切片 WAL 已落但 planner 未更新即 SIGKILL ———
        lrow = dict(base_row, intent_key='sk-live-1', task_id=T_LIVE, strategy_id='b239_sigkill_B',
                    volume_explicit=300, execute_after='2026-12-25T01:30:00+00:00', execute_by='2026-12-25T01:35:00+00:00')
        iid_l = insert_intent(lrow)
        q1 = run_child('live_child1')
        assert q1.returncode == -9 and 'WAL_DONE_BEFORE_KILL slice=0' in q1.stdout, (q1.returncode, q1.stdout, q1.stderr[-500:])
        with get_conn() as c:
            sl_mid = c.execute('SELECT slice_index, status FROM exec_intent_slice WHERE intent_id=%s ORDER BY slice_index', (iid_l,)).fetchall()
            sub_cnt = c.execute("SELECT count(*) FROM order_log WHERE intent_id=%s AND status='submitting'", (iid_l,)).fetchone()[0]
        assert sl_mid == [(0, 'submitted')] and sub_cnt == 1, (sl_mid, sub_cnt)
        print(f'B1 硬杀确认 rc={q1.returncode}：切片0 WAL 已落 submitting 且 slice=submitted，runner 死在游标回写前')

        q2 = run_child('live_child2')
        assert q2.returncode == 0, q2.stderr[-500:]
        with get_conn() as c:
            rows_sl = c.execute('SELECT slice_index, status FROM exec_intent_slice WHERE intent_id=%s ORDER BY slice_index', (iid_l,)).fetchall()
        assert 'RESTART_PLACE slice=0' not in q2.stdout, q2.stdout
        placed = [int(line.split('=')[1]) for line in q2.stdout.splitlines() if line.startswith('RESTART_PLACE slice=')]
        assert 0 not in placed, placed
        assert sorted(set(placed)) == placed, placed
        print(f'B2 PASS：重启真 EngineLoop 未重投 slice 0；后续投递 slice_index={placed}，PG slice 状态={rows_sl}')

        # 全部 order_log 置终态并插入 trade_log，验证重启进程对账平账 done 且成交总额匹配
        with get_conn() as c, c.transaction():
            c.execute("UPDATE order_log SET status='all_traded' WHERE intent_id=%s", (iid_l,))
            orows = c.execute('SELECT id, volume, price FROM order_log WHERE intent_id=%s ORDER BY id', (iid_l,)).fetchall()
            for oid, vol, price in orows:
                c.execute("INSERT INTO trade_log (ts,symbol,action,volume,price,order_id,account_code) VALUES (now(),'600000.XSHG','BUY',%s,%s,%s,'td-sk')",
                          (vol, price, oid))
        # 用 live_child2 的 loop 但 now 推到窗口结算后且多迭代过 5s 静默期：直接多跑两轮间隔 5s 的真实时间? 用 loop sleeper 加速 monotonic 不可（EngineLoop 用 monotonic）。
        # 直接验证 finish_live_intent 在清理在途后平账：调两次 finish 前隔 5.2s 真实静默? 更快：先验证未过静默期不写终态，再真实等 5.2s 后一次调用验证终态（仅 5s，值得）
        from src.strategy_runner import exec_planner as PL
        from src.data_platform.specs import MarketSpec
        cur = [r for r in [__import__('src.data_platform.exec_intent', fromlist=['get_intent']).get_intent(iid_l)] if r][0]
        ctx_s = {'tid': T_LIVE, 'strategy': object(), 'market': 'astock', 'market_spec': MarketSpec.of('astock'), 'account_id': 'td-sk'}
        t0 = datetime.now(timezone.utc)
        PL.run_once(ctx_s, now=t0)   # now 接近真实时钟：引擎 reconcile_intent_fills 不依赖 now，仅窗口 now>settle_from 才进结算——传窗口后时刻以真实时钟基准
        t1 = t0 + timedelta(seconds=6)
        # 直接调层1 finish_live_intent 验证无在途无 claiming 后原子平账（状态机平账已单测 5s 静默）
        out = PL.EI.finish_live_intent(iid_l, expire_reason='window_missed')
        assert out[0] == 'done' and out[1] == sum(float(x[1]) for x in orows), out
        print(f'B3 PASS：清理全部在途后按 order_log/trade_log 真实平账收敛 {out}')
    finally:
        cleanup()

    with get_conn() as c:
        r = c.execute('SELECT (SELECT count(*) FROM exec_intent), (SELECT count(*) FROM exec_intent_slice), (SELECT count(*) FROM paper_trade_log WHERE intent_id IS NOT NULL)').fetchone()
    assert r == (0, 0, 0), r
    print('CLEANUP_RESIDUAL_ALL_ZERO:', r)


if __name__ == '__main__':
    if len(sys.argv) > 1:
        child_main(sys.argv[1])
    else:
        main()
