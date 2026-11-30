# 批 193a · D32 P4 — EMT 执行端口 + 激活谓词 + translate

> 立项 2026-11-30（方案首轮双盲审 P0 修正后）。来源＝`flow/方案/批193-D32-P4-EMT接口完整-方案.md` §1-§4。引用 D32 §九/§十二；EMT《交易API开发手册》。

## 目标
EMT 执行域实体声明 execution 但 **declared 不激活**（SA4 不拉）；EmtExecutionPort 满足 ExecutionPort 真语义（domain 类型/订阅/关闭/mock 判非成交）；activation 谓词向后兼容 XTP。

## 现状（已实证）
| # | 事实 | 锚点 |
|---|---|---|
| 1 | manifest.port_caps 空、domain=trade_interface | `server/src/providers/emt/manifest.py` |
| 2 | plugin.build(td) 返回裸 EmtAdapter | `server/src/providers/emt/plugin.py` |
| 3 | exec_capable_providers 含 execution 即被 exec_interface_codes 激活 | `registry/__init__.py:138-153`、`config_store.py:155-173` |
| 4 | ExecutionPort 需 domain 类型；EmtAdapter 返 vnpy、缺 close/subscribe | `ports/execution.py`、`adapters.py:513+` |
| 5 | XTP manifest 作模板 | `providers/xtp/manifest.py` |

## 产出
1. `providers/emt/manifest.py`：`port_caps={execution}` + `exec_activation="declared"` + markets=[astock] + session_policy(window=system:xtp_session) + terminal_domains(td 20..119, md 1)。
2. `providers/emt/td.py`（新）：EmtExecutionPort 实现 ExecutionPort——send→adapter.send_order 并 translate 回执；connected→connect_status；subscribe_order/subscribe_trade→event_engine 注册并按 direction 回调；close→Logout；query_*→adapter 查询并 translate vnpy→domain；resolve_vt_order_id→adapter.get_vt_orderid；cancel 解析失败 raise。
3. `providers/emt/translate.py`（新）：vnpy OrderData/TradeData/PositionData/AccountData→domain；order_type/side/price_type 枚举映射（对标手册章节，缺文档标待确认）。
4. `registry/__init__.py`：新增 `exec_activation` 读取 + `active_exec_providers()`（有 execution 且 activation==ready；缺省 ready）。
5. `data_platform/config_store.py`：`exec_interface_codes()` 改用 `active_exec_providers()`。
6. `providers/emt/plugin.py`：`build(role='td')` 返回 `EmtExecutionPort(adapter)`（不再返裸 EmtAdapter）。
7. `providers/xtp/manifest.py`：显式 `exec_activation="ready"`（行为不变）。

## 限定范围
只改上述七文件（单 release 原子落地，禁单独合并；>3 文件=同一能力谓词+端口+装配的不可分链）。不碰 td_registry（193b）、MD/market_bridge、trading.py、EmtAdapter 内部。

## 接口契约
```
# registry
def active_exec_providers() -> set[str]:  # execution 且 manifest.exec_activation==ready(缺省)
# ports.ExecutionPort 全方法由 EmtExecutionPort 实现；违反语义即测试红
```

## 验收
- `pytest tests/test_d32_s7_emt_interface.py -q`（端口逐方法行为级，非 isinstance）。
- `python -c 'from src.registry import active_exec_providers as f; print(sorted(f()))'` 含 xtp 不含 emt_emq。
- `pytest tests/test_layering.py tests/test_d32_s1_vnpy_boundary.py -q` 绿。

## mock
patch `src.strategy_framework.adapters.EmtAdapter` 为假对象（记录 send_order/Logout 调用、可注入 mock 串）；EventEngine 用假对象记录注册；不连 SDK。
