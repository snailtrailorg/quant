# 批 192e · D32 部署分片 — 入口 fail-fast（真 EX_CONFIG 78，web/celery unit 配合）

> 立项 2026-11-30（D32 四批整体方案 + 双盲审 A 复审 P0-1；用户裁定"全入口 78 + michael 重装位单位"）。
> 关联：A1 reader（批192a `ensure_deploy_markets`）· A2 过滤（批192b）· A3（批192d）· D32 §十一 / A06 §9

## 目标

在消费 deploy_markets 的进程启动期统一调 `ensure_deploy_markets()`，配置错 → 真 `SystemExit(78)` → systemd `RestartPreventExitStatus=78` 干净 Failed、不 crashloop、不静默 inactive。**web/celery 入口需配套 unit 重装位（michael）**——用户 2026-11-30 裁定全入口 78。

## 现状（已实证）

| # | 事实 | 锚点 |
|---|---|---|
| 1 | 已有 `RestartPreventExitStatus=78` 的 unit 仅 3 个：md-hub（`0 78`）、td-exec（`78`）、live-task（`78`） | `server/scripts/systemd/quant-{md-hub,td-exec,live-task}@.service` |
| 2 | web unit 无该指令、`Restart=on-failure`；celery 三 unit（worker/beat/risk）均无、分别 `on-failure`/`on-failure`/`always`；**无 `-B`**（beat 是独立 unit） | `server/scripts/systemd/quant-{web-api,celery-worker,celery-beat,celery-risk}@.service` |
| 3 | web lifespan `@asynccontextmanager` 在 `app = FastAPI(lifespan=...)` 之前定义；uvicorn/starlette 捕获 lifespan 内 `BaseException`→进程退出码 **0**（不产生 78），且 `except Exception` 吞不到 `SystemExit` 之外的链路 | `web_api/main.py:32,86`；实测 `starlette/routing.py:669-674`、`uvicorn/lifespan/on.py:87-97` |
| 4 | celery 三 unit 均 `-A src.scheduler`（`scheduler/__init__.py:4 from .app import app`），import 期 failure 穿透 click 产生 78；但无 `RestartPreventExitStatus=78` → crashloop（5s/10s），非 Failed | 双盲审 A 复审 P0-1 实证 |
| 5 | `ensure_deploy_markets()` 失败 `logger.error` + `SystemExit(78)`（192a）；成功 `logger.info("deploy_markets=...")` | 192a |

## 依赖（就绪）

批192a `ensure_deploy_markets()`；michael 配合 `quant-install-units` 重装位 4 个 unit（web + celery×3）。

## 引用（设计/方案）

- `docs/design/D32-接入插件架构.md` §十一（缺失/非法=78，禁默认全市场）
- `flow/方案/D32接入面收官四批-整体方案-20261130.md` §3 / I2 / I3

## 产出

1. `server/src/md_hub/main.py`：`main()` 起始（schema 校验之后、建连之前）调 `ensure_deploy_markets()`（unit 已有 78，无需改 unit）。
2. `server/src/web_api/main.py`：**模块顶层** `ensure_deploy_markets()`（在 `app = FastAPI(...)` 之前、lifespan 之外）——import 期 failure 穿透 uvicorn → 真 78；lifespan 内**不调**（被吞）。
3. `server/src/scheduler/app.py`：模块顶层 `ensure_deploy_markets()`（在 `app = Celery(...)` 之前、`worker_process_init` fork 之前一次）——三 celery unit 各自 import 时启动期校验。
4. `server/scripts/systemd/quant-web-api@.service`、`quant-celery-worker@.service`、`quant-celery-beat@.service`、`quant-celery-risk@.service`：各加 `RestartPreventExitStatus=78`（**unit 文件变更 → A06 §9 炸半径 + michael `quant-install-units` 重装位**，不在 release 管道内）。
5. `server/tests/test_deploy_entry_failfast.py`（新）：三入口启动期 78 断言——web/celery 用**真 uvicorn/celery import 链**（`importlib.reload(src.web_api.main)` patch ensure 抛 SystemExit(78) → 断言透出，非直接 `asyncio.run(_lifespan)`）；md_hub 直接 `main()` 口径。

## 限定范围

只改上述文件。**不碰**：reader/filter 本体（192a/b）、`deploy_waves`（unit 名不变，仅加指令）、wrapper/sudoers、任何 provider。

## 接口契约

```python
# 调用现有（192a）
ensure_deploy_markets(path=...) -> tuple[str, ...]   # 失败 SystemExit(78)
```

- **启动期 vs 运行期**：启动期 `ensure` 硬失败 78；运行期（reconcile 循环 / hub 订阅刷新 / web 请求）192b 的 `load_deploy_markets()` 失败 → 降级 warning（保留既有吞异常语义），不炸进程。
- **web 78 落点**：必须在模块顶层（app 构建前），因 lifespan 内 SystemExit 被 starlette/uvicorn 捕获→退出码 0。
- **celery 78 落点**：import 期（Celery app 构建前），三独立 unit 各自校验；`RestartPreventExitStatus=78` 保证 Failed 不 crashloop。
- **env 闸 `QUANT_ENFORCE_DEPLOY_MARKETS`（编码期实证新增）**：模块顶层 `ensure` 若裸调会让**测试/工具 import 即 78**（全量 pytest 收集期炸——批171s S7/main() 等真例实证）。故三入口 + md_hub main() 的 `ensure` 一律加 env 闸：由 systemd unit `Environment=QUANT_ENFORCE_DEPLOY_MARKETS=1` 置位，仅真服务启动强制；测试/工具 import 不触发。四 unit（web/celery×3）+ md-hub unit 都加了此 Environment。单测 `test_web_no_enforce_gate_does_not_exit` 钉反面。

## 验收标准

- `cd server && pytest tests/test_deploy_entry_failfast.py -q` → 全绿：三入口 78 透出、未被吞（真 import/uvicorn 链，非 `asyncio.run(_lifespan)` 自证）。
- 真机负例（配合 192d michael）：michael 改 staging `/etc` 字段名 → 对 `quant-md-hub@md-xtp` / `quant-web-api@quant` / `quant-celery-{worker,beat,risk}@quant` 各 `sudo -n /usr/local/sbin/quant-svc restart <unit>` → `test "$(systemctl show -p ExecMainStatus --value <unit>)" = "78"` 且 `systemctl is-failed` → 日志含 `deploy_markets 配置错误 reason=bad_field`；恢复改回→bootstrap→release。
- 全套：`cd server && pytest tests/ -q` → 全绿；A06 §9 炸半径、unit 四方一致守门绿。

## 部署依赖（michael）

- 本次新增 unit 变更（web + celery×3 加 `RestartPreventExitStatus=78`）→ **michael 跑 `deploy/scripts/bootstrap_server.sh`（prod + staging）重装位**；bernard 不改 `/usr/local/sbin`、不手 cp unit。
- 与 192d 的 `/etc` 装位同为 michael 触点，可一次配合完成：michael `bootstrap_enabled=true` 写 `/etc` + `bootstrap_server.sh` 重装 units → bernard 跑 release。

## mock 方式

patch `src.{md_hub.main,web_api.main,scheduler.app}.ensure_deploy_markets` 抛 `SystemExit(78)`；web 用 `importlib.reload` 触发模块顶层；celery 用 `importlib.reload(src.scheduler.app)`（非 `-B`）；md_hub 直接 `main()`。真机负例由 192d+192e michael 配合。
