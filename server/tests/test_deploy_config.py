"""批192a · deploy_markets reader 守门（行为级、原因码可分辨、失败留痕）。

钉"路径不可分辨"反面：五类失败各自 reason 码；ensure 的 SystemExit(78)+error 日志。
"""
from __future__ import annotations

import pytest

from src.quant_common.deploy_config import (
    REASON_BAD_FIELD, REASON_BAD_TOML, REASON_EMPTY, REASON_MISSING_FILE,
    REASON_UNKNOWN_MARKET, DeployConfigError, ensure_deploy_markets,
    load_deploy_markets,
)


def _write(tmp_path, content: str):
    p = tmp_path / "deploy.toml"
    p.write_text(content, encoding="utf-8")
    return p


def test_valid_dual_market(tmp_path):
    p = _write(tmp_path, 'deploy_markets = ["astock", "crypto"]\n')
    assert load_deploy_markets(p) == ("astock", "crypto")


def test_valid_single_market(tmp_path):
    p = _write(tmp_path, 'deploy_markets = ["astock"]\n')
    assert load_deploy_markets(p) == ("astock",)


@pytest.mark.parametrize("make,reason", [
    (lambda t: t / "missing.toml", REASON_MISSING_FILE),           # 文件缺失
    (lambda t: _write(t, "deploy_markets = [oops\n"), REASON_BAD_TOML),  # TOML 语法错
    (lambda t: _write(t, 'deploy_markets = "astock"\n'), REASON_BAD_FIELD),  # 非 list
    (lambda t: _write(t, "deploy_markets = [1, 2]\n"), REASON_BAD_FIELD),    # 元素非 str
    (lambda t: _write(t, 'deploy_markets = ["mars"]\n'), REASON_UNKNOWN_MARKET),  # 未知市场
    (lambda t: _write(t, "deploy_markets = []\n"), REASON_EMPTY),   # 空列表
])
def test_failure_reasons_distinguishable(tmp_path, make, reason):
    p = make(tmp_path)
    with pytest.raises(DeployConfigError, match=reason):
        load_deploy_markets(p)


def test_ensure_success_logs_parsed_value(tmp_path, caplog):
    p = _write(tmp_path, 'deploy_markets = ["astock", "crypto"]\n')
    with caplog.at_level("INFO", logger="src.quant_common.deploy_config"):
        out = ensure_deploy_markets(p)
    assert out == ("astock", "crypto")
    assert "deploy_markets=" in caplog.text
    assert "astock" in caplog.text


def test_ensure_bad_config_exits_78_and_logs(tmp_path, caplog):
    p = _write(tmp_path, 'deploy_markets = "astock"\n')
    with caplog.at_level("ERROR", logger="src.quant_common.deploy_config"):
        with pytest.raises(SystemExit) as ei:
            ensure_deploy_markets(p)
    assert ei.value.code == 78
    assert "deploy_markets 配置错误 reason=" in caplog.text
    assert REASON_BAD_FIELD in caplog.text


def test_staging_wave_covers_manual_md_hub():
    """staging 手工起的 md-hub 必须在波次里，否则回滚后钉旧版（三次复现）。"""
    from pathlib import Path
    p = Path(__file__).resolve().parents[2] / "deploy" / "inventory" / "group_vars" / "quant-staging.yml"
    text = p.read_text(encoding="utf-8")
    assert "quant-md-hub@md-xtp.service" in text
    assert "quant-md-hub@md-emt-emq.service" in text
