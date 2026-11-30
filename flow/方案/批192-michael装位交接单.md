# 批192（D32 部署分片）· michael 装位交接单

> 用途：bernard 无 sudo，本批有两处系统层操作须 michael 配合。本文只写"做什么/怎么验"，不写裁定理由（→ 整体方案 §3）。
> 批次：192a/b/d/e（一次联合上产）。初值 `deploy_markets=["astock","crypto"]`（单机行为不变）。

## 触点一：/etc/quant/deploy.toml 装位（bootstrap）

- **谁**：michael（root 通道）。bernard 不碰 `/etc`。
- **何时**：staging 彩排前、prod release 前各一次。
- **命令**（michael 在服务器侧经 bootstrap 通道）：
  - staging：`-e bootstrap_enabled=true -e deploy_markets=['astock']`（第一轮彩排，单市场真触发过滤）→ 彩排后 `-e deploy_markets=['astock','crypto']`（第二轮，no-op 证明）再 bootstrap 一次。
  - prod：`-e bootstrap_enabled=true`（值取 `group_vars/quant-prod.yml` 的 `[astock, crypto]`）。
- **落点**：`/etc/quant/deploy.toml`，owner `quant:quant`，mode `0600`，内容 `deploy_markets = ["astock", "crypto"]`。
- **验收**：`sudo -n /usr/local/sbin/quant-journal`（非 -u quant）日志含 `deploy_markets=...`；`md5sum /etc/quant/deploy.toml` 与 `releases/<id>/deploy-market.txt` 一致。

## 触点二：systemd unit 重装位（5 个 unit）

- **谁**：由 release 管道 `quant-install-units` 自动装位（deploy 走 sudo 白名单通道）——**非 michael 手动**。
- **说明**：编码双盲审 B 实证——`release.yml` 在 `units_changed` 时经 `quant-install-units` 自动把 `server/scripts/systemd/` 的 unit 装到 `/etc/systemd/system/`。本批改了 5 个 unit 源文件：
  - `quant-web-api@.service`、`quant-celery-worker@.service`、`quant-celery-beat@.service`、`quant-celery-risk@.service`：加 `Environment=QUANT_ENFORCE_DEPLOY_MARKETS=1` + `RestartPreventExitStatus=78`。
  - `quant-md-hub@.service`：加 `Environment=QUANT_ENFORCE_DEPLOY_MARKETS=1`（原有 `RestartPreventExitStatus=0 78`）。
- **验收**：`systemctl cat quant-web-api@quant.service | grep -E 'QUANT_ENFORCE_DEPLOY_MARKETS|RestartPreventExitStatus'` 两行在位；`quant-pinned` 收敛绿。

## 负例验收（用户裁定全入口 78）

michael 改 staging `/etc/quant/deploy.toml` 字段名（如 `deploy_markets`→`deploy_market`）→ bernard `sudo -n /usr/local/sbin/quant-svc restart <unit>` → `test "$(systemctl show -p ExecMainStatus --value <unit>)" = "78"` 且 `systemctl is-failed <unit>`，日志含 `deploy_markets 配置错误 reason=bad_field`；覆盖 `quant-md-hub@md-xtp` / `quant-web-api@quant` / `quant-celery-{worker,beat,risk}@quant`。恢复：改回字段名 → bootstrap → release。

## 部署窗

prod release 在 11:35–12:40（~15min 弧须 12:25 前启动）或 15:05 后；禁区 08:55–11:35 / 12:40–15:05；force 仅窗内用户明确自担风险时。staging 彩排 `enforce:false` 随时。

## 阻塞判据

michael 不在场 → 本批不可进入 staging/prod 部署（bernard 无法写 `/etc`、无法绕过 sudo 白名单）。代码 + 单测可先完成并提交，但**上产必须等 michael**。
