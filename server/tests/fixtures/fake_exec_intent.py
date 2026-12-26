"""批239 测试专用内存 Fake：镜像 exec_intent 模块函数签名与 SQL 守卫条件（零真库访问）。

Fake 的 transition 复用真实 EI.ALLOWED_TRANSITIONS；finish_live_intent / try_start_slice_wal /
finish_paper_expired 的条件守卫与 COALESCE 不覆盖语义与层1 SQL 逐条对齐。
"""
from __future__ import annotations

import threading
from contextlib import contextmanager
from datetime import datetime, timezone

from src.data_platform import exec_intent as EI
from src.data_platform.order_states import ORDER_FINAL_STATES

MONKEYPATCHED_NAMES = (
    "next_seq", "insert_intent", "get_pending_intents", "get_intent",
    "transition", "list_intents", "intent_metrics",
    "record_signal_id", "get_signal_ids", "reconcile_live_fills", "has_open_orders",
    "list_slices", "claim_slice", "update_slice", "get_order_for_slice",
    "try_start_slice_wal", "reject_slice_with_wal",
    "list_unsettled_intent_orders", "reconcile_intent_fills",
    "mark_intent_stopping", "finish_live_intent", "paper_intent_lock",
    "get_paper_fill", "claim_paper_attempt", "finish_paper_done", "finish_paper_expired",
)


class FakeEIStore:
    def __init__(self, monkeypatch=None):
        self.rows: dict[int, dict] = {}
        self.slices: dict[tuple[int, int], dict] = {}
        self.orders: list[dict] = []
        self.trades: list[dict] = []
        self.paper_fills: dict[int, dict] = {}
        self.alerts: list[tuple] = []
        self.seq: dict[tuple, int] = {}
        self.signals: dict[int, list[int]] = {}
        self.cursor_broken = False
        self._order_seq = 1000
        self._lock = threading.RLock()
        if monkeypatch is not None:
            for name in MONKEYPATCHED_NAMES:
                monkeypatch.setattr(EI, name, getattr(self, name))

    # ---- 基础 CRUD / CAS（镜像原函数） ----
    def next_seq(self, task_id, source, event_ts, action, *, fingerprint=""):
        if fingerprint:
            import hashlib as _hl
            return int.from_bytes(_hl.sha256(fingerprint.encode()).digest()[:4], "big") & 0x7FFFFFFF
        return max([int(r["seq"]) for r in self.rows.values()
                    if (r["task_id"], r["source"], r["event_ts"], r["action"])
                    == (task_id, source, event_ts, action)] or [0]) + 1

    def insert_intent(self, row):
        key = row["intent_key"]
        for r in self.rows.values():
            if r["intent_key"] == key:
                return None
        iid = max(self.rows, default=0) + 1
        self.rows[iid] = {"id": iid, "status": "pending", "filled_volume": 0.0,
                          "planned_volume": None, "avg_fill_price": None,
                          "expire_reason": None, "place_attempted_at": None,
                          "stop_reason": None, **row}
        return iid

    def get_pending_intents(self, task_id, *, limit=200):
        return [dict(r) for r in self.rows.values()
                if r["task_id"] == task_id and r["status"] in ("pending", "executing")][:limit]

    def get_intent(self, intent_id):
        r = self.rows.get(intent_id)
        return dict(r) if r is not None else None

    def transition(self, intent_id, *, status, planned_volume=None, filled_volume=None,
                   avg_fill_price=None, expire_reason=None, expected_states=None):
        with self._lock:
            r = self.rows.get(intent_id)
            if not r:
                return False
            sources = expected_states or tuple(EI.ALLOWED_TRANSITIONS)
            if r["status"] not in sources or status not in EI.ALLOWED_TRANSITIONS.get(r["status"], ()):
                return False
            r["status"] = status
            for k, v in (("planned_volume", planned_volume), ("filled_volume", filled_volume),
                         ("avg_fill_price", avg_fill_price), ("expire_reason", expire_reason)):
                if v is not None:
                    r[k] = v
            return True

    def list_intents(self, task_id, *, limit=100):
        return [dict(r) for r in reversed(list(self.rows.values())) if r["task_id"] == task_id][:limit]

    def intent_metrics(self, task_id, *, now=None):
        now = now or datetime.now(timezone.utc)
        from src.strategy_runner.exec_planner import _parse_dt
        rows = [r for r in self.rows.values() if r["task_id"] == task_id]
        pend = [max(0.0, (now - _parse_dt(r["execute_after"])).total_seconds())
                for r in rows if r["status"] == "pending"]
        done = [r for r in rows if r["status"] == "done"]
        return {"pending_count": len(pend),
                "oldest_pending_age_s": round(max(pend), 1) if pend else 0.0,
                "expired_count": sum(1 for r in rows if r["status"] == "expired"),
                "done_count": len(done),
                "partial_count": sum(1 for r in done
                                     if (r["filled_volume"] or 0) < (r["planned_volume"] or 0)),
                "failed_count": sum(1 for r in rows if r["status"] == "failed")}

    # ---- 旧 Valkey 游标接口（planner 已禁用，仅保留模块测试兼容） ----
    def record_signal_id(self, intent_id, signal_id):
        if signal_id is None or self.cursor_broken:
            return False
        self.signals.setdefault(intent_id, []).append(int(signal_id))
        return True

    def get_signal_ids(self, intent_id):
        if self.cursor_broken:
            return None
        return list(self.signals.get(intent_id, []))

    def reconcile_live_fills(self, signal_ids):
        return (0.0, 0.0)

    def has_open_orders(self, signal_ids):
        return False

    # ---- 辅助测试方法 ----
    def add_order_row(self, *, intent_id, slice_index=None, signal_id=None, status="submitted",
                      symbol="600000.XSHG", vt_orderid="", client_order_id=None, ts=None,
                      account_code="td-1", volume=100, price=10.0, error=None):
        self._order_seq += 1
        row = {"id": self._order_seq, "intent_id": intent_id, "slice_index": slice_index,
               "signal_id": signal_id, "status": status, "error": error, "symbol": symbol,
               "vt_orderid": vt_orderid or f"XTP.{self._order_seq}",
               "client_order_id": client_order_id or f"cid-{self._order_seq}",
               "ts": ts or datetime.now(timezone.utc), "account_code": account_code,
               "volume": volume, "price": price}
        self.orders.append(row)
        return row["id"]

    def orders_for_intent(self, intent_id):
        sids = [s["signal_id"] for (i, _), s in self.slices.items()
                if i == intent_id and s.get("signal_id") is not None]
        return [o for o in self.orders if o.get("intent_id") == intent_id or o.get("signal_id") in sids]

    # ---- 切片 PG 状态 ----
    def list_slices(self, intent_id):
        return [dict(r) for k, r in sorted(self.slices.items())
                if k[0] == intent_id]

    def claim_slice(self, intent_id, slice_index, *, volume, req_id, not_after):
        with self._lock:
            key = (int(intent_id), int(slice_index))
            if key in self.slices:
                return False
            now = datetime.now(timezone.utc)
            self.slices[key] = {
                "slice_index": int(slice_index), "status": "claiming", "volume": float(volume),
                "req_id": req_id, "not_after": not_after, "signal_id": None, "order_row_id": None,
                "reject_reason": None, "created_at": now, "updated_at": now,
            }
            return True

    def update_slice(self, intent_id, slice_index, *, status, signal_id=None, order_row_id=None,
                     reject_reason=None, expected=("claiming",)):
        if status not in EI.SLICE_STATUS:
            raise ValueError(status)
        with self._lock:
            r = self.slices.get((int(intent_id), int(slice_index)))
            if not r or r["status"] not in expected:
                return False
            r["status"] = status
            for k, v in (("signal_id", signal_id), ("order_row_id", order_row_id),
                         ("reject_reason", reject_reason)):
                if v is not None:
                    r[k] = v
            r["updated_at"] = datetime.now(timezone.utc)
            return True

    def get_order_for_slice(self, intent_id, slice_index):
        matches = [o for o in self.orders
                   if o.get("intent_id") == intent_id and o.get("slice_index") == slice_index]
        if not matches:
            return None
        o = max(matches, key=lambda x: x["id"])
        return {"id": o["id"], "signal_id": o.get("signal_id"),
                "status": o["status"], "error": o.get("error")}

    def try_start_slice_wal(self, intent_id, slice_index, *, account_code, order, signal_id,
                            bar_fingerprint):
        with self._lock:
            r = self.rows.get(intent_id)
            reason = None
            if not r or r["status"] != "executing" or r.get("stop_reason") is not None:
                reason = "INTENT_NOT_EXECUTABLE"
            s = self.slices.get((int(intent_id), int(slice_index)))
            if reason is None and (not s or s["status"] != "claiming"):
                reason = "SLICE_NOT_CLAIMING"
            if reason is None:
                oid = self.add_order_row(
                    intent_id=intent_id, slice_index=slice_index, signal_id=signal_id,
                    status="submitting", symbol=order.get("symbol", "600000.XSHG"),
                    account_code=account_code)
                s.update(status="submitted", signal_id=signal_id or s.get("signal_id"),
                         order_row_id=oid)
                return oid, None
            if s is not None and s["status"] == "claiming":
                s.update(status="rejected", reject_reason=reason)
            self.add_order_row(intent_id=intent_id, slice_index=slice_index,
                               signal_id=signal_id, status="rejected", symbol=order.get("symbol"),
                               account_code=account_code, error=reason)
            return None, reason

    def reject_slice_with_wal(self, intent_id, slice_index, *, account_code, order, signal_id,
                              bar_fingerprint, reason):
        with self._lock:
            if intent_id is not None and slice_index is not None:
                s = self.slices.get((int(intent_id), int(slice_index)))
                if s and s["status"] == "claiming":
                    s.update(status="rejected", reject_reason=str(reason)[:200])
            return self.add_order_row(
                intent_id=intent_id, slice_index=slice_index, signal_id=signal_id,
                status="rejected", symbol=order.get("symbol"), account_code=account_code,
                error=str(reason))

    def list_unsettled_intent_orders(self, intent_id):
        return [dict(o) for o in self.orders_for_intent(intent_id)
                if o["status"] not in ORDER_FINAL_STATES]

    def reconcile_intent_fills(self, intent_id):
        oids = {o["id"] for o in self.orders_for_intent(intent_id)}
        trs = [t for t in self.trades if t["order_id"] in oids]
        tot = sum(float(t["volume"]) for t in trs)
        avg = sum(float(t["volume"]) * float(t["price"]) for t in trs) / tot if tot > 0 else 0.0
        return tot, avg

    def mark_intent_stopping(self, intent_id, reason, *, planned_volume=None):
        if not reason or reason not in EI.EXPIRE_REASONS:
            raise ValueError(reason)
        with self._lock:
            r = self.rows.get(intent_id)
            if not r or r["status"] not in ("pending", "executing"):
                return False
            r["status"] = "executing"
            r["stop_reason"] = reason
            if r.get("planned_volume") is None and planned_volume is not None:
                r["planned_volume"] = planned_volume
            return True

    def finish_live_intent(self, intent_id, *, expire_reason, planned_volume=None):
        with self._lock:
            r = self.rows.get(intent_id)
            if not r or r["status"] not in ("pending", "executing"):
                return "", 0.0, 0.0
            if any(k[0] == intent_id and s["status"] == "claiming" for k, s in self.slices.items()):
                return "blocked", 0.0, 0.0
            if self.list_unsettled_intent_orders(intent_id):
                return "blocked", 0.0, 0.0
            filled, avg = self.reconcile_intent_fills(intent_id)
            if filled > 0:
                r.update(status="done", filled_volume=filled, avg_fill_price=avg,
                         expire_reason=None, stop_reason=None)
                if r.get("planned_volume") is None and planned_volume is not None:
                    r["planned_volume"] = planned_volume
                return "done", filled, avg
            rsn = expire_reason if expire_reason in EI.EXPIRE_REASONS else "window_missed"
            r.update(status="expired", expire_reason=rsn, stop_reason=None)
            if r.get("planned_volume") is None and planned_volume is not None:
                r["planned_volume"] = planned_volume
            return "expired", 0.0, 0.0

    # ---- Paper ----
    @contextmanager
    def paper_intent_lock(self, intent_id):
        with self._lock:
            yield

    def get_paper_fill(self, intent_id):
        f = self.paper_fills.get(intent_id)
        return dict(f) if f else None

    def claim_paper_attempt(self, intent_id):
        with self._lock:
            r = self.rows.get(intent_id)
            if not r or r.get("place_attempted_at") is not None or r["status"] != "executing":
                return False
            r["place_attempted_at"] = datetime.now(timezone.utc)
            return True

    def finish_paper_done(self, intent_id, planned_volume=None):
        with self._lock:
            f = self.paper_fills.get(intent_id)
            r = self.rows.get(intent_id)
            if not f or not r or r["status"] not in ("pending", "executing"):
                return False
            r.update(status="done", filled_volume=f["volume"], avg_fill_price=f["price"],
                     expire_reason=None, stop_reason=None)
            if r.get("planned_volume") is None and planned_volume is not None:
                r["planned_volume"] = planned_volume
            return True

    def finish_paper_expired(self, intent_id, reason, *, planned_volume=None):
        if reason not in EI.EXPIRE_REASONS:
            raise ValueError(reason)
        with self._lock:
            r = self.rows.get(intent_id)
            if (r and r["status"] in ("pending", "executing")
                    and not self.paper_fills.get(intent_id)):
                r.update(status="expired", expire_reason=reason, stop_reason=None)
                if r.get("planned_volume") is None and planned_volume is not None:
                    r["planned_volume"] = planned_volume
                return "expired"
        return "done" if self.finish_paper_done(intent_id, planned_volume=planned_volume) else ""
