"""守门：全仓 StrategyConfig(...) 构造只传当前字段——防批203 删字段后调用点残留。"""
import ast
import dataclasses
from pathlib import Path

from src.strategy_framework.strategy import StrategyConfig


def test_all_strategy_config_calls_use_known_fields():
    fields = {f.name for f in dataclasses.fields(StrategyConfig)}
    root = Path(__file__).resolve().parents[1] / "src"
    offenders = []
    for file in root.rglob("*.py"):
        try:
            tree = ast.parse(file.read_text(encoding="utf-8"))
        except (SyntaxError, UnicodeDecodeError):
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "StrategyConfig":
                bad = {k.arg for k in node.keywords if k.arg} - fields
                if bad:
                    offenders.append((str(file.relative_to(root)), sorted(bad)))
    assert not offenders, f"StrategyConfig 构造传入已删字段: {offenders}"
