"""15-服务监控 测试：判定规则（纯函数）+ Prometheus 渲染 + 暴露端。
2026-08-18 盲审 C/D 修订后语义：evaluate 返回 (findings, state)；R1 跳过 auto-restart；
R4 需连续 2 轮；R6 交易时段 tick 停滞；HELP 按族唯一。"""
import time
import pytest


# ——— 判定规则（evaluate，纯函数）———

def _snap(**over):
    # 批 66b：hub 单对象→hubs N 实例（{account_id: {...}}）+hub_expected（R4 期望集）
    snap = {"ts": 0.0,
            "units": {"quant-md-hub@quant": {"ActiveState": "active", "SubState": "running", "NRestarts": "0"}},
            "deps": {"postgres": True, "valkey": True},
            "hubs": {"1": {"gen": 10, "subs": 1, "ticks": 100, "sess_ticks": 100, "bars": 9,
                         "dropped_pg": 0, "tick_age": 3.0}},
            "hub_expected": ["1"],
            "hub_enabled": {"1"}, "hub_enabled_evidence": True,
            "tasks": {}}
    snap.update(over)
    return snap


class TestEvaluate:
    def test_all_green_no_events(self):
        from src.health_monitor.monitor import evaluate
        findings, state = evaluate(_snap(tasks={"7": {"md": "hub", "bars": 78, "lag": 41.0, "frozen": 0}}))
        assert findings == []
        assert state["hub_lost_streak"] == {"1": 0}   # 批 66b per-account（在场=清零）

    def test_unit_down_critical(self):
        from src.health_monitor.monitor import evaluate
        snap = _snap(units={"quant-md-hub@1": {"ActiveState": "failed", "SubState": "failed", "NRestarts": "3"}},
                     hubs={})   # unit 挂了心跳自然也没了
        f1, s1 = evaluate(snap)
        assert {f["rule_id"] for f in f1} == {"unit_down"}   # hub 心跳缺失首轮只累计（D-F2 连续 2 轮）
        f2, _ = evaluate(snap, s1)
        assert {f["rule_id"] for f in f2} == {"unit_down", "hub_hb_lost"}
        assert all(f["severity"] == "critical" for f in f2)

    def test_m7_mapping_missing_rule(self):
        """M7：已启用交易接口无映射 → mapping_missing（配置缺口可见）。"""
        from src.health_monitor.monitor import evaluate
        findings, _ = evaluate(_snap(mapping_missing=["td-xtp"]))
        hit = [f for f in findings if f["rule_id"] == "mapping_missing"]
        assert hit and hit[0]["component"] == "td-iface:td-xtp"
        # D-F5：采集证据缺失不发（也不得发假恢复）
        findings2, _ = evaluate(_snap(mapping_missing=["td-xtp"], mapping_evidence=False))
        assert not any(f["rule_id"] == "mapping_missing" for f in findings2)

    def test_m7_subscription_fail_resets_on_gen_change(self):
        """进程重启（gen 变）计数归零：重基线并补报重启后失败，防历史峰值掩盖。"""
        from src.health_monitor.monitor import evaluate
        hub = {"gen": 1, "subs": 1, "ticks": 1, "sess_ticks": 1, "bars": 1,
               "dropped_pg": 0, "tick_age": 1.0, "sub_fail": 9}
        _, s1 = evaluate(_snap(hubs={"md-xtp": hub}, hub_expected=["md-xtp"]))
        f2, _ = evaluate(_snap(hubs={"md-xtp": {**hub, "gen": 2, "sub_fail": 1}},
                               hub_expected=["md-xtp"]), s1)
        assert any(f["rule_id"] == "subscription_fail" for f in f2)

    def test_m7_subscription_fail_edge(self):
        """M7：sub_fail 增长沿告警；不增长不重复报。"""
        from src.health_monitor.monitor import evaluate
        hub0 = {"gen": 1, "subs": 1, "ticks": 1, "sess_ticks": 1, "bars": 1,
                "dropped_pg": 0, "tick_age": 1.0, "sub_fail": 2}
        f1, s1 = evaluate(_snap(hubs={"md-xtp": hub0}, hub_expected=["md-xtp"]))
        assert not any(f["rule_id"] == "subscription_fail" for f in f1)
        f2, s2 = evaluate(_snap(hubs={"md-xtp": {**hub0, "sub_fail": 5}},
                                hub_expected=["md-xtp"]), s1)
        assert any(f["rule_id"] == "subscription_fail" for f in f2)
        f3, _ = evaluate(_snap(hubs={"md-xtp": {**hub0, "sub_fail": 5}},
                               hub_expected=["md-xtp"]), s2)
        assert not any(f["rule_id"] == "subscription_fail" for f in f3)

    def test_legacy_transition_exemption_removed(self):
        """C4/E9：hubs 含 0（退役裸键形态）不再豁免 hub_hb_lost（fail-loud）。"""
        from src.health_monitor.monitor import evaluate
        snap = _snap(hubs={0: {"gen": 5, "sess_ticks": 0}}, hub_expected=["md-xtp"])
        f1, s1 = evaluate(snap)
        f2, _ = evaluate(snap, s1)
        assert any(f["rule_id"] == "hub_hb_lost" for f in f2)

    def test_unit_auto_restart_skipped(self):
        """D-F2：RestartSec 窗口的 auto-restart 是设计内自愈，不告 unit_down（R2 计数沿会报）。"""
        from src.health_monitor.monitor import evaluate
        findings, _ = evaluate(_snap(units={"quant-md-hub@quant":
                                            {"ActiveState": "activating", "SubState": "auto-restart", "NRestarts": "1"}}))
        assert not any(f["rule_id"] == "unit_down" for f in findings)

    def test_dep_down_critical_each(self):
        from src.health_monitor.monitor import evaluate
        findings, _ = evaluate(_snap(deps={"postgres": False, "valkey": True}))
        assert [f["component"] for f in findings] == ["postgres"]

    def test_hub_hb_lost_needs_two_rounds(self):
        """D-F2：hub 设计内重启首跳心跳 60s+——单轮缺失不告，连续 2 轮才 critical。"""
        from src.health_monitor.monitor import evaluate
        f1, s1 = evaluate(_snap(hubs={}))
        assert not any(f["rule_id"] == "hub_hb_lost" for f in f1)
        assert s1["hub_lost_streak"] == {"1": 1}
        f2, s2 = evaluate(_snap(hubs={}), s1)
        fired = [f for f in f2 if f["rule_id"] == "hub_hb_lost"]
        assert fired and fired[0]["component"] == "md-hub:1"   # 批 66b：per-account 去重键
        # 恢复即清零
        f3, s3 = evaluate(_snap(), s2)
        assert not any(f["rule_id"] == "hub_hb_lost" for f in f3) and s3["hub_lost_streak"] == {"1": 0}

    def test_hub_hb_lost_not_fired_when_valkey_down(self):
        """Valkey 也挂时只报 dep_down，不误报 hub（区分不出 key 过期和存储不可达）。"""
        from src.health_monitor.monitor import evaluate
        findings, _ = evaluate(_snap(hub=None, deps={"postgres": True, "valkey": False}))
        assert not any(f["rule_id"] == "hub_hb_lost" for f in findings)
        assert any(f["rule_id"] == "dep_down" and f["component"] == "valkey" for f in findings)

    def test_r6_tick_stalled_in_session(self, monkeypatch):
        """C-S1：删自杀后，时段内 sess_ticks 零增长 ≥2 轮 → critical（半开连接/线程挂死抓手）。
        阈值语义：第 1 轮建基线（stall=0），其后每轮零增长 stall+1，stall≥2 触发（约 60-90s 无 tick）。"""
        from src.health_monitor import monitor
        monkeypatch.setattr(monitor, "_in_session", lambda: True)
        hub = {"gen": 10, "subs": 1, "ticks": 500, "sess_ticks": 42, "bars": 9,
               "dropped_pg": 0, "tick_age": 400.0}
        f1, s1 = monitor.evaluate(_snap(hubs={"1": hub}))
        assert not any(f["rule_id"] == "hub_tick_stalled" for f in f1)
        f2, s2 = monitor.evaluate(_snap(hubs={"1": hub}), s1)
        assert not any(f["rule_id"] == "hub_tick_stalled" for f in f2)   # stall=1 未达阈
        f3, s3 = monitor.evaluate(_snap(hubs={"1": dict(hub, tick_age=520.0)}), s2)
        fired = [f for f in f3 if f["rule_id"] == "hub_tick_stalled"]
        assert fired and fired[0]["severity"] == "critical" and fired[0]["component"] == "md-hub:1"

    def test_task_frozen_warning(self):
        from src.health_monitor.monitor import evaluate
        findings, _ = evaluate(_snap(tasks={"7": {"md": "hub", "bars": 78, "lag": 900.0, "frozen": 1}}))
        assert findings and findings[0]["rule_id"] == "task_blind" and findings[0]["severity"] == "warning"

    def test_empty_units_no_unit_down(self):
        """D-F5：systemctl 采集失败（units 空）= 证据缺失，不判 unit 全挂。"""
        from src.health_monitor.monitor import evaluate
        findings, _ = evaluate(_snap(units={}))
        assert not any(f["rule_id"] == "unit_down" for f in findings)


# ——— run_check 通知链独立性（D-F1 回归：Valkey 挂时告警必须仍能发出）———

class TestRunCheckChain:
    def test_notify_survives_valkey_outage(self, monkeypatch):
        """Valkey 完全不可达：dep_down(valkey) critical 必须到达 _notify（不能被 try 吞掉）。"""
        from unittest.mock import MagicMock
        from src.health_monitor import monitor, collector

        def _boom():
            raise ConnectionError("valkey down")
        monkeypatch.setattr(collector, "_valkey", _boom)   # monitor.run_check 从 collector 导入同一符号
        monkeypatch.setattr(collector, "systemctl_units", lambda units: {})
        # PG 也探不到 → dep_down 两条；collect 的 PG 段也要 mock 掉
        import src.data_platform.db as db
        monkeypatch.setattr(db, "get_conn", _boom)

        notified = []
        monkeypatch.setattr(monitor, "_notify", lambda sev, title, body, code=None: notified.append((sev, title)))   # W3 code 参
        monkeypatch.setattr(monitor, "_write_event", lambda *a, **k: None)
        monitor.run_check()
        assert any("valkey" in t for _, t in notified), "Valkey 宕机的 critical 必须仍被通知"

    def test_run_check_persists_sub_fail_state(self, monkeypatch):
        """M7 P0：sub_fail 基线必须载入+回写，否则计数沿永不触发。"""
        from src.health_monitor import monitor, collector

        class FakeR:
            def __init__(self):
                self.d = {}
            def get(self, k):
                return self.d.get(k)
            def set(self, k, v, ex=None):
                self.d[k] = v
            def hset(self, k, mapping=None):
                self.d.setdefault(k, {}).update(mapping or {})
            def expire(self, k, ttl):
                pass
            def scan_iter(self, pattern, count=None):
                return iter([k for k in list(self.d) if k.startswith(pattern.rstrip("*"))])
            def delete(self, k):
                self.d.pop(k, None)
        r = FakeR()
        snap = {"ts": 0.0, "units": {}, "deps": {"postgres": True, "valkey": True},
                "hubs": {"md-xtp": {"gen": 1, "subs": 1, "ticks": 1, "sess_ticks": 1,
                                    "bars": 1, "dropped_pg": 0, "tick_age": 1.0, "sub_fail": 0}},
                "hub_expected": ["md-xtp"], "tasks": {}, "mapping_missing": [],
                "mapping_evidence": True}
        monkeypatch.setattr(collector, "collect", lambda: snap)
        monkeypatch.setattr(collector, "_valkey", lambda: r)
        monkeypatch.setattr(monitor, "_hub_expected_ids", lambda: ["md-xtp"])
        monkeypatch.setattr(monitor, "_hub_enabled_ids", lambda: ({"md-xtp"}, True))
        got = []
        monkeypatch.setattr(monitor, "_notify", lambda sev, title, body, code=None: got.append(title))
        monkeypatch.setattr(monitor, "_write_event", lambda *a, **k: None)
        monitor.run_check()                       # 首轮建基线
        assert monitor._SF_PREV_KEY in r.d
        snap["hubs"]["md-xtp"]["sub_fail"] = 3
        monitor.run_check()                       # 第二轮增长沿 → 必须出告警
        assert any("subscription_fail" in t for t in got)

    def test_restart_events_bypass_state_machine(self, monkeypatch):
        """D-F4：unit_restarted 是计数沿，不进电平状态机（否则 30s 后必跟假恢复）。"""
        from src.health_monitor import monitor

        class FakeR:
            def __init__(self):
                self.d = {}
            def get(self, k):
                return self.d.get(k)
            def set(self, k, v, ex=None):
                self.d[k] = v
        r = FakeR()
        r.d["quant:hm:nr:quant-md-hub@quant"] = "0"
        snap = _snap(units={"quant-md-hub@quant": {"ActiveState": "active", "SubState": "running", "NRestarts": "1"}})
        evts = monitor._detect_restarts(snap, r)
        assert len(evts) == 1 and evts[0]["rule_id"] == "unit_restarted"


# ——— Prometheus 渲染 ———

class TestRenderPrometheus:
    def _snap(self):
        return _snap(units={"quant-md-hub@1": {"ActiveState": "active", "SubState": "running", "NRestarts": "2"},
                            "quant-web-api@quant": {"ActiveState": "active", "SubState": "running", "NRestarts": "0"}},
                     hubs={"1": {"gen": 10, "subs": 1, "ticks": 193, "sess_ticks": 100, "bars": 9,
                               "dropped_pg": 0, "tick_age": 3.2}},
                     tasks={"7": {"md": "hub", "bars": 78, "lag": 41.6, "frozen": 0}})

    def test_help_unique_per_family(self):
        """D-F3：多 unit 场景 HELP/TYPE 每族恰好一组且在样本之前——严格解析器不拒收。"""
        from src.health_monitor.collector import render_prometheus
        text = render_prometheus(self._snap())
        lines = text.splitlines()
        helps = [l for l in lines if l.startswith("# HELP")]
        assert len(helps) == len(set(helps)), "HELP 行不得重复"
        for i, l in enumerate(lines):
            if l.startswith("#"):
                continue
            fam = l.split("{")[0].split(" ")[0]
            first_help_idx = next(i2 for i2, l2 in enumerate(lines)
                                  if l2.startswith(f"# HELP {fam} "))
            assert first_help_idx < i, f"样本 {l} 必须在其族的 HELP 之后"
        assert 'quant_unit_up{unit="quant-web-api@quant"} 1' in text

    def test_format_and_metrics_present(self):
        from src.health_monitor.collector import render_prometheus
        text = render_prometheus(self._snap())
        assert 'quant_unit_nrestarts{unit="quant-md-hub@1"} 2' in text
        assert 'quant_dep_up{dep="postgres"} 1' in text
        assert 'quant_hub_gen{account="1"} 10' in text   # 批 66b：account 标签维度
        assert '# TYPE quant_hub_ticks_total counter' in text   # 计数语义（D 陷阱 8）
        assert 'quant_task_frozen{task="7"} 0' in text
        assert 'quant_task_lag_seconds{task="7"} 41.6' in text

    def test_hub_absent_renders_present_zero(self):
        from src.health_monitor.collector import render_prometheus
        text = render_prometheus(_snap(hubs={}))
        assert "quant_hub_hb_present 0" in text


# ——— 暴露端 ———

    def test_tier_staleness_branches(self):
        """项 18：tier_freshness 三分支（iso 串 / %Y%m%d 日期串 / None 未同步）。

        盲审遗留（2026-08-22）：render_prometheus tier 分支原零测试覆盖。
        """
        import re
        from datetime import datetime, timezone, timedelta
        from src.health_monitor.collector import render_prometheus
        iso = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
        d = (datetime.now(timezone.utc) - timedelta(hours=26)).strftime("%Y%m%d")
        dt_d = datetime.strptime(d, "%Y%m%d").replace(tzinfo=timezone.utc)
        snap = self._snap()
        snap["tier_freshness"] = [
            {"sync_id": "moneyflow_sync", "last_ts": iso, "kind": "tier1"},
            {"sync_id": "pool_data:income", "last_ts": d, "kind": "tier2"},
            {"sync_id": "concept_sync", "last_ts": None, "kind": "tier1"},
        ]
        text = render_prometheus(snap)
        # iso 串：2h 前 -> 2.0（容差防跨 0.05 舍入边界）
        m = re.search(r'quant_tier_table_staleness_hours\{sync_id="moneyflow_sync",kind="tier1"\} ([\d.]+)', text)
        assert m and abs(float(m.group(1)) - 2.0) <= 0.11
        # 日期串（二档游标原样）：按当日 00:00 UTC 起算
        m = re.search(r'quant_tier_table_staleness_hours\{sync_id="pool_data:income",kind="tier2"\} ([\d.]+)', text)
        expected = (time.time() - dt_d.timestamp()) / 3600
        assert m and abs(float(m.group(1)) - expected) <= 0.11
        # None（从未同步）：-1 哨兵
        assert 'quant_tier_table_staleness_hours{sync_id="concept_sync",kind="tier1"} -1' in text
        # HELP/TYPE 在样本之前（D-F3 同族约束）
        assert text.index("# HELP quant_tier_table_staleness_hours") \
            < text.index("quant_tier_table_staleness_hours{")


class TestEndpoints:
    @pytest.fixture
    def client(self):
        from fastapi.testclient import TestClient
        from src.web_api.main import app
        return TestClient(app)

    @pytest.fixture
    def admin_client(self):
        """鉴权端点测试：patch verify_jwt 伪造 admin payload（require_role 是每次新建的闭包，
        dependency_overrides 键对不上，走真实链路+假 JWT 更贴近生产）。"""
        from fastapi.testclient import TestClient
        from src.web_api.main import app
        from src.web_api import auth as _auth
        from unittest.mock import patch as _patch
        with _patch.object(_auth, "verify_jwt",
                           return_value={"sub": "1", "username": "admin", "role": "admin"}):
            client = TestClient(app)
            client.headers.update({"Authorization": "Bearer test-token"})
            yield client

    def test_healthz_ok_no_deps(self, client):
        r = client.get("/healthz")
        assert r.status_code == 200 and r.json()["status"] == "ok"

    def test_health_alias_ok(self, client):
        assert client.get("/health").status_code == 200

    def test_metrics_prometheus_text(self, client):
        # 2026-09-30：quant_unit_up 族需 systemd（CORE_UNITS=quant-* 服务器单元）。
        # 本地开发机非 systemd init（/run/systemd/system 不存在）→ 该族必然缺席，
        # 跳过而非误红；服务器/CI（有 systemd）照常断言。
        import pathlib
        if not pathlib.Path("/run/systemd/system").exists():
            pytest.skip("非 systemd 主机（本地开发机）：quant-* 单元不存在，unit_up 族缺席属预期")
        r = client.get("/metrics")
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("text/plain")
        assert "# HELP quant_unit_up" in r.text
        assert "quant_res_cpu_pct" in r.text   # 批78：真实 collect 链 cpu 族在位（P0-1 HTTP 级钉）

    def test_components_endpoint_returns_collector_shape(self, admin_client, monkeypatch):
        """SM2：组件矩阵端点 = collector 快照原样（与 /metrics 同源同口径）。"""
        from src.health_monitor import collector
        fake = _snap(ts=123.0)
        monkeypatch.setattr(collector, "collect", lambda: fake)
        r = admin_client.get("/api/health/components")
        assert r.status_code == 200
        body = r.json()
        assert "units" in body and "deps" in body and "hubs" in body
        assert body["hubs"]["1"]["gen"] == 10   # 批 66b：N 实例（JSON 键为 str）

    def test_events_endpoint_queries_health_event(self, admin_client):
        """SM2：事件流端点读 health_event 倒序 + limit 传参。"""
        from unittest.mock import MagicMock
        from unittest.mock import patch
        mock_conn = MagicMock()
        mock_conn.__enter__.return_value = mock_conn
        from datetime import datetime as _dt
        mock_conn.execute.return_value.fetchall.return_value = [
            (_dt.fromisoformat("2026-08-18T14:00:00+08:00"), "unit_down", "quant-md-hub@quant", "critical", "ActiveState=failed")]
        from src.web_api.routes import system as system_route
        with patch.object(system_route, "get_conn", return_value=mock_conn):
            r = admin_client.get("/api/health/events", params={"limit": 50})
        assert r.status_code == 200
        evts = r.json()["events"]
        assert evts and evts[0]["rule"] == "unit_down" and evts[0]["severity"] == "critical"
        sql = mock_conn.execute.call_args.args[0]
        assert "health_event" in sql and "DESC" in sql
        assert mock_conn.execute.call_args.args[1] == (50,)


class TestApiProbe:
    """W2（2026-09-01）：部署管道冒烟探针——六检查聚合/0=ok 判据/内卫 403。"""

    def _probe(self, headers=None):
        from unittest.mock import patch, MagicMock
        from fastapi.testclient import TestClient
        from src.web_api.main import app
        conn = MagicMock(); conn.__enter__.return_value = conn
        conn.execute.return_value.fetchone.return_value = [0]
        # 批 66b：_probe hub_hb=SCAN 在场集+ts 判龄——mock 形态对齐（scan_iter 键+hget ts）
        r = MagicMock(); r.ping.return_value = True; r.ttl.return_value = 60
        r.scan_iter.return_value = iter(["iface:hb:md:1"])
        r.hget.return_value = str(__import__("time").time())
        with patch("src.web_api.routes.system.get_conn", return_value=conn), \
             patch("redis.Redis.from_url", return_value=r):
            c = TestClient(app)
            return c.get("/api/_probe", headers=headers or {})

    def test_probe_all_ok_counts_zero_ok(self):
        """全通 + 计数全 0 → ok=true（staging 空库不误红——盲审 A-P1 判据）。"""
        resp = self._probe()
        assert resp.status_code == 200
        d = resp.json()
        assert d["ok"] is True
        assert d["checks"]["strategy_config"] == "ok:0"    # 0=ok
        assert len(d["checks"]) == 6

    def test_probe_hub_hb_empty_set_floor_not_ready(self):
        """批 66b 空集地板：SCAN 在场集空（hub 未起/键切换未达）→ not ready（vacuous 真空洞必须红）。"""
        from unittest.mock import patch, MagicMock
        from fastapi.testclient import TestClient
        from src.web_api.main import app
        conn = MagicMock(); conn.__enter__.return_value = conn
        conn.execute.return_value.fetchone.return_value = [0]
        r = MagicMock(); r.ping.return_value = True
        r.scan_iter.return_value = iter([])
        with patch("src.web_api.routes.system.get_conn", return_value=conn), \
             patch("redis.Redis.from_url", return_value=r):
            resp = TestClient(app).get("/api/_probe")
        assert resp.status_code == 200
        d = resp.json()
        assert d["ok"] is False and "在场集空" in d["checks"]["hub_hb"]

    def test_probe_hub_hb_stale_ts_not_ready(self):
        """批 66b ts 判龄：键在场 TTL>0 但 hash 内 ts 陈旧（>90s，旧心跳残留）→ not ready。"""
        from unittest.mock import patch, MagicMock
        from fastapi.testclient import TestClient
        from src.web_api.main import app
        import time as _time
        conn = MagicMock(); conn.__enter__.return_value = conn
        conn.execute.return_value.fetchone.return_value = [0]
        r = MagicMock(); r.ping.return_value = True; r.ttl.return_value = 60
        r.scan_iter.return_value = iter(["iface:hb:md:1"])
        r.hget.return_value = str(_time.time() - 300)   # 5 分钟前的心跳
        with patch("src.web_api.routes.system.get_conn", return_value=conn), \
             patch("redis.Redis.from_url", return_value=r):
            resp = TestClient(app).get("/api/_probe")
        assert resp.json()["ok"] is False

    def test_probe_hub_hb_non_digit_tail_ignored(self):
        """批 66b pattern 隔离：非数字尾段键（垂死裸键）不计入在场集。"""
        from unittest.mock import patch, MagicMock
        from fastapi.testclient import TestClient
        from src.web_api.main import app
        conn = MagicMock(); conn.__enter__.return_value = conn
        conn.execute.return_value.fetchone.return_value = [0]
        r = MagicMock(); r.ping.return_value = True; r.ttl.return_value = 60
        r.scan_iter.return_value = iter(["quant:hb:md-hub"])   # 裸键（无 :id 尾段）——scan_iter 匹配 * 但尾段非数字
        r.hget.return_value = str(0)
        with patch("src.web_api.routes.system.get_conn", return_value=conn), \
             patch("redis.Redis.from_url", return_value=r):
            resp = TestClient(app).get("/api/_probe")
        d = resp.json()
        assert d["ok"] is False   # 裸键不救空集（pattern 尾冒号+isdigit 双隔离钉）

    def test_probe_single_fail_ok_false_still_200(self):
        from unittest.mock import patch, MagicMock
        from fastapi.testclient import TestClient
        from src.web_api.main import app
        conn = MagicMock(); conn.__enter__.return_value = conn
        conn.execute.side_effect = RuntimeError("pg down")   # db+两计数都走 get_conn
        r = MagicMock(); r.ping.return_value = True; r.ttl.return_value = 60
        with patch("src.web_api.routes.system.get_conn", return_value=conn), \
             patch("redis.Redis.from_url", return_value=r):
            resp = TestClient(app).get("/api/_probe")
        assert resp.status_code == 200            # 恒 200，看 ok
        assert resp.json()["ok"] is False
        assert "pg down" in resp.json()["checks"]["db"]

    def test_probe_public_ip_403(self):
        assert self._probe({"X-Real-IP": "8.8.8.8"}).status_code == 403   # 注:203.0.113.x 是文档段,ipaddress 判 is_private=True

    def test_probe_private_ip_allowed(self):
        assert self._probe({"X-Real-IP": "10.1.2.3"}).status_code == 200

    def test_probe_malformed_header_403(self):
        """畸形头 fail-closed（盲审 B-P2）。"""
        assert self._probe({"X-Real-IP": "not-an-ip"}).status_code == 403


# ——— 资源阈值规则（批22）———

class TestResourceRules:
    def _snap_res(self, mem=0.0, disk=0.0, swap=0.0):
        snap = _snap()
        snap["resources"] = {
            "mem": {"total": 100, "used": 0, "pct": mem},
            "disk": {"total": 100, "used": 0, "pct": disk,
                     "paths": [{"path": "/", "total": 100, "used": 0, "pct": disk}]},
            "swap": {"total": 100, "used": 0, "pct": swap},
        }
        return snap

    def test_disk_critical_above_90(self):
        from src.health_monitor.monitor import evaluate
        findings, _ = evaluate(self._snap_res(disk=0.95))
        assert any(f["rule_id"] == "disk_high" and f["severity"] == "critical" for f in findings)

    def test_disk_warning_above_80(self):
        from src.health_monitor.monitor import evaluate
        findings, _ = evaluate(self._snap_res(disk=0.85))
        assert any(f["rule_id"] == "disk_high" and f["severity"] == "warning" for f in findings)

    def test_mem_critical_swap_warning(self):
        from src.health_monitor.monitor import evaluate
        findings, _ = evaluate(self._snap_res(mem=0.91, swap=0.85))
        assert any(f["rule_id"] == "mem_high" and f["severity"] == "critical" for f in findings)
        assert any(f["rule_id"] == "swap_high" and f["severity"] == "warning" for f in findings)

    def test_resources_missing_no_resource_findings(self):
        """resources 缺失=证据缺失，不判资源规则（D-F5 同款）。"""
        from src.health_monitor.monitor import evaluate
        findings, _ = evaluate(_snap())   # 无 resources 键
        assert not any(f["rule_id"] in ("mem_high", "disk_high", "swap_high") for f in findings)

    def test_disk_dilution_still_alerts_per_path(self):
        """盲审 A-P1：多挂载点聚合稀释（36%）但单路径 95% → 仍告 critical，component 带路径。"""
        from src.health_monitor.monitor import evaluate
        snap = self._snap_res()
        snap["resources"]["disk"] = {
            "total": 550, "used": 197, "pct": 0.36,
            "paths": [
                {"path": "/", "total": 500, "used": 150, "pct": 0.30},
                {"path": "/var/lib/postgresql", "total": 50, "used": 47, "pct": 0.95},
            ]}
        findings, _ = evaluate(snap)
        assert any(f["rule_id"] == "disk_high" and f["severity"] == "critical"
                   and f["component"] == "disk:/var/lib/postgresql" for f in findings)


class _FakeValkey:
    """run_check 状态机测试用最小 Valkey 假体（get/set/scan_iter/delete/hset/expire）。"""
    def __init__(self):
        self.d = {}

    def get(self, k):
        return self.d.get(k)

    def set(self, k, v, ex=None):
        self.d[k] = v

    def scan_iter(self, pat, count=None):
        import fnmatch
        for k in list(self.d):
            if fnmatch.fnmatch(k, pat):
                yield k

    def delete(self, k):
        self.d.pop(k, None)

    def hset(self, k, mapping=None):
        self.d[k] = mapping

    def expire(self, k, ttl):
        pass


class TestRunCheckStateMachine:
    """资源告警状态机（批22）：severity 存 state 键值、升级重发、降级不重发、证据缺失不假恢复。"""

    TS0 = 1800000150.0   # % 300 = 150 ≥ 30，避开 system_metric 采样窗

    def _snap_res(self, disk_pct, ts, with_resources=True):
        s = _snap()
        s["ts"] = ts
        if with_resources:
            s["resources"] = {
                "mem": {"total": 100, "used": 0, "pct": 0.1},
                "swap": {"total": 100, "used": 0, "pct": 0.0},
                "disk": {"total": 100, "used": 0, "pct": disk_pct,
                         "paths": [{"path": "/", "total": 100, "used": 0, "pct": disk_pct}]},
            }
        else:
            s.pop("resources", None)
        return s

    def _run(self, snap, fake):
        from unittest.mock import patch
        import src.health_monitor.monitor as M
        with patch("src.health_monitor.collector.collect", return_value=snap), \
             patch("src.health_monitor.collector._valkey", return_value=fake), \
             patch.object(M, "_in_session", return_value=False), \
             patch.object(M, "_hub_expected_ids", return_value=["1"]), \
             patch.object(M, "_write_event"), patch.object(M, "_notify"):
            return M.run_check()

    def test_warn_to_critical_upgrade_refires(self):
        from src.health_monitor.monitor import _STATE_PREFIX
        fake = _FakeValkey()
        key = _STATE_PREFIX + "disk_high:disk:/"
        r1 = self._run(self._snap_res(0.85, self.TS0), fake)          # 首触发 warning
        assert r1["new"] == 1 and fake.d.get(key) == "warning"
        r2 = self._run(self._snap_res(0.95, self.TS0 + 30), fake)     # 升级 critical → 重发
        assert r2["new"] == 1 and fake.d.get(key) == "critical"
        r3 = self._run(self._snap_res(0.95, self.TS0 + 60), fake)     # severity 不变 → 不重发
        assert r3["new"] == 0

    def test_critical_downgrade_no_refire(self):
        from src.health_monitor.monitor import _STATE_PREFIX
        fake = _FakeValkey()
        key = _STATE_PREFIX + "disk_high:disk:/"
        self._run(self._snap_res(0.95, self.TS0), fake)               # critical
        r2 = self._run(self._snap_res(0.85, self.TS0 + 30), fake)     # 降级 warning → 只更新键值不重发
        assert r2["new"] == 0 and fake.d.get(key) == "warning"

    def test_resources_missing_no_false_recovery(self):
        """resources 缺失=证据缺失：已触发的 disk_high 不判恢复（不产生假 recovery）。"""
        fake = _FakeValkey()
        r1 = self._run(self._snap_res(0.95, self.TS0), fake)
        assert r1["new"] == 1
        r2 = self._run(self._snap_res(0.0, self.TS0 + 30, with_resources=False), fake)
        assert r2["recovered"] == 0
        # 资源恢复且证据在 → 才判恢复
        r3 = self._run(self._snap_res(0.10, self.TS0 + 60), fake)
        assert r3["recovered"] == 1

    def test_thresholds_from_snap_config(self):
        """阈值配置驱动：snap["thresholds"] 自定义 warn 0.5 → 0.55 触发（覆盖缺省 0.6）。"""
        from src.health_monitor.monitor import evaluate
        snap = TestResourceRules()._snap_res(mem=0.55)
        snap["thresholds"] = {"mem": {"warn": 0.5, "crit": 0.9},
                              "disk": {"warn": 0.8, "crit": 0.9}, "swap": {"warn": 0.8}}
        findings, _ = evaluate(snap)
        assert any(f["rule_id"] == "mem_high" and f["severity"] == "warning" for f in findings)

    def test_kind_missing_only_skips_that_kind(self):
        """独立采集（周期不同）：disk None 只跳过磁盘，mem 正常判定。"""
        from src.health_monitor.monitor import evaluate
        snap = TestResourceRules()._snap_res(mem=0.95)
        snap["resources"]["disk"] = None
        findings, _ = evaluate(snap)
        assert any(f["rule_id"] == "mem_high" and f["severity"] == "critical" for f in findings)
        assert not any(f["rule_id"] == "disk_high" for f in findings)


# ——— 批 66b 新行为钉（防 mock 假绿——盲审 B-P2-6 补）———
import time as _t


class TestCollectorLegacyHub:
    def test_legacy_bare_key_not_collected(self, monkeypatch):
        """C4/M8：退役裸键不再收编为 hubs[0]——旧键读点必须为零。"""
        from unittest.mock import MagicMock
        from src.health_monitor import collector
        r = MagicMock()
        r.ping.return_value = True
        r.scan_iter.return_value = iter([])   # 无 per-code 键
        r.hgetall.return_value = {"gen": "5", "subs": "3", "ticks": "9", "bars": "2",
                                  "sess_ticks": "9", "dropped_pg": "0", "last_tick_ts": str(_t.time())}
        monkeypatch.setattr(collector, "_valkey", lambda: r)
        snap = collector.collect()
        assert snap["hubs"] == {} and 0 not in snap["hubs"]

    def test_per_account_preferred_over_legacy(self, monkeypatch):
        """per-code 键在场正常采集；裸键不参与。"""
        from unittest.mock import MagicMock
        from src.health_monitor import collector
        r = MagicMock()
        r.ping.return_value = True
        r.scan_iter.side_effect = lambda pattern, **k: (
            iter(["iface:hb:md:1"]) if "iface:hb:md" in str(pattern) else iter([]))

        def _hgetall(key):
            return ({"gen": "9", "subs": "1", "ticks": "1", "bars": "1", "sess_ticks": "1",
                     "dropped_pg": "0", "last_tick_ts": str(_t.time())}
                    if key == "iface:hb:md:1" else {"gen": "1"})
        r.hgetall.side_effect = _hgetall
        monkeypatch.setattr(collector, "_valkey", lambda: r)
        snap = collector.collect()
        assert "1" in snap["hubs"] and 0 not in snap["hubs"]


class TestHubExpectedIds:
    def test_provider_filtered_and_fail_closed(self, monkeypatch):
        """_hub_expected_ids：provider 白名单过滤（未注册行不进期望）+DB 失败降空集。"""
        from unittest.mock import MagicMock
        from src.health_monitor import monitor
        conn = MagicMock(); conn.__enter__.return_value = conn
        conn.execute.return_value.fetchall.return_value = [(1,), (3,)]
        monkeypatch.setattr("src.data_platform.db.get_conn", lambda: conn)
        ids = monitor._hub_expected_ids()
        assert ids == ["1", "3"]
        assert "enabled" not in conn.execute.call_args[0][0]   # I4：停用行仍在期望集
        monkeypatch.setattr("src.data_platform.db.get_conn",
                            MagicMock(side_effect=RuntimeError("db down")))
        assert monitor._hub_expected_ids() == []


# ——— 批78：CPU 卡+曲线 FIR（方案 flow/任务/批78 v2；盲审 P0-1/P0-2 回归钉在此）———

class TestBatch78CpuRules:
    @staticmethod
    def _snap_cpu(pct):
        snap = _snap()
        snap["resources"] = {
            "mem": {"total": 100, "used": 10, "pct": 0.1},
            "swap": {"total": 100, "used": 1, "pct": 0.01},
            "disk": {"total": 100, "used": 10, "pct": 0.1, "paths": []},
        }
        if pct is not None:
            snap["resources"]["cpu"] = {"pct": pct}   # cpu 形状只有 pct（无 total/used 字节）
        return snap

    def test_cpu_warning_at_085(self):
        """synthetic snap 无 thresholds——evaluate 兜底 dict 含 cpu（P0-2 钉：缺 cpu 即 KeyError）。
        批 171k：warn 阈值 0.7→0.8（晨窗治理）——0.85 档断言（0.75 现在是健康区间）。"""
        from src.health_monitor.monitor import evaluate
        snap = self._snap_cpu(0.85)
        # 与当前时钟解耦：171k 的 cpu warn 晨窗豁免（08:00-09:30 降级为 info）会让本断言在晨窗时段必红
        snap["thresholds"] = {"cpu": {"morning_window": "00:00-00:01"}}
        findings, _ = evaluate(snap)
        assert any(f["rule_id"] == "cpu_high" and f["severity"] == "warning"
                   and f["component"] == "cpu" for f in findings)

    def test_cpu_critical_at_095(self):
        from src.health_monitor.monitor import evaluate
        findings, _ = evaluate(self._snap_cpu(0.95))
        assert any(f["rule_id"] == "cpu_high" and f["severity"] == "critical" for f in findings)

    def test_cpu_absent_or_none_no_finding(self):
        """cpu 未采集（键缺/None）=证据缺失不判（D-F5 同款）。"""
        from src.health_monitor.monitor import evaluate
        for snap in (self._snap_cpu(None),):
            snap["resources"]["cpu"] = None
            findings, _ = evaluate(snap)
            assert not any(f["rule_id"] == "cpu_high" for f in findings)

    def test_cpu_normal_below_warn(self):
        from src.health_monitor.monitor import evaluate
        findings, _ = evaluate(self._snap_cpu(0.5))
        assert not any(f["rule_id"] == "cpu_high" for f in findings)


class TestBatch78Prometheus:
    def test_render_cpu_single_family_no_keyerror(self):
        """P0-1 回归钉：cpu dict 无 used/total，render 硬下标必 KeyError→/metrics 500。"""
        from src.health_monitor.collector import render_prometheus
        text = render_prometheus({"resources": {"cpu": {"pct": 0.4213}}})
        assert "quant_res_cpu_pct 0.4213" in text
        assert "quant_res_cpu_used_bytes" not in text
        assert "quant_res_cpu_total_bytes" not in text

    def test_render_cpu_none_skipped(self):
        from src.health_monitor.collector import render_prometheus
        text = render_prometheus({"resources": {"cpu": None}})
        assert "quant_res_cpu" not in text

    def test_render_mem_bytes_families_intact(self):
        """既有 kind 行为不变（used/total/pct 三族保留）。"""
        from src.health_monitor.collector import render_prometheus
        text = render_prometheus({"resources": {"mem": {"total": 100, "used": 50, "pct": 0.5}}})
        assert "quant_res_mem_used_bytes 50" in text
        assert "quant_res_mem_total_bytes 100" in text
        assert "quant_res_mem_pct 0.5" in text


class TestBatch78WindowAvg:
    def test_full_five_point(self):
        from src.health_monitor.monitor import _window_avg
        assert _window_avg([1, 2, 3, 4, 5]) == 3

    def test_partial_window(self):
        """不足 5 行用可得行全量平均（表初始不断曲线）。"""
        from src.health_monitor.monitor import _window_avg
        assert _window_avg([1]) == 1
        assert _window_avg([1, 2]) == 1.5

    def test_empty_returns_none(self):
        from src.health_monitor.monitor import _window_avg
        assert _window_avg([]) is None


class TestBatch78CfgChain:
    def test_read_cfg_defaults_include_cpu(self):
        """P0-2 回归钉：_CFG_KEYS/_DEF_THRESHOLDS 缺 cpu → thr["cpu"] KeyError → 30s 链崩。"""
        from unittest.mock import patch
        from src.health_monitor import collector
        collector._CFG_CACHE.update({"thresholds": None, "periods": None, "ts": 0.0})
        with patch("src.data_platform.db.get_conn", side_effect=RuntimeError("db down")):
            thr, periods = collector._read_cfg()
        assert thr["cpu"] == {"warn": 0.8, "crit": 0.9}   # 批 171k：0.7→0.8
        assert periods["cpu"] == 30
        collector._CFG_CACHE.update({"thresholds": None, "periods": None, "ts": 0.0})

    def test_system_config_bounds_include_cpu_keys(self):
        from src.web_api.routes.system import SYSTEM_CONFIG_BOUNDS
        for k in ("alert_cpu_warn", "alert_cpu_crit", "collect_period_cpu"):
            assert k in SYSTEM_CONFIG_BOUNDS


class TestBatch78MetricsApi:
    @pytest.fixture
    def admin_client(self):
        """与 TestEndpoints.admin_client 同款（类内 fixture 不可跨类——本类自备）。"""
        from fastapi.testclient import TestClient
        from src.web_api.main import app
        from src.web_api import auth as _auth
        from unittest.mock import patch as _patch
        with _patch.object(_auth, "verify_jwt",
                           return_value={"sub": "1", "username": "admin", "role": "admin"}):
            client = TestClient(app)
            client.headers.update({"Authorization": "Bearer test-token"})
            yield client

    def test_metrics_shape_cpu_and_avg(self, admin_client, monkeypatch):
        """/api/system/metrics：resources.cpu + series[].used_avg + series.cpu 过滤 NULL 行。"""
        from datetime import datetime, timezone
        from unittest.mock import MagicMock
        from src.web_api.routes import system as sysmod
        from src.health_monitor import collector

        # 阈值走缓存（免 _read_cfg 打真 DB）；_METRICS_CACHE 清零强制重查
        collector._CFG_CACHE.update({"thresholds": {"cpu": {"warn": 0.7, "crit": 0.9}},
                                     "periods": {"cpu": 30}, "ts": time.time()})
        sysmod._METRICS_CACHE.update({"ts": 0.0})

        dt = datetime(2026, 9, 28, 10, 0, tzinfo=timezone.utc)
        latest_row = (100, 50, 100, 10, 200, 100, 0.55, 49.0, 9.5, 99.0, 0.52)   # 11 列（SELECT 无 ts）
        series_row = (dt, 100, 50, 100, 10, 200, 100, 0.55, 49.0, 9.5, 99.0, 0.52)   # 12 列（ts 前置）
        series_row_old = (dt, 100, 50, 100, 10, 200, 100, None, 49.0, 9.5, 99.0, 0.52)   # cpu NULL=历史行
        mock_conn = MagicMock()
        mock_conn.__enter__.return_value = mock_conn
        cur_latest = MagicMock()
        cur_latest.fetchone.return_value = latest_row
        cur_series = MagicMock()
        cur_series.fetchall.return_value = [series_row, series_row_old]
        mock_conn.execute.side_effect = [cur_latest, cur_series]
        monkeypatch.setattr(sysmod, "get_conn", lambda: mock_conn)

        r = admin_client.get("/api/system/metrics")
        assert r.status_code == 200
        body = r.json()
        assert body["resources"]["cpu"]["pct"] == 0.55
        assert body["series"]["mem"][0]["used_avg"] == 49.0
        assert body["series"]["disk"][0]["used_avg"] == 99.0
        assert len(body["series"]["cpu"]) == 1          # cpu NULL 历史行被过滤（免疫前端 null 断点）
        assert body["series"]["cpu"][0]["used"] == 0.55
        assert body["series"]["cpu"][0]["used_avg"] == 0.52
        # B-P2-3：进程级缓存写后必重置（防测试序耦合——套件加序/并行即脆）
        collector._CFG_CACHE.update({"thresholds": None, "periods": None, "ts": 0.0})
        sysmod._METRICS_CACHE.update({"ts": 0.0, "payload": {}})


class TestBatch78Persist:
    def test_run_check_persists_12_cols_with_fir(self, monkeypatch):
        """落库段钉（双盲 A/B 同判 P1）：SELECT per-kind WHERE IS NOT NULL+LIMIT 4；
        INSERT 12 列名序+ON CONFLICT；params 逐位=含当前行的 5 点均值窗组装。"""
        from unittest.mock import MagicMock
        from src.health_monitor import monitor, collector

        ts = float(int(time.time()) // 60 * 60 + 5)   # 每分 :05s——命中 %60<30 落库窗
        snap = {"ts": ts, "units": {}, "deps": {}, "hubs": {}, "tasks": {},
                "resources": {"mem": {"total": 100, "used": 60, "pct": 0.6},
                              "swap": {"total": 100, "used": 10, "pct": 0.1},
                              "disk": {"total": 100, "used": 80, "pct": 0.8, "paths": []},
                              "cpu": {"pct": 0.5}},
                "thresholds": {"mem": {"warn": 0.61, "crit": 0.9}, "swap": {"warn": 0.8},
                               "disk": {"warn": 0.81, "crit": 0.9}, "cpu": {"warn": 0.7, "crit": 0.9}}}
        monkeypatch.setattr(collector, "collect", lambda now=None: snap)
        monkeypatch.setattr(monitor, "_hub_expected_ids", lambda: [])

        class FakeR:
            def get(self, k): return None
            def set(self, k, v, ex=None): pass
            def scan_iter(self, pattern, count=None): return iter([])
            def hset(self, k, mapping=None, **kw): pass
            def expire(self, k, t): pass
        monkeypatch.setattr(collector, "_valkey", lambda: FakeR())
        monkeypatch.setattr(monitor, "_notify", lambda *a, **k: None)
        monkeypatch.setattr(monitor, "_write_event", lambda *a, **k: None)

        conn = MagicMock()
        conn.__enter__.return_value = conn
        _prev = {"mem": [10, 20, 30, 40], "swap": [10, 20, 30, 40],
                 "disk": [10, 20, 30, 40], "cpu": [0.1, 0.2, 0.3, 0.4]}

        def _exec(sql, *args):
            cur = MagicMock()
            if sql.startswith("INSERT INTO system_metric"):
                return cur
            for kind, vals in _prev.items():
                if sql.startswith(f"SELECT {kind}_used"):
                    assert f"WHERE {kind}_used IS NOT NULL" in sql and "LIMIT 4" in sql, \
                        "FIR 窗口查询必须 per-kind 过滤 NULL 并限 4 行"
                    cur.fetchall.return_value = [(v,) for v in vals]
                    break
            return cur
        conn.execute.side_effect = _exec

        import src.data_platform.db as db
        monkeypatch.setattr(db, "get_conn", lambda: conn)

        monitor.run_check()

        inserts = [c for c in conn.execute.call_args_list
                   if c.args[0].startswith("INSERT INTO system_metric")]
        assert len(inserts) == 1
        sql_i, params = inserts[0].args
        for col in ("cpu_used", "mem_used_avg", "swap_used_avg", "disk_used_avg", "cpu_used_avg"):
            assert col in sql_i
        assert "ON CONFLICT (ts) DO NOTHING" in sql_i
        assert len(params) == 12
        assert params[0] == ts                 # to_timestamp 参数位
        assert params[7] == 0.5                # cpu_used（pct 真值）
        assert params[8] == (10 + 20 + 30 + 40 + 60) / 5     # mem_used_avg
        assert params[9] == (10 + 20 + 30 + 40 + 10) / 5     # swap_used_avg
        assert params[10] == (10 + 20 + 30 + 40 + 80) / 5    # disk_used_avg
        assert params[11] == (0.1 + 0.2 + 0.3 + 0.4 + 0.5) / 5   # cpu_used_avg
        conn.commit.assert_called()

    def test_cpu_recovery_exempt_when_evidence_missing(self, monkeypatch):
        """res_evidence cpu_high：cpu 采集缺失（None）不清 state 键、不发假恢复（D-F5 同款）。"""
        from unittest.mock import MagicMock
        from src.health_monitor import monitor, collector

        snap = {"ts": float(int(time.time()) // 60 * 60 + 5), "units": {}, "deps": {},
                "hubs": {}, "tasks": {},
                "resources": {"mem": {"total": 100, "used": 10, "pct": 0.1},
                              "swap": {"total": 100, "used": 1, "pct": 0.01},
                              "disk": {"total": 100, "used": 10, "pct": 0.1, "paths": []},
                              "cpu": None},   # 采集缺失
                "thresholds": {"mem": {"warn": 0.6, "crit": 0.9}, "swap": {"warn": 0.8},
                               "disk": {"warn": 0.8, "crit": 0.9}, "cpu": {"warn": 0.7, "crit": 0.9}}}
        monkeypatch.setattr(collector, "collect", lambda now=None: snap)
        monkeypatch.setattr(monitor, "_hub_expected_ids", lambda: [])

        _STATE_KEY = "quant:hm:state:cpu_high:cpu"
        _deleted = []

        class FakeR:
            _d = {_STATE_KEY: "warning"}
            def get(self, k): return self._d.get(k)
            def set(self, k, v, ex=None): self._d[k] = v
            def delete(self, *ks): _deleted.extend(ks); [self._d.pop(k, None) for k in ks]
            def scan_iter(self, pattern, count=None):
                return iter([k for k in self._d if k.startswith("quant:hm:state:")])
            def hset(self, k, mapping=None, **kw): pass
            def expire(self, k, t): pass
        monkeypatch.setattr(collector, "_valkey", lambda: FakeR())
        notified = []
        monkeypatch.setattr(monitor, "_notify", lambda *a, **k: notified.append(a))
        monkeypatch.setattr(monitor, "_write_event", lambda *a, **k: None)

        monitor.run_check()
        assert _STATE_KEY not in _deleted, "cpu 采集缺失期不得清 state 键（证据缺失≠恢复）"
        assert not any("恢复" in str(a[1]) and "cpu" in str(a[1]) for a in notified)

    def test_collect_cpu_scales_to_ratio(self, monkeypatch):
        """psutil 百分比 → 0-1 pct 归一。"""
        import sys, types
        monkeypatch.setitem(sys.modules, "psutil",
                            types.SimpleNamespace(cpu_percent=lambda interval=None: 42.13))
        from src.health_monitor.collector import _collect_cpu
        assert _collect_cpu() == {"pct": 0.4213}


def test_threshold_kind_sets_consistent():
    """P2-8：_DEF_THRESHOLDS/_DEF_PERIODS 的 kind 集 == _CFG_KEYS 的 kind 集（键集守门，新增 kind 忘同步即红）。"""
    from src.health_monitor import collector
    thr_kinds = set(collector._DEF_THRESHOLDS)
    per_kinds = set(collector._DEF_PERIODS)
    cfg_thr_kinds = {v[1] for v in collector._CFG_KEYS["thresholds"].values()}
    cfg_per_kinds = {v[1] for v in collector._CFG_KEYS["periods"].values()}
    assert thr_kinds == cfg_thr_kinds == {"mem", "disk", "swap", "cpu"}
    assert per_kinds == cfg_per_kinds == {"mem", "disk", "swap", "cpu"}

# ——— 批219：runner task 心跳过期告警 task_hb_lost ———

class TestTaskHbLost:
    def test_present_heartbeat_no_alert(self):
        from src.health_monitor.monitor import evaluate
        f, s = evaluate(_snap(task_expected={"7": 500},
                              task_expected_evidence=True,
                              tasks={"7": {"md": "hub", "bars": 1, "lag": 0, "frozen": 0}}))
        assert not any(x["rule_id"] == "task_hb_lost" for x in f)
        assert s["task_hb_lost_streak"]["7"] == 0

    def test_missing_after_grace_needs_three_rounds(self):
        from src.health_monitor.monitor import evaluate
        snap = _snap(task_expected={"7": 200}, task_expected_evidence=True, tasks={})
        f1, s1 = evaluate(snap)
        f2, s2 = evaluate(snap, s1)
        f3, s3 = evaluate(snap, s2)
        assert not any(x["rule_id"] == "task_hb_lost" for x in f1 + f2)
        fired = [x for x in f3 if x["rule_id"] == "task_hb_lost"]
        assert fired and fired[0]["severity"] == "critical" and fired[0]["component"] == "task-7"
        assert s3["task_hb_lost_streak"]["7"] == 3

    def test_missing_within_startup_grace_not_counted(self):
        from src.health_monitor.monitor import evaluate
        snap = _snap(task_expected={"7": 60}, task_expected_evidence=True, tasks={})
        s = None
        for _ in range(4):
            f, s = evaluate(snap, s)
            assert not any(x["rule_id"] == "task_hb_lost" for x in f)
            assert s["task_hb_lost_streak"]["7"] == 0

    def test_missing_then_present_resets_streak(self):
        from src.health_monitor.monitor import evaluate
        miss = _snap(task_expected={"7": 200}, task_expected_evidence=True, tasks={})
        ok = _snap(task_expected={"7": 200}, task_expected_evidence=True,
                   tasks={"7": {"md": "hub", "bars": 1, "lag": 0, "frozen": 0}})
        _, s = evaluate(miss)
        _, s = evaluate(miss, s)
        f_ok, s_ok = evaluate(ok, s)
        assert not any(x["rule_id"] == "task_hb_lost" for x in f_ok)
        assert s_ok["task_hb_lost_streak"]["7"] == 0
        f1, s1 = evaluate(miss, s_ok)
        assert not any(x["rule_id"] == "task_hb_lost" for x in f1)
        assert s1["task_hb_lost_streak"]["7"] == 1

    def test_valkey_down_or_missing_evidence_suppresses(self):
        from src.health_monitor.monitor import evaluate
        f, s = evaluate(_snap(deps={"postgres": True, "valkey": False},
                              task_expected={"7": 500}, task_expected_evidence=True, tasks={}))
        assert not any(x["rule_id"] == "task_hb_lost" for x in f)
        assert s["task_hb_lost_streak"] == {}
        f2, _ = evaluate(_snap(task_expected={"7": 500}, task_expected_evidence=False, tasks={}))
        assert not any(x["rule_id"] == "task_hb_lost" for x in f2)
        f3, _ = evaluate(_snap(task_expected=None, task_expected_evidence=True, tasks={}))
        assert not any(x["rule_id"] == "task_hb_lost" for x in f3)

    def test_task_expected_ids_normal_and_error(self, monkeypatch):
        from src.health_monitor import monitor
        from src.data_platform import db

        class _Cur:
            def fetchall(self):
                return [(7, 200), (8, 0)]

        class _Ctx:
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
            def execute(self, sql, args=()):
                assert "status='running'" in sql
                return _Cur()

        monkeypatch.setattr(db, "get_conn", lambda: _Ctx())
        assert monitor._task_expected_ids() == ({"7": 200, "8": 0}, True)

        def _boom():
            raise RuntimeError("db down")
        monkeypatch.setattr(db, "get_conn", _boom)
        assert monitor._task_expected_ids() == ({}, False)


class _FakeR:
    def __init__(self):
        self.d = {}
    def get(self, k):
        return self.d.get(k)
    def set(self, k, v, ex=None):
        self.d[k] = v
    def delete(self, k):
        self.d.pop(k, None)
    def scan_iter(self, pat, count=100):
        import fnmatch
        for k in list(self.d):
            if fnmatch.fnmatch(k, pat):
                yield k
    def hset(self, k, mapping=None):
        self.d[k] = mapping
    def expire(self, k, ttl):
        pass


def test_run_check_persists_task_hb_streak_and_fires(monkeypatch):
    from src.health_monitor import monitor, collector
    r = _FakeR()
    snap = _snap(ts=100.0, tasks={}, task_expected=None, task_expected_evidence=True)
    monkeypatch.setattr(collector, "collect", lambda: snap)
    monkeypatch.setattr(collector, "_valkey", lambda: r)
    monkeypatch.setattr(monitor, "_hub_expected_ids", lambda: [])
    monkeypatch.setattr(monitor, "_task_expected_ids", lambda: ({"7": 200}, True))
    got = []
    monkeypatch.setattr(monitor, "_notify", lambda sev, title, body, code=None: got.append((sev, title)))
    monkeypatch.setattr(monitor, "_write_event", lambda *a, **k: None)
    monitor.run_check()
    monitor.run_check()
    assert not any("task_hb_lost" in t for _, t in got)
    monitor.run_check()
    assert any(sev == "critical" and "task_hb_lost" in t for sev, t in got)
    assert '"7": 3' in r.d[monitor._TASK_HB_STREAK_KEY]


def test_run_check_skips_task_recovery_when_evidence_missing(monkeypatch):
    from src.health_monitor import monitor, collector
    r = _FakeR()
    r.d["quant:hm:state:task_hb_lost:task-7"] = "critical"
    snap = _snap(ts=100.0, tasks={}, task_expected=None, task_expected_evidence=True)
    monkeypatch.setattr(collector, "collect", lambda: snap)
    monkeypatch.setattr(collector, "_valkey", lambda: r)
    monkeypatch.setattr(monitor, "_hub_expected_ids", lambda: [])
    monkeypatch.setattr(monitor, "_task_expected_ids", lambda: ({}, False))
    got = []
    monkeypatch.setattr(monitor, "_notify", lambda sev, title, body, code=None: got.append(title))
    monkeypatch.setattr(monitor, "_write_event", lambda *a, **k: None)
    monitor.run_check()
    assert "quant:hm:state:task_hb_lost:task-7" in r.d
    assert not any("task_hb_lost" in t for t in got)

    # 证据恢复且心跳在 present → 正常产生恢复
    monkeypatch.setattr(monitor, "_task_expected_ids", lambda: ({"7": 200}, True))
    snap["tasks"] = {"7": {"md": "hub", "bars": 1, "lag": 0, "frozen": 0}}
    monitor.run_check()
    assert any("task_hb_lost" in t for t in got)

def test_run_check_task_stopped_produces_recovery(monkeypatch):
    from src.health_monitor import monitor, collector
    r = _FakeR()
    r.d["quant:hm:state:task_hb_lost:task-7"] = "critical"
    snap = _snap(ts=100.0, tasks={}, task_expected=None, task_expected_evidence=True)
    monkeypatch.setattr(collector, "collect", lambda: snap)
    monkeypatch.setattr(collector, "_valkey", lambda: r)
    monkeypatch.setattr(monitor, "_hub_expected_ids", lambda: [])
    monkeypatch.setattr(monitor, "_task_expected_ids", lambda: ({}, True))
    got = []
    monkeypatch.setattr(monitor, "_notify", lambda sev, title, body, code=None: got.append(title))
    monkeypatch.setattr(monitor, "_write_event", lambda *a, **k: None)
    monitor.run_check()
    assert "quant:hm:state:task_hb_lost:task-7" not in r.d
    assert any("task_hb_lost" in t for t in got)


def test_run_check_valkey_down_skips_task_recovery(monkeypatch):
    from src.health_monitor import monitor, collector
    r = _FakeR()
    r.d["quant:hm:state:task_hb_lost:task-7"] = "critical"
    snap = _snap(ts=100.0, deps={"postgres": True, "valkey": False},
                 tasks={}, task_expected=None, task_expected_evidence=True)
    monkeypatch.setattr(collector, "collect", lambda: snap)
    monkeypatch.setattr(collector, "_valkey", lambda: r)
    monkeypatch.setattr(monitor, "_hub_expected_ids", lambda: [])
    monkeypatch.setattr(monitor, "_task_expected_ids", lambda: ({"7": 200}, True))
    got = []
    monkeypatch.setattr(monitor, "_notify", lambda sev, title, body, code=None: got.append(title))
    monkeypatch.setattr(monitor, "_write_event", lambda *a, **k: None)
    monitor.run_check()
    assert "quant:hm:state:task_hb_lost:task-7" in r.d
    assert not any("task_hb_lost" in t for t in got)


def test_run_check_loads_persisted_task_streak(monkeypatch):
    from src.health_monitor import monitor, collector
    r = _FakeR()
    r.d[monitor._TASK_HB_STREAK_KEY] = '{"7": 2}'
    snap = _snap(ts=100.0, tasks={}, task_expected=None, task_expected_evidence=True)
    monkeypatch.setattr(collector, "collect", lambda: snap)
    monkeypatch.setattr(collector, "_valkey", lambda: r)
    monkeypatch.setattr(monitor, "_hub_expected_ids", lambda: [])
    monkeypatch.setattr(monitor, "_task_expected_ids", lambda: ({"7": 200}, True))
    got = []
    monkeypatch.setattr(monitor, "_notify", lambda sev, title, body, code=None: got.append((sev, title)))
    monkeypatch.setattr(monitor, "_write_event", lambda *a, **k: None)
    monitor.run_check()
    assert any(sev == "critical" and "task_hb_lost" in t for sev, t in got)
    assert '"7": 3' in r.d[monitor._TASK_HB_STREAK_KEY]
