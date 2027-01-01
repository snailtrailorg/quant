"""模块分层断言（2026-08-19 立；批241 AST 化补盲）。

规则：
1. quant_common 纯度：禁止 import 任何 src.* 业务模块（它被所有层依赖，反向=全图成环）；
   第三方白名单（cryptography/python-dotenv/redis）之外不得引入重型依赖
2. 层级禁上行：LAYER 定义分层，下层不得 import 上层（lazy import 一并计入）
3. 特定禁边（历史违规回归锁）：feishu_bot→web_api 等寄生曾两次发生
4. 禁止裸包名 import 与指向本地包的 import_module 常量（批241：堵正则扫描盲区）
"""
import ast
import os
import sys

SRC = os.path.join(os.path.dirname(__file__), "..", "src")

LAYER = {
    "quant_common": 0,
    "ports": 1, "registry": 1,          # D32：端口/注册表只依赖层 0
    "data_platform": 1, "alert_notify": 2, "strategy_framework": 2,
    "risk_control": 2, "astock_analysis": 2, "llm_gateway": 2, "strategies": 2,
    "providers": 2,                     # D32：插件只依赖 ports + quant_common
    "strategy_runner": 3, "md_hub": 3, "data_sync": 3, "scheduler": 3, "health_monitor": 3,
    "im_bot": 3,   # 19 号 §3:IM 统一接入服务层(Provider/凭证/用户)
    "td_exec": 3,  # 批241：执行守护进程与 runner 同层
    "web_api": 4, "feishu_bot": 4,
    "email_service": 2,
    "agent_platform": 2,  # D35 批253：M07/M08 智能体平台层2
}
# 合法的跨层豁免（横向服务依赖，已审；批241 删死豁免 strategy_framework→data_platform、
# llm_gateway→alert_notify——前者本就向下、后者已无引用）
EXEMPT_UPWARD = {
    ("alert_notify", "data_platform"),      # 告警写 PG/Valkey（横向，data_sync 等同款）
    ("data_platform", "alert_notify"),      # tushare_adapter 同步失败告警（lazy）
    ("health_monitor", "data_platform"),
    ("alert_notify", "im_bot"),         # 批 7：告警出网经 IM 统一接入发送（服务间横向调用，
                                        # 同 data_platform↔alert_notify 先例；im_bot 保持层 3 不动）
    ("strategy_runner", "alert_notify"),
}
FORBIDDEN_EDGES = {
    ("feishu_bot", "web_api"),   # P-F1：audit_log 曾寄生 web_api.auth（已下沉 data_platform）
    ("md_hub", "strategy_runner"),   # 共享工具曾寄生 runner（已归位 quant_common）
    ("scheduler", "web_api"),   # 业务逻辑曾寄生 HTTP 入口（已归位 llm_gateway/email_service）
}


def _is_src(mod):
    return os.path.isdir(os.path.join(SRC, mod)) or \
        os.path.exists(os.path.join(SRC, mod + ".py"))


def _record_target(m: str, lineno: int, src_mod: str, edges, naked, dynamic, *, dynamic_import: bool):
    """把一个模块字符串计入边/裸包/动态集合。"""
    segs = m.split(".")
    top = segs[1] if segs[0] == "src" and len(segs) > 1 else segs[0]
    if dynamic_import:
        if top in LAYER or _is_src(top):
            dynamic.add((src_mod, lineno, m))
    elif segs[0] != "src" and (top in LAYER or _is_src(top)):
        naked.add((src_mod, lineno, m))
    if top in LAYER and top != src_mod:
        edges.add((src_mod, top))


def _import_module_aliases(tree: ast.AST) -> set[str]:
    aliases = {"import_module"}
    for n in ast.walk(tree):
        if isinstance(n, ast.ImportFrom) and n.module in ("importlib", "importlib.import_module"):
            for a in n.names:
                if a.name == "import_module":
                    aliases.add(a.asname or a.name)
    return aliases


def _scan_tree(tree: ast.AST, parts: tuple[str, ...], src_mod: str, _depth: int = 0):
    """返回 (edges, naked, dynamic)；覆盖顶层/lazy/相对/裸包/别名/动态/exec 字符串 import。"""
    edges, naked, dynamic = set(), set(), set()
    pkg_depth = len(parts) - 1
    aliases = _import_module_aliases(tree)
    for n in ast.walk(tree):
        if isinstance(n, ast.ImportFrom):
            if n.level == 0 and n.module:
                if n.module == "src":
                    # from src import web_api（含 as 别名）
                    for a in n.names:
                        _record_target(f"src.{a.name}", n.lineno, src_mod, edges, naked, dynamic,
                                       dynamic_import=False)
                else:
                    _record_target(n.module, n.lineno, src_mod, edges, naked, dynamic,
                                   dynamic_import=False)
            elif n.level > 0:
                remaining = pkg_depth - (n.level - 1)
                if n.module:
                    rest = n.module.split(".")[0]
                    target = rest if remaining <= 0 else parts[0]
                    if target and target != src_mod:
                        edges.add((src_mod, target))
                else:
                    # from .. import web_api（相对裸导入子包）
                    for a in n.names:
                        if a.name in LAYER:
                            edges.add((src_mod, a.name))
                        elif _is_src(a.name):
                            naked.add((src_mod, n.lineno, a.name))
        elif isinstance(n, ast.Import):
            for a in n.names:
                _record_target(a.name, n.lineno, src_mod, edges, naked, dynamic, dynamic_import=False)
        elif isinstance(n, ast.Call):
            fn = n.func
            # __import__("src.web_api.main") / import_module("...") / getattr(importlib,"import_module")("...")
            is_dyn = (
                (isinstance(fn, ast.Name) and (fn.id == "__import__" or fn.id in aliases))
                or (isinstance(fn, ast.Attribute) and fn.attr in ("import_module", "__import__"))
                or (isinstance(fn, ast.Call) and isinstance(fn.func, ast.Name) and fn.func.id == "getattr"
                    and len(fn.args) >= 2 and isinstance(fn.args[1], ast.Constant)
                    and fn.args[1].value in ("import_module", "__import__"))
            )
            if is_dyn and n.args and isinstance(n.args[0], ast.Constant) and isinstance(n.args[0].value, str):
                _record_target(n.args[0].value, n.lineno, src_mod, edges, naked, dynamic,
                               dynamic_import=True)
            # exec("from src...") / eval(...)
            elif (isinstance(fn, ast.Name) and fn.id in ("exec", "eval")
                  and _depth < 2 and n.args and isinstance(n.args[0], ast.Constant)
                  and isinstance(n.args[0].value, str) and "import" in n.args[0].value):
                try:
                    e, na, dy = _scan_tree(ast.parse(n.args[0].value), parts, src_mod, _depth + 1)
                    edges |= e
                    naked |= na
                    dynamic |= dy
                except SyntaxError:
                    pass
    return edges, naked, dynamic


def _collect():
    edges, naked, dynamic = set(), set(), set()
    for root, dirs, files in os.walk(SRC):
        dirs[:] = [d for d in dirs if d != "__pycache__"]
        for f in files:
            if not f.endswith(".py"):
                continue
            path = os.path.join(root, f)
            rel = os.path.relpath(path, SRC)
            parts = tuple(rel.split(os.sep))
            src_mod = parts[0][:-3] if parts[0].endswith(".py") else parts[0]
            tree = ast.parse(open(path, encoding="utf-8", errors="ignore").read(), filename=path)
            e, na, dy = _scan_tree(tree, parts, src_mod)
            edges |= e
            naked |= na
            dynamic |= dy
    return edges, naked, dynamic


_EDGES, _NAKED, _DYNAMIC = _collect()


def _edges_from_source(src_text: str, rel: str = "pkg/mod.py"):
    """供负向自证注入假源码，不写真实文件。"""
    parts = tuple(rel.split("/"))
    src_mod = parts[0][:-3] if parts[0].endswith(".py") else parts[0]
    return _scan_tree(ast.parse(src_text), parts, src_mod)


class TestLayering:
    def test_quant_common_purity(self):
        """quant_common 是公共底座：出边只许指向非 src 模块（业务反向=全图成环）。"""
        bad = [e for e in _EDGES if e[0] == "quant_common" and e[1] in LAYER]
        assert not bad, f"quant_common 出现业务依赖: {bad}"

    def test_no_upward_imports(self):
        """下层不得 import 上层（lazy/相对/裸包/import_module 常量全部计入）。"""
        violations = []
        for a, b in _EDGES:
            la, lb = LAYER.get(a), LAYER.get(b)
            if la is not None and lb is not None and la < lb and (a, b) not in EXEMPT_UPWARD:
                violations.append(f"{a}(层{la}) → {b}(层{lb})")
        assert not violations, "层级违规:\n  " + "\n  ".join(sorted(violations))

    def test_forbidden_edges_never_return(self):
        """历史寄生边回归锁（发生过的错位不许复发）。"""
        bad = [e for e in FORBIDDEN_EDGES if e in _EDGES]
        assert not bad, f"历史违规边复发: {bad}"

    def test_no_naked_or_dynamic_local_imports(self):
        """禁裸包名 import 与指向本地包的 import_module 常量（第三方动态加载不误伤）。"""
        assert not _NAKED, f"裸包名 import: {sorted(_NAKED)}"
        assert not _DYNAMIC, f"本地包动态 import: {sorted(_DYNAMIC)}"

    def test_guard_catches_upward_and_naked_imports(self):
        """负向自证：守门必须拦住上行、裸包、别名/反射/exec 与动态本地 import。"""
        e, na, dy = _edges_from_source(
            "from data_platform.db import get_conn\n"
            "from src import web_api\n"
            "def lazy():\n"
            "    import src.web_api.main\n"
            "    importlib.import_module('src.strategy_runner.exec_planner')\n"
            "    __import__('src.td_exec.main')\n"
            "    from importlib import import_module as _im\n"
            "    _im('src.scheduler.tasks')\n"
            "    getattr(importlib, 'import_module')('src.md_hub.main')\n"
            "    exec('from src import feishu_bot')\n"
            "    from .. import alert_notify\n",
            "quant_common/fake.py")
        for target in ("data_platform", "web_api", "strategy_runner", "td_exec",
                       "scheduler", "md_hub", "feishu_bot", "alert_notify"):
            assert ("quant_common", target) in e, f"漏检上行 import: {target}"
        assert na and dy
        # 第三方动态加载不得误伤
        _e2, _na2, dy2 = _edges_from_source(
            "importlib.import_module('emt_trader_api')\n"
            "getattr(importlib, 'import_module')('vnpy_xtp')\n",
            "strategy_framework/fake.py")
        assert not dy2

    def test_quant_common_third_party_whitelist(self):
        """第三方白名单（P-S4：'只许 stdlib'自相矛盾——cryptography/dotenv 是基础库；
        批18 加 redis：SSE 跨进程桥技术依赖，全站 requirements 已有，同审批路径）。"""
        # 批241 AST 化补盲后发现 depjudge.py 另有 packaging（版本解析轻依赖，既有在管）
        allowed = {"cryptography", "dotenv", "redis", "packaging"}
        path = os.path.join(SRC, "quant_common")
        for f in os.listdir(path):
            if not f.endswith(".py"):
                continue
            txt = open(os.path.join(path, f), encoding="utf-8", errors="ignore").read()
            for m in ast.walk(ast.parse(txt)):
                if isinstance(m, ast.ImportFrom) and m.level == 0 and m.module:
                    tops = [m.module.split(".")[0]]
                elif isinstance(m, ast.Import):
                    tops = [a.name.split(".")[0] for a in m.names]
                else:
                    continue
                for top in tops:
                    if top in ("src", "__future__"):
                        continue
                    if top not in allowed and not _is_stdlib(top):
                        raise AssertionError(f"quant_common/{f} 引入白名单外依赖: {top}")


def _is_stdlib(name):
    return name in getattr(sys, "stdlib_module_names", ()) or name in sys.builtin_module_names
