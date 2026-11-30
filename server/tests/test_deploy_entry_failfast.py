"""批192e · 入口 fail-fast（真 SystemExit(78) 透出，不被 lifespan/click 吞）。

钉双盲审 A 复审 P0-1 反面：web ensure 必须在模块顶层（非 lifespan），
celery 在 app 构建前、md_hub 在建连前；经真 import 链断言 78 透出，
禁止直接 asyncio.run(_lifespan) 自证（路径不可分辨）。
"""
from __future__ import annotations

import importlib
import sys

import pytest


@pytest.fixture(autouse=True)
def _clean_imports():
    """每个测试后清理相关模块，避免 reload 污染其他测试。"""
    yield
    for m in list(sys.modules):
        if m in ("src.web_api.main", "src.scheduler.app", "src.md_hub.main"):
            del sys.modules[m]


def _patch_ensure_fail(monkeypatch):
    """patch reader 源模块，使 ensure 抛 SystemExit(78)（模拟坏配置）。"""
    from src.quant_common import deploy_config
    def boom(*a, **kw):
        raise SystemExit(78)
    monkeypatch.setattr(deploy_config, "load_deploy_markets", boom)


def test_web_module_top_level_exits_78(monkeypatch):
    monkeypatch.delenv("QUANT_ENFORCE_DEPLOY_MARKETS", raising=False)
    mod = importlib.import_module("src.web_api.main")  # 闸关时先加载（避免 pytest.raises 外抛）
    monkeypatch.setenv("QUANT_ENFORCE_DEPLOY_MARKETS", "1")
    _patch_ensure_fail(monkeypatch)
    with pytest.raises(SystemExit) as ei:
        importlib.reload(mod)  # 强制重执行模块顶层，触发 ensure
    assert ei.value.code == 78


def test_web_no_enforce_gate_does_not_exit(monkeypatch):
    """env 闸关闭时 import 不触发 ensure（防测试收集期 import 即 78）。"""
    monkeypatch.delenv("QUANT_ENFORCE_DEPLOY_MARKETS", raising=False)
    _patch_ensure_fail(monkeypatch)
    mod = importlib.import_module("src.web_api.main")
    importlib.reload(mod)  # 闸关时 reload 不抛


def test_celery_app_module_exits_78(monkeypatch):
    # 先在闸关状态加载模块（避免 import 自身在 pytest.raises 之外抛 78），再开闸+ patch + reload
    monkeypatch.delenv("QUANT_ENFORCE_DEPLOY_MARKETS", raising=False)
    mod = importlib.import_module("src.scheduler.app")
    monkeypatch.setenv("QUANT_ENFORCE_DEPLOY_MARKETS", "1")
    _patch_ensure_fail(monkeypatch)
    with pytest.raises(SystemExit) as ei:
        importlib.reload(mod)
    assert ei.value.code == 78


def test_md_hub_main_exits_78(monkeypatch):
    """钉路径不可分辨反面：先让 MD_CODE 守卫过闸、下游 patch 成 exit 99，
    这样只有 192e 的 deploy_markets ensure 能抛 78——删掉它必红。"""
    monkeypatch.setenv("MD_CODE", "md-test")          # 过 MD_CODE 守卫
    monkeypatch.setenv("QUANT_ENFORCE_DEPLOY_MARKETS", "1")
    from src.md_hub import main as hub_main
    # 下游（make_valkey/建连）若被调用会抛 99——断言它没被调用，78 来自 ensure
    def boom_downstream(*a, **kw):
        raise SystemExit(99)
    monkeypatch.setattr(hub_main, "make_valkey", boom_downstream, raising=False)
    _patch_ensure_fail(monkeypatch)
    with pytest.raises(SystemExit) as ei:
        hub_main.main()
    assert ei.value.code == 78  # 若 ensure 被删→MD_CODE 过闸→下游 99→测试红


def test_md_hub_no_enforce_bad_config_passes_guard(monkeypatch):
    """闸关时坏配置不触发 deploy ensure（反面：闸开才 78）。"""
    monkeypatch.setenv("MD_CODE", "md-test")
    monkeypatch.delenv("QUANT_ENFORCE_DEPLOY_MARKETS", raising=False)
    from src.md_hub import main as hub_main
    def boom_downstream(*a, **kw):
        raise SystemExit(99)
    monkeypatch.setattr(hub_main, "make_valkey", boom_downstream, raising=False)
    _patch_ensure_fail(monkeypatch)
    with pytest.raises(SystemExit) as ei:
        hub_main.main()
    assert ei.value.code == 99  # 闸关：ensure 没触发，走到下游 99


def test_ensure_direct_exits_78(monkeypatch, tmp_path):
    """直测 192a ensure 的 78（不依赖入口）。"""
    from src.quant_common import deploy_config
    def boom(*a, **kw):
        raise SystemExit(78)
    monkeypatch.setattr(deploy_config, "load_deploy_markets", boom)
    with pytest.raises(SystemExit) as ei:
        deploy_config.ensure_deploy_markets(tmp_path / "x.toml")
    assert ei.value.code == 78
