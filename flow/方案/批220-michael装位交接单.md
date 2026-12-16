# 批220 · michael 装位交接单（staging + prod）

> 用途：bernard 无 sudo；`quant-hbcheck`/`quant-dbro` 内容变更须 michael 两机重跑 bootstrap 装位才生效。
> 变更物：`deploy/wrappers/quant-hbcheck`（过渡块删除 + HB_TTL_S=90 单源，bash 第 5 参数传入 heredoc Python）、`deploy/wrappers/quant-dbro`（过渡块删除 → 单态 market_interface/trade_interface）。
> 通道：批198a 实证的 /tmp 装位包 + 官方 bootstrap 脚本（不走 Ansible、不手工 install）。
> 中转包已由 bernard 生成（2026-12-16，控制机 /tmp，a+rX 可读），仓库/staging包/prod包 两 wrapper md5 一致：
> `quant-hbcheck=59b212dacc068132c9f27023e71360fc`、`quant-dbro=11ef399323f71b4afffc893762ce5041`。

## ① 前置（bernard 已预置在控制机 /tmp，755/644 michael 可读）

- `/tmp/b220_repo/`：repo 形态（`deploy/` 全套 + `server/` 树（含 `server/scripts/systemd/quant-*.service`、`server/.env`、`server/venv` src/migrations/tests/docs 等）+ `quant_deploy_ed25519.pub`）——staging 用。
- `/tmp/b220_src/`：扁平 SRC（wrappers 全套、sudoers 模板、run-current、公钥、bootstrap_server.sh）——prod 用。
- 上游 md5（控制机）：`md5sum /home/bernard/Projects/quant/deploy/wrappers/quant-hbcheck /home/bernard/Projects/quant/deploy/wrappers/quant-dbro`。

## ② staging 装位（控制机，michael root shell）

| 要素 | 值 |
|---|---|
| 机器 | staging.local = 127.0.0.1:22（控制机本机真 ssh） |
| 账号/凭据 | michael（sudo/root）；密码指针 `server-info.md`，不落明文 |
| 前置 | 仓库已拉到含批220提交；`/tmp/b220_repo` 在位 |

```bash
sudo env PUB=/tmp/b220_repo/quant_deploy_ed25519.pub bash /tmp/b220_repo/deploy/scripts/bootstrap_staging.sh
```

## ③ prod 装位（控制机 michael 传到服务器后再在服务器执行；须盘后窗 15:05 后）

| 要素 | 值 |
|---|---|
| 机器 | quant.snailtrail.cc（120.24.235.98，见 server-info.md） |
| 账号/凭据 | michael（ssh+sudo 全权）；密码指针 `server-info.md`，不落明文 |
| 前置 | `/tmp/b220_src` 在控制机；prod 处于盘后窗；bernard 不直连 |

控制机（michael）：
```bash
ssh michael@quant.snailtrail.cc 'rm -rf /tmp/b220_src'
scp -r /tmp/b220_src/ michael@quant.snailtrail.cc:/tmp/b220_src
```
prod 服务器（michael）：
```bash
sudo SRC=/tmp/b220_src bash /tmp/b220_src/bootstrap_server.sh
```

## ④ 验收（两机都做）

```bash
# md5 三方一致：控制机仓库 = staging = prod
sudo md5sum /usr/local/sbin/quant-hbcheck /usr/local/sbin/quant-dbro
# hbcheck 无参：rc=0；`grep -c '^✓ 行 code='` = 现场期望集行数（排除汇总行）；汇总「期望集 N 行」N 同 count；无 ✗
sudo -n -u quant /usr/local/sbin/quant-hbcheck; echo rc=$?
sudo -u quant psql -U quant -d quant -tAc \
  "SELECT count(*) FROM market_interface WHERE provider IN ('xtp','emt_emq','binance_perp','okx_perp')"
# dbro hub：输出 code|provider 行
sudo -n -u quant /usr/local/sbin/quant-dbro hub
# 附加动作保持
sudo -n -u quant /usr/local/sbin/quant-hbcheck compat >/dev/null; echo compat_rc=$?
sudo -n -u quant /usr/local/sbin/quant-hbcheck alembic-version
```

## ⑤ 阻塞判据

- 三方 md5 不一致 / hbcheck 出现 ✗ / compat rc≠0 → 停，不发布。
- prod 处于 08:55–11:35 或 12:40–15:05 → 等窗口。
- 出现手工 `sudo install` 单件覆盖 → 违规，回退重跑 bootstrap。