# 批220 · michael 装位验收记录（staging + prod）

> 状态：**已完成（2026-12-17 04:15）**。michael 按下方命令在两机重跑官方 bootstrap 完成装位，bernard 经 deploy 通道复核验收通过。
> 变更物：`deploy/wrappers/quant-hbcheck`（单态 code-only + HB_TTL_S=90 第 5 参数传入 heredoc Python）、`deploy/wrappers/quant-dbro`（单态 market_interface/trade_interface）。
> 通道：批198a 实证的 /tmp 装位包 + 官方 bootstrap 脚本（不走 Ansible、不手工 install）。
> 包 md5：`quant-hbcheck=59b212dacc068132c9f27023e71360fc`、`quant-dbro=11ef399323f71b4afffc893762ce5041`（仓库=staging=prod）。

## ① 装位包
- staging（控制机本机 /tmp）：`/tmp/b220_repo/`（repo 形态，含 deploy/ 全套 + server/ 树 + 公钥，a+rX）。
- prod：`/tmp/b220_src/`（扁平 SRC，bernard 经 deploy 通道上传到 120.24.235.98:/tmp，deploy 属主 a+rX）。

## ② 已执行命令
staging（控制机 michael）：
```bash
sudo env PUB=/tmp/b220_repo/quant_deploy_ed25519.pub bash /tmp/b220_repo/deploy/scripts/bootstrap_staging.sh
```
prod（服务器 michael）：
```bash
sudo SRC=/tmp/b220_src bash /tmp/b220_src/bootstrap_server.sh
```

## ③ 验收结果（2026-12-17 deploy 通道实测）
- 两机 md5 一致：`59b212dacc068132c9f27023e71360fc quant-hbcheck`、`11ef399323f71b4afffc893762ce5041 quant-dbro`。
- staging：`quant-hbcheck` 期望集 2 行（md-emt-emq/md-xtp）全 ✓，rc=0；`quant-dbro hub` 输出 2 行 code|provider，rc=0；compat rc=0；alembic-version=0219 rc=0。
- prod：`quant-hbcheck` 期望集 4 行（md-xtp/md-emt-emq/md-binance-perp/md-okx-perp）全 ✓，rc=0；`quant-dbro hub` 输出 4 行 code|provider，rc=0；compat rc=0；alembic-version=0219 rc=0。

## ④ 后续
- 已删 `flow/待办.md` 220 行；任务文件归档 `docs/obsolete/任务归档/批220-wrapper过渡块收口与TTL单源.md`；方案终态更新。