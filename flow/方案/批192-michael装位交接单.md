# 批192（D32 部署分片）· michael 装位交接单

> 用途：bernard 无 sudo，本批有两处系统层操作须 michael 配合。本文只写"做什么/怎么验"，不写裁定理由（→ 整体方案 §3）。
> 批次：192a/b/d/e（一次联合上产）。初值 `deploy_markets=["astock","crypto"]`（单机行为不变）。
> 机器：prod = `quant.snailtrail.cc`（120.24.235.98）；staging = `staging.local`（127.0.0.1，控制机本机）。

## 触点一：/etc/quant/deploy.toml 装位（michael 唯一必须手工做的）

**谁**：michael（root break-glass）。bernard 不碰 `/etc`。
**通道**：Ansible bootstrap.yml 的 `--tags deploy_markets`（只跑 deploy.toml 下发一条，不重跑整套 bootstrap）；顶层 `become:false`，该任务单独 `become:yes`，须 root 提权。

```bash
# 在控制机 ~/Projects/quant/deploy/ 目录下跑（michael 提供 root become 密码）

# ① staging 第一轮彩排用单市场 ["astock"]（真触发过滤）——用 -e 覆盖 group_vars 值
.venv/bin/ansible-playbook -i inventory/quant-staging.yml playbooks/bootstrap.yml \
  --tags deploy_markets -e bootstrap_enabled=true -e '{"deploy_markets": ["astock"]}' --ask-become-pass

# ② staging 第二轮彩排用双市场 ["astock","crypto"]（no-op 证明）——重写一次
.venv/bin/ansible-playbook -i inventory/quant-staging.yml playbooks/bootstrap.yml \
  --tags deploy_markets -e bootstrap_enabled=true -e '{"deploy_markets": ["astock", "crypto"]}' --ask-become-pass

# ③ prod（值取 group_vars/quant-prod.yml 的 [astock, crypto]，无需 -e 覆盖）
.venv/bin/ansible-playbook -i inventory/quant-prod.yml playbooks/bootstrap.yml \
  --tags deploy_markets -e bootstrap_enabled=true --ask-become-pass
```

## 触点一补：已写文件的 chmod 0640（重要，否则 release 读不到）

release 由 **deploy** 用户执行（deploy 在 quant 组）；deploy.toml 若 0600 组无读权 → stage2 内容断言/md5 读失败。内容无密钥，改 0640（owner quant rw / group quant r）：

```bash
sudo chmod 0640 /etc/quant/deploy.toml
sudo stat -c '%A %U:%G' /etc/quant/deploy.toml   # 期望 -rw-r----- quant:quant
```

**落点**：`/etc/quant/deploy.toml`，owner `quant:quant`，mode `0640`（deploy 在 quant 组可读），内容 `deploy_markets = ["astock", "crypto"]`（由 `deploy.toml.j2` 的 `to_json` 渲染）。
**验收**：`sudo cat /etc/quant/deploy.toml` 见该行；`sudo md5sum /etc/quant/deploy.toml` 与 `releases/<id>/deploy-market.txt` 的 `md5=` 行一致。

## 触点二：systemd unit 重装位（无需 michael 手工）

**自动**：release.yml 在 `units_changed` 时经 `quant-install-units`（deploy 走 sudo 白名单）把 `server/scripts/systemd/` 的 unit 装到 `/etc/systemd/system/` + `daemon-reload`。本批改了 5 个 unit 源文件：
- `quant-web-api@.service`、`quant-celery-{worker,beat,risk}@.service`：加 `Environment=QUANT_ENFORCE_DEPLOY_MARKETS=1` + `RestartPreventExitStatus=78`。
- `quant-md-hub@.service`：加 `Environment=QUANT_ENFORCE_DEPLOY_MARKETS=1`（原有 `RestartPreventExitStatus=0 78`）。
**验收**：`sudo systemctl cat quant-web-api@quant.service | grep -E 'QUANT_ENFORCE_DEPLOY_MARKETS|RestartPreventExitStatus'` 两行在位；`quant-pinned` 收敛绿。

## bernard 负责的部分（不需 michael）

staging 彩排 + prod release 由 bernard 跑（`deploy/DEPLOY.md` 速查节）；`/etc` 装位由 michael 先完成（触点一），否则 release 阶段 2 的 `grep -Fqx` 内容一致断言会 fail。

## 负例验收（用户裁定全入口 78）

michael 改 staging `/etc/quant/deploy.toml` 字段名（`deploy_markets`→`deploy_market`）→ bernard `sudo -n /usr/local/sbin/quant-svc restart <unit>` → `test "$(systemctl show -p ExecMainStatus --value <unit>)" = "78"` 且 `systemctl is-failed <unit>`，日志含 `deploy_markets 配置错误 reason=bad_field`；覆盖 `quant-md-hub@md-xtp` / `quant-web-api@quant` / `quant-celery-{worker,beat,risk}@quant`。恢复：改回字段名 → 重跑触点一 bootstrap tag → release。

## 部署窗

prod release 在 11:35–12:40（~15min 弧须 12:25 前启动）或 15:05 后；禁区 08:55–11:35 / 12:40–15:05；force 仅窗内用户明确自担风险时。staging 彩排 `enforce:false` 随时。（当前 2026-11-30 ~12:44 在下午禁区，prod 最早 15:05。）

## 阻塞判据

michael 不在场 → 本批不可上产（bernard 无法写 `/etc`）。代码 + 单测已完成并提交 `90d54b6`，等 michael + 窗口。
