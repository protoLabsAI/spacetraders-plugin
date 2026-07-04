"""Python 3.9 import-compat guard (plugin-wide, AST-based, host-free).

PEP 604 unions (``dict | None``) in def signatures are evaluated at DEF time, so on
Python <3.10 a module using them fails at IMPORT unless it carries
``from __future__ import annotations``. CI runs 3.12 where the syntax just works, which
is exactly why nothing catches the regression before ship: v2.7.0 added ``dict | None``
signatures to analysis.py — the one core module without the future import — and on a
3.9 runtime (this dev box's system python among them) the import died at collection.
Because tools.py, fleet.py and __init__.py all ``from .analysis import …``, that takes
down the ENTIRE plugin, not just the ranker.

This suite is the 3.12-runnable proxy: statically walk every module's annotations and
require the future import wherever ``X | Y`` appears. Pure stdlib ``ast`` — no host,
no 3.9 interpreter needed.
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def _annotation_roots(tree: ast.Module):
    """Every annotation expression in the module — arg/return/variable annotations.
    Only these are rescued by the future import; `|` anywhere else (defaults,
    isinstance) is a runtime expression this guard rightly ignores."""
    for node in ast.walk(tree):
        if isinstance(node, ast.AnnAssign):
            yield node.annotation
        elif isinstance(node, ast.arg) and node.annotation is not None:
            yield node.annotation
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.returns is not None:
            yield node.returns


def _uses_pep604_unions(tree: ast.Module) -> bool:
    return any(
        isinstance(sub, ast.BinOp) and isinstance(sub.op, ast.BitOr)
        for root in _annotation_roots(tree)
        for sub in ast.walk(root)
    )


def _has_future_annotations(tree: ast.Module) -> bool:
    return any(
        isinstance(node, ast.ImportFrom)
        and node.module == "__future__"
        and any(alias.name == "annotations" for alias in node.names)
        for node in tree.body
    )


def test_pep604_annotations_require_the_future_import():
    offenders = []
    for path in sorted(ROOT.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        if _uses_pep604_unions(tree) and not _has_future_annotations(tree):
            offenders.append(path.name)
    assert offenders == [], (
        "PEP 604 unions in annotations without `from __future__ import annotations` "
        f"break import on Python 3.9: {offenders} (add the future import right after "
        "the module docstring, like every other module here)"
    )
