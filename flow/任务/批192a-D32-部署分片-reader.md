# 批 192a · D32 部署分片 — deploy_markets reader + fail-fast

> 立项 2026-11-30（D32 四批整体方案，用户裁定）。来源＝`flow/方案/D32接入面收官四批-整体方案-20261130.md` §3 / I1-I3 / I9。
> 关联：A2 过滤（批192b）· A3 Ansible（批192d）· 入口接线（批192e）· D32 §十一

## 目标

建一个 layer-0 纯 reader：读 `/etc/quant/deploy.toml` 的 `deploy_markets`，校验 `⊆ MARKETS.keys()`；缺失/拼错/未知市场/空列表抛 `DeployConfigError`，绝不默认全市场。**提供 `ensure_deploy_markets()` 单一入口包装给各进程启动期调用**（统一 fail-fast，解决双盲审 A P0-1 接线无归属）。

## 现状（已实证）

| # | 事实 | 锚点 |
|---|---|---|
| 1 | 全仓零 `deploy.toml`/`deploy_markets`/tomllib 命中 | `grep -rn` 全仓 |
| 2 | 市场词表单源 `MARKETS={astock,crypto}` | `server/src/quant_common/markets.py:21-32` |
| 3 | Python 3.11 `tomllib` 标准库可用，无需新依赖 | venv 3.11 |
| 4 | 现有 EX_CONFIG=78 + `RestartPreventExitStatus=78` 语义 | `strategy_runner/main.py:49`、`td_exec/main.py:35`、`quant-md-hub@.service:34` |
| 5 | `quant_common` 纯度：禁 import 业务模块；同层 sibling import 不触发出边（审A已消解） | `tests/test_layering.py:6-8,58-61` |
| 6 | 各入口异常吞点：`scheduler` 调和 `:2487 except Exception` warning、`md_hub:346 except Exception`、`web_api` lifespan 未读配置 | 双盲审 A P0-1 实证 |

## 依赖（就绪）

批171s 已收官；`markets.py` 就绪；Python 3.11 就绪。无外部 gate。

## 引用（设计/方案）

- `docs/design/D32-接入插件架构.md` §十一（配置位置、fail-fast、留证）
- `flow/方案/D32接入面收官四批-整体方案-20261130.md` §3 / I1-I3 / I9

## 产出

1. `server/src/quant_common/deploy_config.py`（新）：
   - `class DeployConfigError(Exception)`（带 `reason` 码）
   - `load_deploy_markets(path=...) -> tuple[str, ...]`（纯读+校验，不 sys.exit）
   - `ensure_deploy_markets(path=...) -> tuple[str, ...]`（启动期包装：调 `load_*`，成功 `logger.info("deploy_markets=%s", ...)` 打印解析值；失败 `logger.error` + `raise SystemExit(78)`——`SystemExit(78)` 在 systemd 下等价 EX_CONFIG，不依赖各入口自写 exit）
2. `server/tests/test_deploy_config.py`（新）：6 态参数化 + `ensure` 的 SystemExit(78) 与日志断言。

## 限定范围

只改上述两文件。**不碰**：`markets.py`、任何入口 main、过滤点、部署脚本。

## 接口契约

```python
# quant_common/deploy_config.py
REASON_MISSING_FILE = "missing_file"
REASON_BAD_TOML = "bad_toml"
REASON_BAD_FIELD = "bad_field"       # 非 list / 元素非 str
REASON_UNKNOWN_MARKET = "unknown_market"
REASON_EMPTY = "empty"

class DeployConfigError(Exception):
    reason: str

def load_deploy_markets(path: str | Path = "/etc/quant/deploy.toml") -> tuple[str, ...]:
    """成功返回规范化 tuple；五类失败各抛 DeployConfigError(reason=...)。禁止默认值/空集。"""

def ensure_deploy_markets(path: str | Path = "/etc/quant/deploy.toml") -> tuple[str, ...]:
    """启动期统一包装：load 成功 → logger.info("deploy_markets=%s") 后返回；
    失败 → logger.error("deploy_markets 配置错误 reason=%s path=%s") + raise SystemExit(78)。"""
```

- 校验顺序：`path.exists()` → TOML 解析 → `isinstance(val,list)` → 元素 `str` → `len>0` → `set ⊆ MARKETS.keys()`。
- 原因码可分辨（钉"路径不可分辨"反面）。

## 验收标准

- `cd server && pytest tests/test_deploy_config.py -q` → 全绿；参数化：合法双市场 / 文件缺失 / TOML 语法错 / 字段拼错（非 list）/ 未知市场 / 空列表 → 前 1 成功、后 5 抛 `DeployConfigError` 且 `reason` 分别为五码（给精确 match 词表：`missing_file`/`bad_toml`/`bad_field`/`unknown_market`/`empty`）。
- `ensure_deploy_markets` 坏配置 → `pytest.raises(SystemExit)` 且 `value.code == 78`，caplog 含 `deploy_markets 配置错误 reason=`；好配置 → caplog 含 `deploy_markets=(` 。
- `cd server && pytest tests/test_layering.py -q` → 全绿（layer0 纯度）。
- 突变复测：删 `⊆ MARKETS` 校验 → 未知市场用例必红；fail-fast 改默认返回 → 缺失/拼错用例必红。

## mock 方式

`tmp_path` 写真实 TOML 文件传 `path`；不 mock tomllib；`pytest.raises(..., match=reason)` 钉原因码；caplog 守门日志。
