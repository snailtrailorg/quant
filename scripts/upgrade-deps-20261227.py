#!/usr/bin/env python3
"""依赖定点升级：从 PyPI 官方 JSON 取 sha256，整块替换 requirements.lock 中目标包 hash。

用法：python3 scripts/upgrade-deps-20261227.py [--dry-run]

纪律（用户裁定）：
- 清单取 UI/生产安全快照真源；hash 只取 PyPI 官方 JSON `digests.sha256`，不手算/不编造。
- 单包失败不中断、不回滚，尽可能升级更多包；结果逐包打印，末尾汇总。
- 兼容 Python 3.11（requires_python 不含 3.11 的包跳过，不进 lock）。
- 平台 wheel 按旧版文件名形态精确匹配新版同款（保持 lock 体积与平台集合不变）。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LOCK = ROOT / "server" / "requirements.lock"
PY = "3.11.13"   # 生产 venv 实际解释器（3.11.13）；soupsieve>=3.11.5 等 patch 级要求据此判定

# (包名, UI 当前版本, UI 最新版本) —— 2026-12-27 生产安全快照「是否有更新=是」全量
SPECS = [
    ("pycryptodome", "4.7.0", "4.8.1"),
    ("pygments", "2.21.0", "2.21.1"),
    ("soupsieve", "4.1.4", "4.1.6"),
    ("psycopg", "3.3.9", "3.3.11"),
    ("pyparsing", "3.3.3", "3.3.4"),
    ("starlette", "1.10.0", "1.11.2"),
    ("httpcore2", "2.18.1", "2.18.2"),
    ("httpx2", "2.18.1", "2.18.2"),
    ("idna", "3.21", "3.22"),
    ("psycopg-binary", "3.3.9", "3.3.11"),
    ("lark-oapi", "1.9.0", "1.10.0"),
    ("markdown-it-py", "4.3.0", "4.4.0"),
    ("plotly", "7.2.0", "7.3.0"),
    ("jiter", "0.19.0", "0.21.0"),
    ("multidict", "7.2.1", "7.3.0"),
    ("narwhals", "2.30.0", "2.31.0"),
    ("openai", "3.65.0", "3.76.1"),
    ("opentelemetry-api", "1.46.1", "1.46.2"),
    ("platformdirs", "4.14.9", "4.16.0"),
    ("python-dotenv", "1.2.4", "1.2.5"),
    ("python-multipart", "0.0.34", "0.0.37"),
    ("tqdm", "4.70.1", "4.70.2"),
    ("tushare", "1.4.29", "1.4.30"),
    ("uvicorn", "0.56.0", "0.58.0"),
    ("uvloop", "0.23.0", "0.24.0"),
    ("vnpy-ctastrategy", "1.4.1", "1.5.1"),
    ("croniter", "7.0.0", "8.0.1"),
    ("fastapi", "0.165.2", "0.168.5"),
    ("filelock", "4.3.3", "4.7.0"),
    ("urllib3", "2.8.0", "2.8.1"),
    ("pyyaml", "6.0.4", "6.0.5"),
    ("rpds-py", "2026.9.1", "2026.12.2"),
]

# 补锁：新增包引入的传递依赖（产物已在生产 venv 中，锁闭包要求带 hash）
EXTRA_LOCK = [("mdurl", "—", "0.1.2")]


def pypi_json(name: str, ver: str) -> dict:
    url = f"https://pypi.org/pypi/{name}/{ver}/json"
    with urllib.request.urlopen(url, timeout=25) as r:
        return json.load(r)


def py311_ok(requires_python: str | None) -> bool:
    if not requires_python:
        return True
    try:
        from packaging.specifiers import SpecifierSet
        from packaging.version import Version
        return Version(PY) in SpecifierSet(requires_python)
    except ImportError:
        # 无 packaging 时的保守判据：显式要求 >=3.12+ 则跳过
        m = re.search(r">=\s*3\.(\d+)", requires_python)
        return not m or int(m.group(1)) <= 11


def block_re(name: str):
    return re.compile(
        r"(?ms)^" + re.escape(name) + r"(\[[^\]]+\])?==[^\s\\]+ \\\n"
        r"((?:    --hash=sha256:[0-9a-f]+ \\\n)*    --hash=sha256:[0-9a-f]+)(?:\n|$)")


def render_block(name: str, extras: str, ver: str, hashes: list[str]) -> str:
    lines = [f"{name}{extras}=={ver} \\"]
    for i, h in enumerate(sorted(set(hashes))):
        suffix = " \\" if i < len(hashes) - 1 else ""
        lines.append(f"    --hash=sha256:{h}{suffix}")
    return "\n".join(lines) + "\n"


def new_filename(old_fn: str, cur: str, new: str) -> str:
    """按旧版文件名形态替换版本串（保留 wheel tag / sdist 后缀）。"""
    for a, b in ((f"-{cur}-", f"-{new}-"), (f"-{cur}.", f"-{new}."),
                 (f"_{cur}_", f"_{new}_"), (f"_{cur}.", f"_{new}.")):
        if a in old_fn:
            return old_fn.replace(a, b, 1)
    return ""


def insert_sorted(text: str, name: str, block: str) -> str:
    key = (name.lower().replace("_", "-"), "")
    lines = text.splitlines(keepends=True)
    pos = None
    for i, ln in enumerate(lines):
        m = re.match(r"^([A-Za-z0-9_.-]+)(\[[^\]]+\])?==", ln)
        if not m:
            continue
        k = (m.group(1).lower().replace("_", "-"), m.group(2) or "")
        if k > key:
            pos = i
            break
    if pos is None:
        return text.rstrip("\n") + "\n\n" + block
    return "".join(lines[:pos]) + block + "\n" + "".join(lines[pos:])


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    text = LOCK.read_text(encoding="utf-8")
    results: list[tuple[str, str, str, str]] = []

    for name, cur, new in SPECS + EXTRA_LOCK:
        try:
            dst = pypi_json(name, new)
            if not py311_ok(dst["info"].get("requires_python")):
                results.append((name, cur, new, f"SKIP requires_python={dst['info']['requires_python']}"))
                continue
            by_fn = {u["filename"]: u["digests"]["sha256"] for u in dst["urls"]}
            m = block_re(name).search(text)
            if m:
                extras = m.group(1) or ""
                lock_ver = m.group(0).split("==", 1)[1].split(" ", 1)[0]
                if name not in {s[0] for s in EXTRA_LOCK} and lock_ver != cur:
                    results.append((name, cur, new, f"SKIP lock={lock_ver} != ui={cur}"))
                    continue
                old_hashes = re.findall(r"--hash=sha256:([0-9a-f]+)", m.group(2))
                src = pypi_json(name, lock_ver)
                old_by_hash = {u["digests"]["sha256"]: u["filename"] for u in src["urls"]}
                matched = []
                for h in old_hashes:
                    fn = old_by_hash.get(h)
                    if not fn:
                        continue
                    nfn = new_filename(fn, lock_ver, new)
                    if nfn in by_fn:
                        matched.append(by_fn[nfn])
                if not matched:
                    results.append((name, cur, new, "SKIP 无匹配的新版文件 hash"))
                    continue
                text = text[:m.start()] + render_block(name, extras, new, matched) + text[m.end():]
                results.append((name, lock_ver, new, f"OK {len(matched)} hashes (旧 {len(old_hashes)})"))
            else:
                if name in {s[0] for s in EXTRA_LOCK}:
                    hashes = [u["digests"]["sha256"] for u in dst["urls"]]
                else:
                    # 新增包：纯 py wheel+sdist 取全部；平台 wheel 取 cp311 linux x86_64 + sdist
                    hashes = [u["digests"]["sha256"] for u in dst["urls"]
                              if ("none-any.whl" in u["filename"]
                                  or ("cp311" in u["filename"] and "manylinux" in u["filename"]
                                      and "x86_64" in u["filename"])
                                  or u["filename"].endswith(".tar.gz"))]
                    if not hashes:
                        hashes = [u["digests"]["sha256"] for u in dst["urls"]]
                text = insert_sorted(text, name, render_block(name, "", new, hashes))
                results.append((name, "未在 lock", new, f"ADD {len(hashes)} hashes"))
        except Exception as e:
            results.append((name, cur, new, f"FAIL {type(e).__name__}: {str(e)[:100]}"))

    for name, cur, new, status in results:
        print(f"{name:22s} {cur:12s} -> {new:12s} {status}")
    ok = sum(1 for r in results if r[3].startswith(("OK", "ADD")))
    print(f"\n汇总：{ok}/{len(results)} 包已更新；失败/跳过 {len(results) - ok} 包")
    if not args.dry_run and ok:
        LOCK.write_text(text, encoding="utf-8")
        print(f"已写 {LOCK}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
