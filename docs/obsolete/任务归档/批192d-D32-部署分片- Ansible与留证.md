# 批 192d · D32 部署分片 — Ansible 变量→/etc + 留证 + A06 地图

> 立项 2026-11-30（D32 四批整体方案，用户裁定）。来源＝`flow/方案/D32接入面收官四批-整体方案-20261130.md` §3 / I1-I3 / I8。
> 关联：A1 reader（批192a）· A2 过滤（批192b）· 入口（批192e）· D32 §十一 / A06 §11

## 目标

由 Ansible host_vars 生成 `/etc/quant/deploy.toml`（release 树外，michael 经 bootstrap 装位）；每 release 渲染值+md5 落 `releases/<id>/deploy-market.txt`；A06 §11 输入→消费者地图加行。

## 现状（已实证）

| # | 事实 | 锚点 |
|---|---|---|
| 1 | inventory 主机名 = `quant.snailtrail.cc` / `staging.local`——**host_vars 文件名须用主机名或用 group_vars**（审B P0-1：用组名文件名不被加载） | `deploy/inventory/quant-{prod,staging}.yml:5`；`ansible-inventory --list` 实测 |
| 2 | bootstrap.yml 有 `bootstrap_enabled` 闸（缺省 false）、template 下发 sudoers 先例 | `deploy/playbooks/bootstrap.yml:20-48` |
| 3 | release staged 目录 `releases/<id>/`，RELEASE 标记阶段 2 写入 | `deploy/playbooks/release.yml:305-343` |
| 4 | A06 §11 地图五列表、测试解析 *file:line* 锚、`_resolve` 只认 repo 根相对路径或 `_PATH_HINTS`（短名无 `scheduler/tasks.py`） | `server/tests/test_deploy_input_consumer_map.py:32-38,77-88` |
| 5 | deploy_markets 初值 `["astock","crypto"]` 单机行为不变；**prod 仅 1 机** → "两两不相交" vacuous、应改"各机 ⊆ MARKETS + 单机 no-op"（审B P0-2 部分正确：断言语义错） | 用户裁定 + `quant-prod.yml:4` |
| 6 | bernard 无 sudo，写 `/etc` 须 michael；`sudo -n` = deploy→root（quant-journal 属 root alias，非 -u quant） | 记忆 + `sudoers-quant-deploy.j2:20-30` |
| 7 | `/etc/quant/deploy.toml` 是管道外输入，**结构上不可指纹**——改它须 `-e force_full=true`（理由=快车道零重启 reader 读旧值，非重建 server 切片） | A06 §4.3 / 审B P1-6 |

## 依赖（就绪）

批192a/b 代码就绪；michael 当场配合（bootstrap 写两机 `/etc`）；bootstrap/release 通道就绪。

## 引用（设计/方案）

- `docs/design/D32-接入插件架构.md` §十一（机器级文件、留证、A06 §11）
- `flow/方案/D32接入面收官四批-整体方案-20261130.md` §3 / I1-I3

## 产出

1. `deploy/inventory/group_vars/quant-prod.yml`：`deploy_markets: [astock, crypto]`（**用既有 group_vars 而非新建 host_vars/quant-prod.yml——后者不被加载，审B P0-1**）；`deploy/inventory/group_vars/quant-staging.yml`：彩排值（两次用 `-e deploy_markets=[astock]` / `[astock,crypto]` 覆盖，extra-vars 优先级最高）。
2. `deploy/templates/deploy.toml.j2`（新）：`deploy_markets = {{ deploy_markets | to_json }}`。
3. `deploy/playbooks/bootstrap.yml`：template 任务写 `/etc/quant/deploy.toml`（owner quant/group quant/mode **0640**（deploy 在 quant 组，release 需读做内容断言/md5；内容无密钥））；michael 经 `-e bootstrap_enabled=true` 执行。
4. `deploy/playbooks/release.yml`：①preflight assert `deploy_markets` 非空且 ⊆ `['astock','crypto']`（变量在位断言）；②阶段 2 staged 写 `deploy-market.txt`——**计算 md5 时读真实 `/etc/quant/deploy.toml`**（非 host_vars 渲染值，消解审A P1-5 真源分叉），两行：`deploy_markets=[...]` + `md5=<hexdigest of actual file bytes>`；③断言文件内容值 == `deploy_markets` 变量（不一致 fail，防假绿）。**内容一致性用 `grep -Fqx "deploy_markets = {{ deploy_markets | to_json }}"`（编码期实证：不依赖 venv 解释器——deploy 身份读不到 `shared/venv` 0700，模板值可预测故 grep 即可；`test_release_playbook_has_no_ddl_logic.py` 守门）。**
5. `docs/architecture/A06-部署管道架构.md` §11 加行 + §9 注记；`server/tests/test_deploy_input_consumer_map.py` 强断言样本加一条 tuple = `("deploy_markets", "server/src/md_hub/main.py", <实测行>, "deploy_markets")`（锚词必须真实出现在 ±50 行窗口）。
6. `server/tests/test_deploy_config.py` 增留证 md5 断言（与 A1 共用文件）。

## 限定范围

只改上述文件。**不碰**：wrapper/sudoers/nginx（无新 wrapper，不触发重装位）、`deploy_waves` 顺序、任何 provider 代码、fail-fast 判据本体（192a）、入口 main（192e）。

## 接口契约

- `/etc/quant/deploy.toml` 内容：`deploy_markets = ["astock", "crypto"]`（TOML 数组，tomllib 可解析）。
- 留证 `releases/<id>/deploy-market.txt`：两行——`deploy_markets=["astock","crypto"]` + `md5=<md5sum of actual /etc/quant/deploy.toml bytes>`。
- A06 §11 新行（五列）：输入 `deploy.toml deploy_markets` / 属主 `deploy/inventory/group_vars/quant-prod.yml` / 消费者 `server/src/scheduler/tasks.py:<行>`、`server/src/md_hub/main.py:<行>`、`server/src/web_api/routes/mgmt.py:<行>`、`deploy/playbooks/release.yml:<行>`（**全路径，短名 `_resolve` 不认**）/ 改动前必查 `michael 重跑 bootstrap + force_full + 留证 md5` / 闸门 `test_deploy_input_consumer_map.py`。

## 验收标准

- **michael bootstrap 先于 release**（固定序列，消解审B P0-5）：michael `-e bootstrap_enabled=true -e deploy_markets=['astock']` 写 staging `/etc` → bernard 跑 staging release → michael 重写 `['astock','crypto']` → bernard 再跑 release。bernard 不碰 `/etc`；michael 不在场即阻塞（不可绕过）。
- `ansible-inventory -i inventory/quant-staging.yml --host staging.local | grep -A1 deploy_markets` → 值正确（变量加载断言，消解审B P0-1）。
- 单市场彩排：`sudo -n /usr/local/sbin/quant-journal -u quant-md-hub@md-xtp.service --since "10 min ago" | grep -q 'deploy_markets=\["astock"\]'`（**`sudo -n` 非 `-u quant`，消解审A P1-3**）；`psql -U quant -h 127.0.0.1 ...` 或 `sudo -n /usr/local/sbin/quant-dbro hub | grep '^md-xtp|'` 前置存在（wrapper 输出 `code|provider` 格式，按 code 列断言，不依赖 wrapper 的市场过滤）。
- 负例（消解审B P1-7）：michael 改 `/etc` 字段名 → `sudo -n /usr/local/sbin/quant-svc restart quant-md-hub@md-xtp.service` → `test "$(systemctl show -p ExecMainStatus --value quant-md-hub@md-xtp.service)" = "78"` + `systemctl is-failed`；恢复：改回 → bootstrap → release。
- 双市场彩排：`sudo -n -u quant /usr/local/sbin/quant-hbcheck` 4 行全过（no-op 证明）；留证 `cat releases/<id>/deploy-market.txt` 两行 + `md5sum /etc/quant/deploy.toml | cut -d' ' -f1` 一致。
- `cd server && pytest tests/test_deploy_input_consumer_map.py -q && pytest tests/test_deploy_blast_radius.py -q` → 全绿；`cd server && pytest tests/ -q` → 全绿。
- **部署窗**（消解审B P1-10）：prod release 在 11:35–12:40（~15min 弧须 12:25 前启动）或 15:05 后；禁区 08:55–11:35 / 12:40–15:05；force 仅窗内用户明确自担风险时；staging 彩排 `enforce:false` 随时。

## mock 方式

Ansible 彩排走 staging inventory 真跑；单测 `tmp_path` 写 TOML 验证留证 md5 计算；michael 装位前 bernard 不真写 `/etc`。
