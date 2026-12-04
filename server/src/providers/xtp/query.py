"""XTP 在途委托查询（薄适配，不进 vnpy 源码）。

TdApi 绑定已暴露 queryUnfinishedOrdersEx/onQueryOrderEx；vnpy gateway 未包装。

⚠️ 参数顺序（反汇编 libxtptraderapi.so 实证）：
    QueryUnfinishedOrdersEx(uint64 session_id, int request_id)
  —— session 在前、request_id 在后。传反会把时间戳当 session 去查槽位，
  XTP SessionMgr::GetSession 无边界检查 → 数组越界 SIGSEGV（2026-11-24 生产事故）。
  且登录完成前 session_id=0，禁止查询。

回调采用**一次性永久安装**的 dispatcher（按 reqid 分发），不再动态挂/删实例属性，
避免迟到回调打到已删除方法。
"""
from __future__ import annotations

import threading
import time

_LOCK = threading.Lock()


def _ensure_hook(td_api) -> dict | None:
    st = getattr(td_api, "_qx_state", None)
    if isinstance(st, dict) and "pending" in st:
        return st
    st = {"pending": {}, "lock": threading.Lock()}

    def _cb(data, error, reqid, last, session):
        try:
            with st["lock"]:
                ent = st["pending"].get(int(reqid))
                if ent is None:
                    return
                if data:
                    oid = str(data.get("order_xtp_id") or data.get("orderid") or "")
                    if oid:
                        ent["buf"][oid] = data
                if last:
                    ent["event"].set()
        except Exception:   # noqa: BLE001 —— C++ 回调线程禁抛
            pass

    try:
        td_api.onQueryOrderEx = _cb
        td_api._qx_state = st
    except Exception:   # noqa: BLE001
        return None
    return st


def query_unfinished_orders(td_api, timeout_s: float = 3.0) -> dict[str, dict] | None:
    """三态返回：None=查询失败/未登录/超时；{}=成功且确实无在途；非空=在途集合。

    批205：原用 `{}` 同时表示「无在途」与「失败」，撤单方据此退回 DB 历史状态
    盲撤已成交单（11000305）。失败必须显式为 None，空结果才是可信的空集。
    """
    if td_api is None or not hasattr(td_api, "queryUnfinishedOrdersEx"):
        return None
    sid = int(getattr(td_api, "session_id", 0) or 0)
    if sid <= 0:
        return None   # 未登录：XTP 会话槽不存在，调用会越界崩溃
    with _LOCK:
        st = _ensure_hook(td_api)
        if st is None:
            return None
        rid = int(time.time() * 1000) % 2_000_000_000
        ent = {"buf": {}, "event": threading.Event()}
        with st["lock"]:
            st["pending"][rid] = ent
        try:
            # session 在前、request_id 在后（见模块 docstring 反汇编证据）
            td_api.queryUnfinishedOrdersEx(sid, rid)
            complete = bool(ent["event"].wait(max(0.1, float(timeout_s))))
            # 超时但未收 last：已收到部分视为不完整的在途集合（仍可撤已发现真单），
            # 只有一条未收到才算查询失败——避免急停因 last 慢而全跳。
            return dict(ent["buf"]) if (complete or ent["buf"]) else None
        except Exception:   # noqa: BLE001
            return None
        finally:
            with st["lock"]:
                st["pending"].pop(rid, None)   # 迟到回调按 reqid 丢弃，不碰方法
