"""审计链血缘（A03 §15.4：signal→order_log.bar_fingerprint 贯通）。

V2-5：SM 对账端点（/sm-reconcile）已整链删除（无告警下游、仅喂被删的 quality 页签）；
本文件只保留与对账无关的审计血缘端点。
"""
from fastapi import APIRouter, Depends

from src.web_api.auth import require_perm
from src.web_api.errors import ApiError

router = APIRouter(prefix="/api/quality", tags=["quality"])


@router.get("/lineage/{signal_id}")
async def lineage(signal_id: int, _u: dict = Depends(require_perm("system_config"))):
    """审计链贯通（验收②）：signal→order_log.bar_fingerprint→血缘三列一条链（A03 §15.4）。"""
    from src.data_platform.db import get_conn
    with get_conn() as conn:
        cur = conn.execute(
            "SELECT s.id, s.ts, s.strategy_id, s.symbol, s.action, s.source, s.fetched_at, s.dataset_version, "
            "o.bar_fingerprint FROM signal_log s "
            "LEFT JOIN order_log o ON o.signal_id = s.id "
            "WHERE s.id = %s ORDER BY o.id DESC LIMIT 1", (signal_id,))
        r = cur.fetchone()
    if not r:
        raise ApiError(404, "NOT_FOUND", "signal 不存在")
    return {"signal": dict(zip(("id", "ts", "strategy_id", "symbol", "action",
                                "source", "fetched_at", "dataset_version"), r[:8])),
            "bar_fingerprint": r[8]}
