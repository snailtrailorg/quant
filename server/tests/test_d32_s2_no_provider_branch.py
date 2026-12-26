"""S2 守门：端口/注册表/领域层不得出现 provider 或 category 分支（D32 §十四）。

批241 扩面：扫描面扩到 strategy_framework/data_platform/strategy_runner/scheduler/td_exec，
词表增 `astock`/`crypto` 市场词；存量合法分支以 `LEGACY_BRANCHES`（文件, 字面量, 文件内序号, 行文本）
登记，**只许减不许增**，按序号+行文本锚定：上方插行不漂移，删旧增新同字面量也不假绿。

口径：
- 禁 `Compare`（`==`/`!=`/`in`）任一侧为 provider/category/市场字面量，含元组/列表/集合展开
- 禁 `match` 的 `case "xtp"`（与 if/elif 等价，不能留正门）
- 允许：dict/列表字面量作注册表、函数默认值

词表从 `quant_common/markets.py` 派生（单一真源），不在这里手抄——新增 provider 自动纳入。
防空转：目标目录必须存在且各有 ≥1 个 .py。
"""

from __future__ import annotations

import ast
import os
from collections import Counter

from src.quant_common.markets import ASSET_CATEGORIES, MARKETS, NON_DATA_PROVIDERS, PROVIDER_MARKET

SRC = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src"))
TARGETS = [
    "ports", "registry", os.path.join("quant_common", "domain"),
    "strategy_framework", "data_platform", "strategy_runner", "scheduler", "td_exec",
]

# 词表单一真源：provider 来自 markets 两张映射（+ paper 虚拟通道），category 来自 ASSET_CATEGORIES
PROVIDER_LITERALS = set(PROVIDER_MARKET) | set(NON_DATA_PROVIDERS) | {"paper"}
CATEGORY_LITERALS = set(ASSET_CATEGORIES) | {"future", "option"}   # 后两个是 D32 扩展位
MARKET_LITERALS = set(MARKETS)   # 从 markets.py 单一真源派生
BRANCH_LITERALS = PROVIDER_LITERALS | CATEGORY_LITERALS | MARKET_LITERALS

# 存量白名单：按 (文件, 字面量, 序号, 该行去空白源码) 锚定——上方插行不漂移，
# 删一处旧分支再新增一处同字面量分支会改变行文本 → 不再假绿（审稿 B-P2-9）。
LEGACY_BRANCHES: frozenset[tuple[str, str, int, str]] = frozenset({
    ('data_platform/adapters/base.py', 'astock', 1, 'if kind == "astock":'),
    ('data_platform/adapters/base.py', 'convertible', 1, 'if sub == "convertible":'),
    ('data_platform/adapters/base.py', 'listed_fund', 1, 'if kind == "listed_fund":'),
    ('data_platform/adapters/base.py', 'listed_fund', 2, 'if kind == "listed_fund":'),
    ('data_platform/adapters/base.py', 'listed_fund', 3, 'api = "fund_daily" if sub == "listed_fund" else "daily"'),
    ('data_platform/adapters/base.py', 'listed_fund', 4, 'kind_param = "E" if sub == "listed_fund" else "astock"'),
    ('data_platform/adapters/base.py', 'stock', 1, '_log_bar_quality_local(df, "bar_daily" if sub == "stock" else "listed_fund_daily")'),
    ('data_platform/adapters/base.py', 'stock', 2, 'df = self.pull_daily_batch(start, "astock" if sub == "stock" else sub)'),
    ('data_platform/adapters/base.py', 'stock', 3, '_log_bar_quality_local(df, "bar_daily" if sub == "stock" else "listed_fund_daily")'),
    ('data_platform/adapters/binance_adapter.py', 'perp', 1, 'if kind == "bar_daily" and sub_kind in (None, "perp"):'),
    ('data_platform/adapters/binance_adapter.py', 'perp', 2, 'if kind == "bar_minute" and sub_kind in (None, "perp"):'),
    ('data_platform/adapters/joinquant_adapter.py', 'astock', 1, 'if kind not in ("astock",):'),
    ('data_platform/adapters/joinquant_adapter.py', 'stock', 1, 'if kind == "static_list" and sub_kind == "stock":'),
    ('data_platform/adapters/okx_adapter.py', 'perp', 1, 'if kind == "bar_daily" and sub_kind in (None, "perp"):'),
    ('data_platform/adapters/okx_adapter.py', 'perp', 2, 'if kind == "bar_minute" and sub_kind in (None, "perp"):'),
    ('data_platform/config_store.py', 'paper', 1, '_slot(sid)["paper" if mode == "paper" else "live"] = cnt'),
    ('data_platform/perms.py', 'convertible', 1, 'if attr.category == "convertible" and not conv_ok:'),
    ('data_platform/perms.py', 'stock', 1, 'if attr.category == "stock":'),
    ('data_platform/security_master.py', 'convertible', 1, 'if category in ("listed_fund", "convertible", "fund", "reits"):'),
    ('data_platform/security_master.py', 'fund', 1, 'if category in ("listed_fund", "convertible", "fund", "reits"):'),
    ('data_platform/security_master.py', 'listed_fund', 1, 'if category in ("listed_fund", "convertible", "fund", "reits"):'),
    ('data_platform/security_master.py', 'reits', 1, 'if category in ("listed_fund", "convertible", "fund", "reits"):'),
    ('data_platform/security_master.py', 'stock', 1, 'if category == "stock":'),
    ('data_platform/specs.py', 'crypto', 1, 'if market == "crypto":'),
    ('data_platform/specs.py', 'perp', 1, 'if cat == "perp":'),
    ('strategy_framework/backtest.py', 'crypto', 1, 'session_anchor=None if _bars_market == "crypto" else 570)'),
    ('strategy_framework/backtest.py', 'crypto', 2, 'session_anchor=None if _bars_market == "crypto" else 570)'),
    ('strategy_framework/cross_section.py', 'convertible', 1, 'elif category == "convertible":'),
    ('strategy_framework/cross_section.py', 'listed_fund', 1, 'elif category == "listed_fund":'),
    ('strategy_framework/execution_rules.py', 'crypto', 1, 'if syms and all(m == "crypto" for m in markets):'),
    ('strategy_framework/strategy.py', 'astock', 1, 'if m not in ("astock", "crypto"):'),
    ('strategy_framework/strategy.py', 'crypto', 1, 'session_anchor=None if mk == "crypto" else 570)'),
    ('strategy_framework/strategy.py', 'crypto', 2, 'if m not in ("astock", "crypto"):'),
    ('strategy_framework/strategy.py', 'crypto', 3, 'return m == "crypto"'),
    ('strategy_runner/exec_planner.py', 'crypto', 1, 'is_crypto=(market == "crypto"), lot_size=max(1, int(lot_size or 100)))'),
    ('strategy_runner/exec_planner.py', 'crypto', 2, 'is_crypto = (spec.market == "crypto")'),
    ('strategy_runner/exec_planner.py', 'crypto', 3, 'is_crypto = (spec.market == "crypto")'),
    ('strategy_runner/hub_worker.py', 'crypto', 1, 'session_anchor=None if market == "crypto" else 570)   # A 股 09:30 / 加密 UTC'),
    ('strategy_runner/main.py', 'paper', 1, 'if task_mode not in ("live", "paper"):'),
    ('strategy_runner/main.py', 'paper', 2, 'is_paper = task_mode == "paper"'),
    ('td_exec/main.py', 'xtp', 1, 'if ident.get("provider") == "xtp":'),
})


def _literals(node: ast.AST) -> set[str]:
    """取比较操作数里的字符串字面量（含元组/列表/集合展开，堵 `p in ("xtp",)`）。"""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return {node.value}
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        out: set[str] = set()
        for e in node.elts:
            out |= _literals(e)
        return out
    return set()


def _hits_from_tree(tree: ast.AST, rel: str,
                    lines: list[str] | None = None) -> list[tuple[str, str, int, str]]:
    """返回 (文件, 字面量, 行号, 该行去空白源码)。"""
    hits: list[tuple[str, str, int, str]] = []
    for node in ast.walk(tree):
        lits: set[str] = set()
        if isinstance(node, ast.Compare):
            for s in [node.left, *node.comparators]:
                lits |= _literals(s) & BRANCH_LITERALS
        elif isinstance(node, ast.Match):
            for case in node.cases:
                if isinstance(case.pattern, ast.MatchValue):
                    lits |= _literals(case.pattern.value) & BRANCH_LITERALS
        if lits:
            line = lines[node.lineno - 1].strip() if lines and 0 < node.lineno <= len(lines) else ""
            for lit in sorted(lits):
                hits.append((rel, lit, node.lineno, line))
    return sorted(hits, key=lambda x: (x[2], x[1]))


def find_branch_keys() -> set[tuple[str, str, int, str]]:
    """返回 (文件, 字面量, 序号, 行文本) 集合；序号按源码行序编号。"""
    seq: Counter = Counter()
    out: set[tuple[str, str, int, str]] = set()
    for target in TARGETS:
        root = os.path.join(SRC, target)
        if not os.path.isdir(root):
            raise AssertionError(f"扫描目标不存在：{root}（目录改名后本守门会静默变绿，故直接失败）")
        for dirpath, _dirs, files in os.walk(root):
            for fn in files:
                if not fn.endswith(".py"):
                    continue
                path = os.path.join(dirpath, fn)
                rel = os.path.relpath(path, SRC).replace(os.sep, "/")
                text = open(path, encoding="utf-8").read()
                tree = ast.parse(text, filename=path)
                for f, lit, _lineno, line in _hits_from_tree(tree, rel, text.splitlines()):
                    seq[(f, lit)] += 1
                    out.add((f, lit, seq[(f, lit)], line))
    return out


def find_branches() -> list[str]:
    seq: Counter = Counter()
    hits: list[str] = []
    for target in TARGETS:
        root = os.path.join(SRC, target)
        if not os.path.isdir(root):
            raise AssertionError(f"扫描目标不存在：{root}")
        for dirpath, _dirs, files in os.walk(root):
            for fn in files:
                if not fn.endswith(".py"):
                    continue
                path = os.path.join(dirpath, fn)
                rel = os.path.relpath(path, SRC).replace(os.sep, "/")
                text = open(path, encoding="utf-8").read()
                tree = ast.parse(text, filename=path)
                for f, lit, _lineno, line in _hits_from_tree(tree, rel, text.splitlines()):
                    seq[(f, lit)] += 1
                    hits.append(f"{rel} 比较字面量 {lit!r} #{seq[(f, lit)]} | {line}")
    return hits


def test_no_new_provider_category_or_market_branch():
    hits = find_branch_keys()
    new = hits - LEGACY_BRANCHES
    assert not new, "新增 provider/category/市场分支：\n  " + "\n  ".join(map(str, sorted(new)))
    stale = LEGACY_BRANCHES - hits
    assert not stale, "存量豁免已消失（请同步删减 LEGACY_BRANCHES）：\n  " + "\n  ".join(map(str, sorted(stale)))


def test_targets_are_not_empty():
    """防空转：每个目标目录至少有一个 .py。"""
    for target in TARGETS:
        root = os.path.join(SRC, target)
        pys = [f for _d, _s, fs in os.walk(root) for f in fs if f.endswith(".py")]
        assert pys, f"扫描目标为空：{target}"


def test_literals_expand_tuple():
    """堵 `p in ("xtp",)`：元组/列表/集合内的字面量必须被展开。"""
    expr = ast.parse('p in ("xtp", "emt")').body[0].value
    assert isinstance(expr, ast.Compare)
    assert _literals(expr.comparators[0]) == {"xtp", "emt"}


def test_guard_catches_new_market_branch():
    """负向自证：新增 `== "crypto"` 分支必须被拦住，且行文本变化不可被序号掩盖。"""
    tree = ast.parse('def f(m):\n    return m == "crypto"\n')
    assert _hits_from_tree(tree, "fake/new.py", ['def f(m):', '    return m == "crypto"']) == [
        ("fake/new.py", "crypto", 2, 'return m == "crypto"')]
    tree2 = ast.parse('def f(m):\n    if m == "crypto":\n        return 1\n')
    assert _hits_from_tree(tree2, "fake/new.py", ['def f(m):', '    if m == "crypto":', '        return 1']) == [
        ("fake/new.py", "crypto", 2, 'if m == "crypto":')]
