# 批198a · michael 装位交接单（staging + prod）

> 用途：bernard 无 sudo，wrapper 内容变更**必须 michael 两机重跑 bootstrap 装位**才生效。本文只写「做什么/怎么验/什么时候不能做」，裁定理由见 `flow/方案/批198a-回滚通道改造-方案.md` §2。
> 变更物：`deploy/wrappers/quant-alembic-wrapper`（批198a：新增 `downgrade <rev>` 受控形态，白名单仅 0197）。commit `ef4d5bb` 已 push。
> 当前时间基准：2026-12-01 18:00 CST（ prod 盘后窗内，15:05 之后）。

> **踩坑（2026-12-01）**：若 michael 在 **root shell** 里跑，inventory 的 `~/.ssh/quant_deploy_ed25519` 会解析成 `/root/.ssh/...` → staging 连接 `Permission denied`。修法：两条命令都追加 `-e ansible_ssh_private_key_file=/home/bernard/.ssh/quant_deploy_ed25519`；**`--ask-become-pass` 必须保留**——控制机是 root 不等于远端 sudo 免密，去掉会在 sudoers 任务 `Permission denied`。前两次失败分别停在启用闸后与 sudoers 前，零副作用。

## ① staging 装位（控制机执行，michael 输本地 sudo 密码）

```bash
cd /home/bernard/Projects/quant/deploy
# 公钥以 extra-vars 文件传入，避免 bootstrap.yml 默认的 REPLACE_ME_3B 写坏 deploy authorized_keys
printf '{"bootstrap_deploy_pubkey": "%s"}\n' "$(cat /home/bernard/.ssh/quant_deploy_ed25519.pub)" > /tmp/b198a_vars.json
.venv/bin/ansible-playbook -i inventory/quant-staging.yml playbooks/bootstrap.yml \
  -e bootstrap_enabled=true -e @/tmp/b198a_vars.json \
  -e ansible_ssh_private_key_file=/home/bernard/.ssh/quant_deploy_ed25519 --ask-become-pass
```

## ② prod 装位（控制机执行，michael 输 root become 密码；须在盘后窗 15:05 后）

```bash
cd /home/bernard/Projects/quant/deploy
.venv/bin/ansible-playbook -i inventory/quant-prod.yml playbooks/bootstrap.yml \
  -e bootstrap_enabled=true -e @/tmp/b198a_vars.json \
  -e ansible_ssh_private_key_file=/home/bernard/.ssh/quant_deploy_ed25519 --ask-become-pass
```

## 通用前置（两机都要满足）

1. **文件真源**：控制机 `~/Projects/quant/deploy/wrappers/quant-alembic-wrapper`，mode 755；上游 md5 在控制机取：`md5sum deploy/wrappers/quant-alembic-wrapper`。
2. **中转**：A06 §3.2 明确「michael 进不去 bernard 私密路径（700）」——bernard 把新 wrapper 放到 michael 可读的中转位置（如 `/tmp/quant-alembic-wrapper-198a`，权限 644），**bernard 不直接 ssh/scp 生产服务器**；michael 自行取用。
3. **不走单件手工 install**：按 `deploy/DEPLOY.md` 纪律，wrapper 变更须重跑 bootstrap（幂等纯加法），禁止 `sudo install` 单件直装覆盖。
4. **禁部署窗**：prod 装位/发布避开 08:55–11:35、12:40–15:05；staging 彩排 `enforce:false` 随时。当前 18:00 在 prod 可用窗内。

## 触点一：staging（本地保真彩排）

| 五要素 | 值 |
|---|---|
| 机器 | staging.local = `127.0.0.1:22`（控制机本机，走真 ssh，不远程） |
| 账号 | michael（本地 sudo）；脚本内公钥来源需显式指 bernard 家 |
| 凭据指针 | `server-info.md`；公钥实际路径 `/home/bernard/.ssh/quant_deploy_ed25519.pub`（**必须显式 PUB=**，否则 michael 的 SUDO_USER 会找错家） |
| 前置 | 仓库已拉到 `ef4d5bb`；`deploy/scripts/bootstrap_staging.sh` 与 `deploy/wrappers/` 全套在位；本地 PG/Valkey 已由 dev-init 启动 |
| 命令形态 | 控制机执行下方「① staging 装位」三条命令；michael 在 `--ask-become-pass` 提示输本地 sudo 密码 |

**验收（staging）**：
```bash
sudo md5sum /usr/local/sbin/quant-alembic-wrapper          # 与控制机 md5 一致
sudo /usr/local/sbin/quant-alembic-wrapper 2>&1 | head -2   # usage 必须含 downgrade <revision>
```

## 触点二：prod（quant.snailtrail.cc）

| 五要素 | 值 |
|---|---|
| 机器 | `quant.snailtrail.cc`（120.24.235.98，见 `server-info.md`） |
| 账号 | michael（ssh + sudo 全权，break-glass 装位通道） |
| 凭据指针 | `server-info.md`（密码/密钥不落对话与文档） |
| 前置 | michael 已把新 wrapper 放到服务器 `SRC=/home/michael/3b2`（与 A06 §3.5 既有装位源一致）；`bootstrap_server.sh` 与全套 wrappers/sudoers 模板/单元在该源树内；当前在盘后窗（15:05 后） |
| 命令形态 | 控制机执行下方「② prod 装位」三条命令；michael 在 `--ask-become-pass` 提示输 root become 密码 |

**验收（prod）**：
```bash
sudo md5sum /usr/local/sbin/quant-alembic-wrapper          # 三方一致：仓库 = staging = prod
sudo /usr/local/sbin/quant-alembic-wrapper 2>&1 | head -2   # usage 含 downgrade <revision>
stat -c '%A %U:%G' /usr/local/sbin/quant-alembic-wrapper    # -rwxr-xr-x root:root
```

## 装位后由 bernard 接续（不需 michael）

1. **三方 md5 不一致 / usage 不含 downgrade / 属主不是 root:root 755** → 立即停，不发布。
2. staging 彩排：`deploy/.venv/bin/ansible-playbook -i inventory/quant-staging.yml playbooks/release.yml`；绿后做**回滚演练**：
   `deploy/.venv/bin/ansible-playbook -i inventory/quant-staging.yml playbooks/rollback.yml -e confirm=true -e rollback_downgrade_to=0197`
   → 断言 `alembic_version=0197`、四因子来源为源码、`double_low` 仍为 DB 模板、readyz ok → 重跑 release 恢复 staging。
3. prod 上产：`deploy/.venv/bin/ansible-playbook -i inventory/quant-prod.yml playbooks/release.yml`，三证 + readyz 按 `deploy/DEPLOY.md` 速查卡。
4. 198a 上产完成后才解封 198b（剩余四预置因子迁移）。

## 阻塞判据（出现任一即停）

- michael 不在场 / 无 sudo → 装位不可做，198a 不上产，198b 继续阻塞。
- 三方 md5 任一不一致 → 彩排无意义，先对齐装位。
- prod 处于 08:55–11:35 / 12:40–15:05 禁区 → 等窗口，不 force。
- 服务器上出现手工 `sudo install` 单件覆盖 → 违反机制，回退重跑 bootstrap。

## ③ 改用 /tmp 装位包（用户指令 2026-12-01：不走 Ansible）

控制机已生成两个包（均可读，已核 md5 `275e4ce8f08265a2de246c215a039b0c`）：

| 包 | 内容 | 用途 |
|---|---|---|
| `/tmp/b198a_repo/` | `deploy/scripts/bootstrap_{staging,server}.sh`、全套 wrappers、sudoers 模板、run-current、systemd 单元、公钥 | staging：直接从包里跑脚本（脚本自动推导 REPO=/tmp/b198a_repo） |
| `/tmp/b198a_src/` | 扁平 SRC：全套 wrappers、sudoers 模板、run-current、公钥、bootstrap_server.sh | prod：michael 传到服务器后当 `SRC` 用 |

**staging（控制机，michael root shell）**：
```bash
sudo env PUB=/tmp/b198a_repo/quant_deploy_ed25519.pub bash /tmp/b198a_repo/deploy/scripts/bootstrap_staging.sh
```

**prod**：`/tmp/b198a_src` **只在控制机存在**，prod 上不会凭空出现。先在**控制机**用 michael 账号执行（凭据指针 `server-info.md`）：
```bash
su - michael -c 'scp -r /tmp/b198a_src michael@quant.snailtrail.cc:/tmp/b198a_src'
# 或在控制机 root shell 用 michael 的 key：
scp -i /home/michael/.ssh/id_ed25519 -r /tmp/b198a_src michael@quant.snailtrail.cc:/tmp/b198a_src
```
然后在 **prod 服务器**上执行：
```bash
sudo SRC=/tmp/b198a_src bash /tmp/b198a_src/bootstrap_server.sh
```

**两机验收**：
```bash
md5sum /usr/local/sbin/quant-alembic-wrapper     # 期望 275e4ce8f08265a2de246c215a039b0c
/usr/local/sbin/quant-alembic-wrapper 2>&1 | head -2   # usage 含 downgrade <revision>
```
