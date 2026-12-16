"""批189：部署载体集与 registry 载体集等价（I4：进程 ⇔ 行存在 ∧ provider 声明该角色载体）。

守门三件：
1. `deploy_td_exec_providers` == registry 交易域「有 execution 端口」的 provider（P4c 前只有 xtp）；
2. 各 inventory 的 `deploy_hub_md_providers` == registry 行情域已登记 provider；
3. wrapper 的选择 SQL 不得以 `enabled`/`impl` 当就绪条件（那会把「建进程」偷换成「配置开关」）。
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]   # repo root
DEPLOY = ROOT / "deploy"


def _yaml_list(path: Path, key: str) -> list[str]:
    text = path.read_text(encoding="utf-8")
    m = re.search(rf"^{key}\s*:\s*\[([^\]]*)\]", text, re.M)
    assert m, f"{path} 缺 {key}"
    return [x.strip() for x in m.group(1).split(",") if x.strip()]


def _registry_sets() -> tuple[set[str], set[str]]:
    import src.providers as p
    p.ensure_registered()
    from src.registry import DOMAIN_MARKET, DOMAIN_TRADING, registered
    market = {prov for (dom, prov) in registered() if dom == DOMAIN_MARKET}
    trade = {prov for (dom, prov) in registered() if dom == DOMAIN_TRADING}
    # 批193：部署波次应对齐**可激活**集（active_exec_providers），非 declared 声明集。
    from src.registry import active_exec_providers
    exec_active = active_exec_providers()
    return market, exec_active


def test_td_exec_provider_list_matches_carriers():
    _, exec_capable = _registry_sets()
    listed = set(_yaml_list(DEPLOY / "inventory/group_vars/all.yml", "deploy_td_exec_providers"))
    assert listed == exec_capable, f"group_vars {sorted(listed)} ≠ registry {sorted(exec_capable)}"


def test_hub_provider_lists_match_carriers():
    market, _ = _registry_sets()
    for name in ("quant-prod.yml", "quant-staging.yml", "sandbox.yml"):
        listed = set(_yaml_list(DEPLOY / "inventory/group_vars" / name, "deploy_hub_md_providers"))
        assert listed == market, f"{name}: {sorted(listed)} ≠ {sorted(market)}"


def test_hbcheck_expected_providers_match_group_vars():
    """hbcheck 独立装位，白名单字面量必须与 group_vars 等价（否则期望集分裂=假告警）。"""
    listed = set(_yaml_list(DEPLOY / "inventory/group_vars/quant-prod.yml", "deploy_hub_md_providers"))
    text = (DEPLOY / "wrappers/quant-hbcheck").read_text(encoding="utf-8")
    m = re.search(r'HB_MD_PROVIDERS="([^"]+)"', text)
    assert m, "hbcheck 缺行情 provider 白名单"
    embedded = {x.strip().strip("'") for x in m.group(1).split(",")}
    assert embedded == listed, f"hbcheck {sorted(embedded)} ≠ group_vars {sorted(listed)}"


def test_wrapper_does_not_gate_units_on_enabled_or_impl():
    """I4：enabled 只管干活/空转；impl 只是形态标记——都不得进入单元选择条件。"""
    text = (DEPLOY / "wrappers/quant-dbro").read_text(encoding="utf-8")
    sqls = [ln for ln in text.splitlines()
            if ("FROM market_interface" in ln or "FROM trade_interface" in ln) and "SELECT" in ln]
    assert sqls, "wrapper 里找不到选表 SQL"
    for ln in sqls:
        assert "enabled" not in ln, ln
        assert "impl" not in ln, ln

def test_hbcheck_ttl_single_source_and_arg_passing():
    """hbcheck 判龄阈值与 pulse.HEARTBEAT_TTL_S 同源且字面量唯一，并经 heredoc argv 传入 Python。"""
    from src.strategy_framework.runtime.pulse import HEARTBEAT_TTL_S
    text = (DEPLOY / "wrappers/quant-hbcheck").read_text(encoding="utf-8")
    matches = re.findall(r"^HB_TTL_S=(\d+)\b", text, re.M)
    assert len(matches) == 1, f"HB_TTL_S 字面量须唯一: {matches}"
    assert int(matches[0]) == HEARTBEAT_TTL_S
    assert "age > 90" not in text
    assert '"$HB_TTL_S" <<\'PYEOF\'' in text
    assert "HB_TTL_S = int(sys.argv[5])" in text


def test_hbcheck_behavior_cases(tmp_path):
    """假 psql + 假 redis 真跑无参路径：通过/陈旧/缺字段/TTL/空期望集/阈值来自 argv。"""
    import os
    import subprocess
    import sys
    root = tmp_path / "root"
    venv_bin = root / "shared" / "venv" / "bin"
    venv_bin.mkdir(parents=True)
    (venv_bin / "python").symlink_to(sys.executable)
    fake = tmp_path / "psql"
    fake.write_text(
        "#!/usr/bin/env bash\n"
        "if [ \"$HB_FAKE_EMPTY\" = 1 ]; then exit 0; fi\n"
        "echo md-xtp\n",
        encoding="utf-8")
    fake.chmod(0o755)
    pymod = tmp_path / "pymod"
    pymod.mkdir()
    (pymod / "redis.py").write_text(
        "import os, time\n"
        "class _R:\n"
        "    def ttl(self, k): return int(os.environ.get('HB_FAKE_TTL','60'))\n"
        "    def hkeys(self, k):\n"
        "        f = ['enabled','working','subs','bars','sess_ticks','last_tick_ts','ts','pid','gen']\n"
        "        if os.environ.get('HB_FAKE_MISSING'): f.remove(os.environ['HB_FAKE_MISSING'])\n"
        "        return f\n"
        "    def hget(self, k, f):\n"
        "        if f == 'ts': return str(time.time() - float(os.environ.get('HB_FAKE_AGE','5')))\n"
        "        return '1'\n"
        "class Redis:\n"
        "    @staticmethod\n"
        "    def from_url(url, **kw): return _R()\n",
        encoding="utf-8")
    base_env = {**os.environ,
                "QUANT_DEPLOY_ROOT": str(root),
                "PATH": f"{tmp_path}:{os.environ['PATH']}",
                "PYTHONPATH": str(pymod),
                "HB_FAKE_AGE": "5"}
    r = subprocess.run(["bash", str(DEPLOY / "wrappers/quant-hbcheck")],
                       capture_output=True, text=True, env=base_env, timeout=30)
    assert r.returncode == 0 and "✓ 行 code=md-xtp" in r.stdout, r.stderr

    stale_env = {**base_env, "HB_FAKE_AGE": "200"}
    r = subprocess.run(["bash", str(DEPLOY / "wrappers/quant-hbcheck")],
                       capture_output=True, text=True, env=stale_env, timeout=30)
    assert r.returncode != 0 and "心跳陈旧" in r.stderr

    missing_env = {**base_env, "HB_FAKE_MISSING": "gen"}
    r = subprocess.run(["bash", str(DEPLOY / "wrappers/quant-hbcheck")],
                       capture_output=True, text=True, env=missing_env, timeout=30)
    assert r.returncode != 0 and "缺字段" in r.stderr

    ttl_env = {**base_env, "HB_FAKE_TTL": "0"}
    r = subprocess.run(["bash", str(DEPLOY / "wrappers/quant-hbcheck")],
                       capture_output=True, text=True, env=ttl_env, timeout=30)
    assert r.returncode != 0 and "缺失/过期" in r.stderr

    empty_env = {**base_env, "HB_FAKE_EMPTY": "1"}
    r = subprocess.run(["bash", str(DEPLOY / "wrappers/quant-hbcheck")],
                       capture_output=True, text=True, env=empty_env, timeout=30)
    assert r.returncode == 0 and "期望集空" in r.stdout

    copy = tmp_path / "hbcheck_custom"
    copy.write_text((DEPLOY / "wrappers/quant-hbcheck").read_text(encoding="utf-8")
                    .replace("HB_TTL_S=90", "HB_TTL_S=300"), encoding="utf-8")
    r = subprocess.run(["bash", str(copy)], capture_output=True, text=True,
                       env={**stale_env}, timeout=30)
    assert r.returncode == 0, r.stderr
