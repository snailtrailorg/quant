# server-services.md · prod 服务清单（systemd/Polkit/Nginx/日志）

> **仓内真源**（2026-10-23 落仓，原只在 agent 记忆中）。状态文档：单元变更随批重写。
> 日常启停/重启**一律走发布管道或 quant-svc wrapper**，禁 systemctl 裸操作（sudoers 白名单只认 wrapper）。

## 核心服务
| 服务 | 身份 (User, Group, SupplementaryGroups) | 端口/说明 | 运维 |
|---|---|---|---|
| `quant-web-api@quant` | `(quant, quant, quant-agent)` | uvicorn :8001；附加组取得 M17 socket 粗可达 | 发布管道 或 `quant-svc <verb> <unit>` wrapper |
| `quant-celery-worker@quant` | `(quant, quant, ∅)` | 通用 worker | 同上 |
| `quant-celery-beat@quant` | `(quant, quant, ∅)` | 定时调度（schedule 落 shared/runtime） | 同上 |
| `quant-celery-risk@quant` | `(quant, quant, ∅)` | 风控专属（sa4-reconciler beat 300s） | 同上 |
| `quant-md-hub@quant` | `(quant, quant, ∅)` | 共享行情 Hub | 同上；心跳 `quant:hb:md-hub`（HASH 8 字段） |
| `quant-im-pool@quant` | `(quant, quant, ∅)` | IM bot 子进程池管理器（每 bot 独立 ws_client 子进程） | 同上 |
| `quant-feishu-bot@quant` | `(quant, quant, ∅)` | 飞书 bot 入口 | 同上 |
| `quant-live-task@<tid>` | `(quant, quant, ∅)` | 策略实盘独立子进程（每任务一实例） | 同上 |
| `quant-td-exec@<id>` | `(quant, quant, ∅)` | 受控交易执行进程 | 同上 |
| `quant-task-failed@<id>` | `(quant, quant, ∅)` | 失败任务处置进程 | 同上 |

## D35 P0-4 UDS 链服务（5 实例，`agent_infra` 波先于 `web`）
| 服务 | 身份 (User, Group, SupplementaryGroups) | socket / 说明 |
|---|---|---|
| `quant-agent-launcher@token-broker` | `(quant, quant-agent, ∅)` | `/run/quant/agent-token-broker.sock`（M09 类① 凭证签发） |
| `quant-agent-launcher@session` | `(quant, quant-agent, ∅)` | `/run/quant/agent-session.sock`（M12 会话服务，类② 入口） |
| `quant-agent-launcher@llm-proxy` | `(quant, quant-agent, ∅)` | `/run/quant/agent-llm-proxy.sock`（M13 模型 UDS 代理，类② 入口） |
| `quant-agent-launcher@mcp-gateway` | `(quant, quant-agent, ∅)` | `/run/quant/agent-mcp-gateway.sock`（M16 标准 MCP 工具面，类① 摘要签发+类② 入口） |
| `quant-agent-orchestrator` | `(quant-agent, quant-agent, ∅)` | `/run/quant/agent-orchestrator.sock`（M17 低信任单步编排器，类③ 入口） |

## 单元形态
- 存量单元 `ExecStart=/data/.../quant/bin/run-current -m src.…`；`WorkingDirectory=.../shared`（禁穿 server 链接——版本收敛断言前提）；`EnvironmentFile=shared/.env`
- 可信 launcher 模板 `quant-agent-launcher@.service`：`(quant, quant-agent, ∅)` + `EnvironmentFile=<root>/shared/.env` + `ExecStart=/usr/bin/env QUANT_AGENT_KEY_DIR=<root>/shared/agent_keys bin/run-current -m src.agent_platform.uds_launcher main %i`（`env` 前缀绕开 systemd `EnvironmentFile=` 高于 `Environment=` 的优先级），以 M08 `bind_uds`+`handoff_fd`（`os.execv`）单进程 exec 进入 `server/scripts/agent_service_entry.py`；`quant-web-api@.service` 同以 `env` 前缀注入 `QUANT_AGENT_KEY_DIR` 供 M27 同进程签发 UserRequestToken；禁 `uvicorn --uds`（内部强制 `chmod 0666`）
- 低信任 M17 单元 `quant-agent-orchestrator.service`：`(quant-agent, quant-agent, ∅)` + `RestrictAddressFamilies=AF_UNIX` + `NoNewPrivileges=yes` + `WorkingDirectory=<root>/bin`（仅启动前目录、非 cwd 真源）+ `Environment=QUANT_AGENT_PEER_DENIED_REASON=<M04 字面量>`（打包期生成器注入），经 `bin/run-current-agent` 以系统 `/usr/bin/python3.12` 纯 stdlib 自绑 socket 并直接调 M07 `bind_peer`
- `bin/run-current` 与 `bin/run-current-agent` 共享同一 cwd 解析片段 `CUR=$(readlink -f "$ROOT/server"); cd "$CUR"` ⇒ 全部进程 `/proc/<pid>/cwd == releases/<id>`
- 单元变更只经发布管道 quant-install-units 通道（A06 波次：加单元须进波次清单）
- 单元精确表（12 模板键 → 生效 `(User, Group, SupplementaryGroups)` 三元组整值校验，唯一真源 = `deploy/wrappers/quant-install-units`，本文不复制映射）
- `/run/quant` 由 tmpfiles.d 声明 sticky `1775 quant:quant-agent`；socket `0660`（可信域 `quant:quant-agent`、M17 `quant-agent:quant-agent`）仅作粗可达过滤，真正授权 = `SO_PEERCRED` + `sd_pid_get_unit` 内核单元白名单 + 验签凭证

## 模板单元（按需启停）
| 服务 | 当前实例 | 说明 |
|---|---|---|
| `quant-feishu-bot@N` | 按 im_bot_config enabled（quant-dbro feishu 查） | 波次清单驱动 |
| `quant-live-task@N` | 按 live_task running（quant-dbro live 查） | 实盘任务子进程 |
| `quant-task-failed@` | — | OnFailure 告警钩子（oneshot） |

## 通用配置
- hub/live-task：WatchdogSec=90、MemoryMax=1G、CPUQuota=50%、StartLimitBurst=5/300s
- Polkit `49-quant.rules`：quant 可管 strategy/live-task/feishu（md-hub/web-api 走管道 wrapper）
- Nginx（`/etc/nginx/conf.d/quant.conf`）：反代 :8001、SSL LE、/metrics 与 /api/_probe 内网 allowlist、前端 index.html 不缓存

## 日志（只读通道，常态零接触——管道 postverify/告警链负责发现）
- `sudo -n /usr/local/sbin/quant-journal -u <unit> [--since "-N min"] [-n N]`
- hub 生命周期滤 `窗|挂起|重连|登录|已确认`；worker bar 逐分 `grep BAR`
- D35 对话与凭证动作落 `quant-web-api@quant.service`/`quant-agent-launcher@token-broker.service` 的 credential/conversation 字段（与 `agent_audit` 表分界：后者仅 P2/P4 受控动作经 M05 `commit_controlled_action` 写入）
- 排障钥匙：`journalctl -u <unit> --since '-N min' --no-pager`
