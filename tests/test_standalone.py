"""The Screener imports no other component and opens no foreign database (RULES D1)."""
import ast
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src" / "screener"
FORBIDDEN = {"datafeeder", "newsfeeder", "eventhub", "analysts", "registrar", "predictor", "trading", "finn"}


def test_no_forbidden_imports():
    bad = []
    for f in SRC.rglob("*.py"):
        for node in ast.walk(ast.parse(f.read_text())):
            names = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                names = [node.module]
            for n in names:
                if n.split(".")[0] in FORBIDDEN:
                    bad.append((f.name, n))
    assert not bad, bad


def test_no_float_arithmetic_modules_use_decimal():
    """Money and percent code must not call float()."""
    for name in ("snapshot.py", "profile.py", "events.py"):
        tree = ast.parse((SRC / name).read_text())
        calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call)
                 and isinstance(n.func, ast.Name) and n.func.id == "float"]
        assert not calls, name
