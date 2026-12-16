# 批 220 · wrapper 过渡块收口 + hbcheck TTL 常量单源

> 立项 2026-12-16（用户：都要做，要做就做彻底）。来源：批217 待办 hbcheck 副本 + A06 §5.4 M8 收口。

## 目标
quant-hbcheck/quant-dbro 删除 TRANSITION-0115/0189 过渡块与 legacy 回落 → 单态；hbcheck `HB_TTL_S` 与 pulse 常量单源并测试守卫；闸门测试/A06 同步；michael 两机重装位交接单。

## 现状（已实证）
见 `flow/任务/批220-事实附录.md`。

## 依赖
批217 已上产（HEARTBEAT_TTL_S=90）。

## 引用（设计 / 方案）
- `flow/方案/批220-wrapper过渡块收口与TTL单源-20261216.md` §2 D1-D9
- `docs/architecture/A06-部署管道架构.md` §3.3/§3.6.5/§5.3/§5.4/§6.1/§8/§11

## 产出
- `deploy/wrappers/quant-hbcheck`、`deploy/wrappers/quant-dbro`
- `server/tests/test_deploy_blast_radius.py`、`server/tests/test_b189_deploy_carriers.py`
- `docs/architecture/A06-部署管道架构.md` §3.3/§3.6.5/§5.3/§5.4/§6.1/§8/§11（含测试行锚重校）
- `deploy/DEPLOY.md`（三证预期文案 9 字段）、`docs/architecture/模块契约/md_hub.md` 与 `health_monitor.md`（心跳键/字段现状）
- `flow/方案/批220-michael装位交接单.md`（/tmp/b220_repo + /tmp/b220_src 包，michael 跑官方 bootstrap 脚本）

## 限定范围
只改上述文件；**不碰** sudoers/模板/playbook/其他 wrapper、dbro 其他动作、schema/迁移。

## 接口契约
- hbcheck：期望=market_interface ∩ HB_MD_PROVIDERS（code），键 iface:hb:md:<code>，TTL>0 + 9 字段 + ts_age ≤ HB_TTL_S；无 legacy 裸键。
- dbro hub：`SELECT code || '|' || provider FROM market_interface ORDER BY code`。
- `HB_TTL_S` == pulse.HEARTBEAT_TTL_S；bash 第 5 参传 heredoc Python（`sys.argv[5]`），行为测试真跑无参路径。
- 装位通道：批198a 实证 /tmp 两包 + 官方 bootstrap 脚本（staging `/tmp/b220_repo` 跑 `bootstrap_staging.sh`；prod michael 传 `/tmp/b220_src` 后跑 `bootstrap_server.sh`）；验收逐行 ✓ 条数=现场 count（不含汇总行）。

## 验收标准
- `bash -n deploy/wrappers/quant-hbcheck deploy/wrappers/quant-dbro` → OK
- `grep -rn "TRANSITION-01\|quant:hb:md-hub\|external_interface\|trading_account" deploy/wrappers/quant-hbcheck deploy/wrappers/quant-dbro` → 无
- `cd server && ./venv/bin/python -m pytest tests/test_deploy_blast_radius.py tests/test_b189_deploy_carriers.py tests/test_deploy_input_consumer_map.py -q` → passed
- 全套 `cd server && ./venv/bin/python -m pytest tests/ -q` → 全绿
- michael 装位后：仓库/staging/prod 两 wrapper 三方 md5 一致；hbcheck rc=0 逐行 ✓ 条数=现场 count、汇总「期望集 N 行」N=count、无 ✗；dbro hub 输出 code|provider；compat/alembic-version rc=0；release 三证绿（9 字段）

## mock 方式
- test_deploy_blast_radius 假 psql/PATH 注入；TTL 守门正则读 wrapper 文本 + import pulse 常量 + 假 redis/PYTHONPATH 行为测试。