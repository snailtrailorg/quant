"""M28 D35 新增密钥用途隔离、按用途供给与 kid 轮换唯一 Python 真源（层2）。

消费 M23 部署注入的密钥材料（shared/agent_keys/<purpose>/，quant:quant 0700/0600，
不放进 release 切片、不新增 sudoers 别名）；组合根按用途将键封装为 SigningKey 与
新旧并存验签窗口注入 M02/M06/M09/M15/M16/M19；不替代既有 JWT_SECRET。

轮换语义（批254 L2 唯一声明）：
- 触发源唯一 = rotate_signing_key(purpose)；传播 = 各消费进程经 load_signing_keys(purpose) 热重载；
- 窗口边界 = KEY_ROTATION_GRACE_S（唯一常量）；签发只用当前 kid，验签按 kid 一次选键，
  禁跨用途/默认密钥回退；
- 失败（版本表写失败/材料缺失/热重载失败）保留旧窗口、拒签新签发、fail-closed 不静默降级，
  以 KEY_ROTATION_FAILED 经 stdlib 日志留痕（含 purpose/kid/错误摘要，不含密钥材料）。
"""
from __future__ import annotations

import json
import logging
import os
import secrets
import time
from pathlib import Path

from src.quant_common.errors import ApiErrorBase  # M01 为本模块唯一 D35 依赖

_logger = logging.getLogger("agent_platform.key_supply")

KEY_PURPOSES: tuple[str, ...] = ("token", "tools_digest", "audit_chain", "im_identity")
KEY_ROTATION_GRACE_S: int = 300
KEY_ROTATION_FAILED: str = "KEY_ROTATION_FAILED"

_KEY_MIN_BYTES = 32
_FILE_MODE = 0o600
_DIR_MODE = 0o700
_FAILED_ROTATIONS: set[str] = set()


def _log_failed(purpose: str, kid: str, err: object) -> None:
    """唯一失败留痕 + 拒签闸同源绑定：含 purpose/kid/错误摘要，绝不输出密钥材料。"""
    _FAILED_ROTATIONS.add(purpose)
    _logger.error("%s purpose=%s kid=%s err=%s", KEY_ROTATION_FAILED, purpose, kid,
                  str(err).splitlines()[0][:200] if err else "unknown")


def key_dir(purpose: str) -> Path:
    if purpose not in KEY_PURPOSES:
        raise ApiErrorBase(503, "FAIL_CLOSED", f"未知密钥用途: {purpose}")
    # 唯一注入口：组合根/M23 通道显式给 QUANT_AGENT_KEY_DIR，禁在 M28 复刻部署根路径常量
    root = os.environ.get("QUANT_AGENT_KEY_DIR")
    if not root:
        _log_failed(purpose, "", "QUANT_AGENT_KEY_DIR 未注入")
        raise ApiErrorBase(503, "FAIL_CLOSED", "密钥目录未注入")
    return Path(root) / purpose


def _versions_path(purpose: str) -> Path:
    return key_dir(purpose) / "versions.json"


def _read_versions(purpose: str, *, allow_missing: bool = False) -> dict:
    path = _versions_path(purpose)
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except FileNotFoundError:
        if allow_missing:
            return {"active_kid": "", "retired": []}
        _log_failed(purpose, "", "versions.json 缺失")
        raise ApiErrorBase(503, "FAIL_CLOSED", f"密钥版本表不可用: {purpose}")
    except Exception as e:
        _log_failed(purpose, "", e)
        raise ApiErrorBase(503, "FAIL_CLOSED", f"密钥版本表不可用: {purpose}") from e
    if (not isinstance(data, dict) or not isinstance(data.get("active_kid"), str)
            or not data["active_kid"] or not isinstance(data.get("retired"), list)):
        _log_failed(purpose, str(data.get("active_kid", ""))[:128] if isinstance(data, dict) else "",
                    "versions.json 结构非法")
        raise ApiErrorBase(503, "FAIL_CLOSED", f"密钥版本表非法: {purpose}")
    return data


def _read_key(purpose: str, kid: str) -> bytes:
    if not kid or "/" in kid or "\\" in kid or ".." in kid:
        _log_failed(purpose, kid, "kid 非法")
        raise ApiErrorBase(503, "FAIL_CLOSED", "密钥 kid 非法")
    path = key_dir(purpose) / f"{kid}.key"
    try:
        raw = path.read_text(encoding="utf-8").strip()
        key = bytes.fromhex(raw)
    except Exception as e:
        _log_failed(purpose, kid, e)
        raise ApiErrorBase(503, "FAIL_CLOSED", f"密钥材料缺失或损坏: {purpose}") from e
    if len(key) < _KEY_MIN_BYTES:
        _log_failed(purpose, kid, "密钥长度不足")
        raise ApiErrorBase(503, "FAIL_CLOSED", "密钥长度不足")
    return key


def _atomic_write(path: Path, text: str) -> None:
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(6)}.tmp")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, _FILE_MODE)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def load_signing_keys(purpose: str) -> dict[str, bytes]:
    """按用途热重载当前 + 宽限窗口内旧 kid 的验签多键窗口；禁跨用途/默认回退。

    成功热重载即清该用途拒签闸；任何版本表/材料读取失败经 _log_failed 置闸并 fail-closed。
    """
    data = _read_versions(purpose)
    active = data["active_kid"]
    now = time.time()
    kids = {active}
    for item in data["retired"]:
        if (isinstance(item, dict) and isinstance(item.get("kid"), str)
                and isinstance(item.get("rotated_at"), (int, float))
                and now - float(item["rotated_at"]) <= KEY_ROTATION_GRACE_S):
            kids.add(item["kid"])
    keys = {kid: _read_key(purpose, kid) for kid in sorted(kids)}
    _FAILED_ROTATIONS.discard(purpose)
    return keys


def rotate_signing_key(purpose: str) -> str:
    """kid 轮换唯一触发源；成功返回新 kid，失败保留旧窗口并置拒签闸。"""
    new_kid = ""
    try:
        data = _read_versions(purpose, allow_missing=True)
        old_active = data["active_kid"]
        now = time.time()
        new_kid = f"{purpose}-{int(now * 1000)}-{secrets.token_hex(4)}"
        directory = key_dir(purpose)
        directory.mkdir(mode=_DIR_MODE, parents=True, exist_ok=True)
        os.chmod(directory, _DIR_MODE)
        _atomic_write(directory / f"{new_kid}.key", secrets.token_bytes(32).hex())
        retired = [
            item for item in data["retired"]
            if (isinstance(item, dict) and isinstance(item.get("kid"), str)
                and isinstance(item.get("rotated_at"), (int, float))
                and now - float(item["rotated_at"]) <= KEY_ROTATION_GRACE_S)
        ]
        if old_active:
            retired.append({"kid": old_active, "rotated_at": now})
        _atomic_write(_versions_path(purpose), json.dumps(
            {"active_kid": new_kid, "retired": retired}, ensure_ascii=False),
        )
    except ApiErrorBase as e:
        _log_failed(purpose, new_kid, f"轮换中止: {e.detail}")
        _FAILED_ROTATIONS.add(purpose)
        raise
    except Exception as e:
        _log_failed(purpose, new_kid, e)
        _FAILED_ROTATIONS.add(purpose)
        raise ApiErrorBase(503, "FAIL_CLOSED", f"密钥轮换失败: {purpose}") from e
    _FAILED_ROTATIONS.discard(purpose)
    return new_kid


def active_signing_key(purpose: str) -> tuple[str, bytes]:
    """组合根取当前签发用 (kid, key)；轮换失败态拒签新签发（fail-closed）。"""
    if purpose in _FAILED_ROTATIONS:
        _log_failed(purpose, "", "轮换失败态拒签")
        raise ApiErrorBase(503, "FAIL_CLOSED", f"密钥轮换失败，拒签新签发: {purpose}")
    data = _read_versions(purpose)
    kid = data["active_kid"]
    try:
        return kid, _read_key(purpose, kid)
    except ApiErrorBase:
        _log_failed(purpose, kid, "当前签发密钥不可用")
        raise
