"""M06 agent_audit 唯一 SQL 归属：只追加 + HMAC 哈希链 + 只读投影（D35 P0-2，层1）。

写入顺序恒为：advisory 事务锁 → 序列分配 → 尾哈希 → 同事务 SET LOCAL ROLE
quant_audit_writer → INSERT；conn 由调用方 M05 controlled_transaction 提供（同一受控事务）。
写不可用抛 503 AUDIT_WRITE_UNAVAILABLE，尾哈希校验失败抛 503 AUDIT_CHAIN_BROKEN；
agent_audit_verify 完好 True、链断 False 并告警（不抛码）。
组合根按审计链专用用途注入 SigningKey 与验签多键窗口（M28）。
"""
from __future__ import annotations

import hashlib
import logging

from src.quant_common.agent_dto import AuditEntry, AuditEvent, SigningKey
from src.quant_common.errors import ApiErrorBase
from src.quant_common.jcs import canonicalize, hmac_chain_hash

from .agent_event_vocab import AUDIT_ACTIONS, AUDIT_OUTCOMES, GENESIS_PREV_HASH

_logger = logging.getLogger("data_platform.agent_audit")

_ADVISORY_LOCK_KEY = 741920260101
_AUDIT_WRITE_ROLE = "quant_audit_writer"
_signing_key: SigningKey | None = None
_verify_keys: dict[str, bytes] = {}


def configure(signing_key: SigningKey, verify_keys: dict[str, bytes] | None = None) -> None:
    """组合根注入审计链当前签发密钥与新旧并存验签窗口（禁跨用途回退）。"""
    global _signing_key, _verify_keys
    if not signing_key.kid or not signing_key.key:
        raise ValueError("审计链密钥非法")
    _signing_key = signing_key
    keys = dict(verify_keys or {signing_key.kid: signing_key.key})
    if signing_key.kid not in keys:
        raise ValueError("审计链验签窗口缺当前 kid")
    _verify_keys = keys


def _key_for(kid: str) -> SigningKey:
    if not _signing_key:
        raise ApiErrorBase(503, "AUDIT_WRITE_UNAVAILABLE", "审计链写密钥未注入")
    if kid == _signing_key.kid:
        return _signing_key
    raw = _verify_keys.get(kid)
    if not raw:
        raise ApiErrorBase(503, "AUDIT_CHAIN_BROKEN", f"审计链密钥窗口缺 kid={kid}")
    return SigningKey(kid, raw)


def _entry_payload(event_seq: int, event: AuditEvent, detail_digest: str,
                   kid: str, prev_hash: str) -> dict:
    return {
        "event_seq": int(event_seq),
        "actor_user_id": str(event.actor_user_id),
        "action": str(event.action),
        "target": str(event.target),
        "outcome": str(event.outcome),
        "ts": str(event.ts),
        "detail_digest": str(detail_digest),
        "kid": str(kid),
        "prev_hash": str(prev_hash),
    }


def _detail_digest(event: AuditEvent) -> str:
    # 唯一规范化原语取 M02 JCS，禁 "|" 拼接带来的字段边界歧义
    payload = {"actor_user_id": event.actor_user_id, "action": event.action,
               "target": event.target, "outcome": event.outcome, "ts": event.ts}
    return hashlib.sha256(canonicalize(payload).encode("utf-8")).hexdigest()


def _entry_hash(event_seq: int, event: AuditEvent, detail_digest: str,
                kid: str, prev_hash: str) -> str:
    return hmac_chain_hash(_entry_payload(event_seq, event, detail_digest, kid, prev_hash),
                           _key_for(kid))


def append_audit(conn, event: AuditEvent) -> AuditEntry:
    """受控动作同一事务内追加一条审计；失败回滚整笔受控动作。"""
    if not _signing_key:
        _logger.error("AUDIT_WRITE_UNAVAILABLE: 审计链写密钥未注入")
        raise ApiErrorBase(503, "AUDIT_WRITE_UNAVAILABLE", "审计链写密钥未注入")
    if event.action not in AUDIT_ACTIONS or event.outcome not in AUDIT_OUTCOMES:
        _logger.error("AUDIT_WRITE_UNAVAILABLE: 审计事件枚举非法 action=%s outcome=%s",
                      event.action, event.outcome)
        raise ApiErrorBase(503, "AUDIT_WRITE_UNAVAILABLE", "审计事件枚举非法")
    try:
        # ① advisory 事务锁，串行化尾哈希取数与序列分配
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (_ADVISORY_LOCK_KEY,))
        # ② 全局单调序列分配
        seq = int(conn.execute("SELECT nextval('agent_audit_event_seq_seq')").fetchone()[0])
        # ③ 尾哈希 + 尾行完整性复核（防已落库条目被篡改/伪造 HMAC）
        tail = conn.execute(
            "SELECT event_seq, actor_user_id, action, target, outcome, ts, "
            "detail_digest, kid, prev_hash, entry_hash FROM agent_audit "
            "ORDER BY event_seq DESC LIMIT 1"
        ).fetchone()
        if tail is None:
            prev_hash = GENESIS_PREV_HASH
        else:
            (last_seq, actor, action, target, outcome, ts,
             detail_digest, kid, p_hash, e_hash) = tail
            # 序列单调严格递增（PG 序列在回滚事务中会跳号，禁强制 +1）
            if int(last_seq) >= seq:
                _logger.error("AUDIT_CHAIN_BROKEN: 序列非递增 last=%s next=%s", last_seq, seq)
                raise ApiErrorBase(503, "AUDIT_CHAIN_BROKEN", "审计链序列非递增")
            tail_event = AuditEvent(actor_user_id=actor, action=action, target=target,
                                    outcome=outcome, ts=ts)
            if str(e_hash) != _entry_hash(
                    int(last_seq), tail_event, str(detail_digest), str(kid), str(p_hash)):
                _logger.error("AUDIT_CHAIN_BROKEN: 尾条目 HMAC 校验失败 seq=%s", last_seq)
                raise ApiErrorBase(503, "AUDIT_CHAIN_BROKEN", "审计链尾哈希校验失败")
            prev_hash = str(e_hash)
        digest = _detail_digest(event)
        kid = _signing_key.kid
        entry_hash = _entry_hash(seq, event, digest, kid, prev_hash)
        # ④ 同事务切 NOLOGIN 审计写角色（quant 显式 ACL + BEFORE INSERT 触发器双重剥夺）
        conn.execute(f"SET LOCAL ROLE {_AUDIT_WRITE_ROLE}")
        try:
            conn.execute(
                "INSERT INTO agent_audit (event_seq, actor_user_id, action, target, outcome, ts, "
                "detail_digest, kid, prev_hash, entry_hash) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (seq, event.actor_user_id, event.action, event.target, event.outcome, event.ts,
                 digest, kid, prev_hash, entry_hash),
            )
        finally:
            conn.execute("RESET ROLE")
        return AuditEntry(event_seq=seq, prev_hash=prev_hash, entry_hash=entry_hash,
                          actor_user_id=event.actor_user_id, action=event.action,
                          target=event.target, outcome=event.outcome, ts=event.ts)
    except ApiErrorBase:
        raise
    except Exception as e:
        _logger.error("AUDIT_WRITE_UNAVAILABLE: 审计写入失败: %s", e)
        raise ApiErrorBase(503, "AUDIT_WRITE_UNAVAILABLE", f"审计写入不可用：{e}") from e


def read_audit(actor_user_id: str | None, lo, hi, limit: int) -> list[AuditEntry]:
    """只读投影（agent_audit_view，不含会话正文）；None = admin 全量，非 None = 归属过滤。"""
    from .db import get_conn

    clauses = []
    args: list = []
    if lo is not None:
        clauses.append("event_seq >= %s")
        args.append(int(lo))
    if hi is not None:
        clauses.append("event_seq <= %s")
        args.append(int(hi))
    if actor_user_id is not None:
        clauses.append("actor_user_id = %s")
        args.append(str(actor_user_id))
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    sql = ("SELECT event_seq, prev_hash, entry_hash, actor_user_id, action, target, outcome, ts "
           f"FROM agent_audit_view{where} ORDER BY event_seq ASC LIMIT %s")
    args.append(int(limit))
    with get_conn() as conn:
        rows = conn.execute(sql, tuple(args)).fetchall()
    return [AuditEntry(*row) for row in rows]


def agent_audit_verify(lo, hi) -> bool:
    """全链/区间校验：创世或 lo 前驱起链、event_seq 严格单调、按 kid 选键一次验 HMAC、prev_hash 衔接。"""
    from .db import get_conn

    clauses = []
    args: list = []
    if lo is not None:
        clauses.append("event_seq >= %s")
        args.append(int(lo))
    if hi is not None:
        clauses.append("event_seq <= %s")
        args.append(int(hi))
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    sql = ("SELECT event_seq, actor_user_id, action, target, outcome, ts, "
           "detail_digest, kid, prev_hash, entry_hash FROM agent_audit"
           + where + " ORDER BY event_seq ASC")
    try:
        with get_conn() as conn:
            # 区间校验取 lo 前一行 entry_hash 起链；无前驱才从创世起链
            if lo is not None:
                before = conn.execute(
                    "SELECT entry_hash FROM agent_audit WHERE event_seq < %s "
                    "ORDER BY event_seq DESC LIMIT 1", (int(lo),)
                ).fetchone()
            else:
                before = None
            rows = conn.execute(sql, tuple(args)).fetchall()
        prev = str(before[0]) if before is not None else GENESIS_PREV_HASH
        last_seq = None
        for seq, actor, action, target, outcome, ts, digest, kid, p_hash, e_hash in rows:
            seq = int(seq)
            if last_seq is not None and seq <= last_seq:
                _logger.warning("AUDIT_CHAIN_BROKEN: 链序非递增 last=%s cur=%s", last_seq, seq)
                return False
            if str(p_hash) != prev:
                _logger.warning("AUDIT_CHAIN_BROKEN: prev_hash 断链 seq=%s", seq)
                return False
            ev = AuditEvent(actor_user_id=actor, action=action, target=target,
                            outcome=outcome, ts=ts)
            if str(e_hash) != _entry_hash(seq, ev, str(digest), str(kid), str(p_hash)):
                _logger.warning("AUDIT_CHAIN_BROKEN: HMAC 失配 seq=%s kid=%s", seq, kid)
                return False
            prev = str(e_hash)
            last_seq = seq
        return True
    except Exception as e:
        _logger.warning("AUDIT_CHAIN_BROKEN: 校验异常: %s", e)
        return False


# 按月预建分区：迁移 0235 建当月+后两月，后续巡检由 deploy/scripts/agent_audit_partitions.sh
# 以 quant 身份执行（运行时 src/ 禁 DDL，见 tests/test_batch183_index_governance.py）。
