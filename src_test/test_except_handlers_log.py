# SPDX-License-Identifier: Apache-2.0
"""A broad ``except`` in the shipped code must log or re-raise.

``except Exception`` (or a bare ``except``) that swallows an error with no trace
hides failures. Every such handler in ``src/`` and ``hybrid_code_rag_mcp/`` must
contain a ``log_*`` call, a logger call, a ``print(..., file=...)`` or a ``raise``.
Handlers that surface the error another way are listed in ``ALLOWED`` with the
reason. The check is by file and function, so it does not break when lines move,
and an entry that no longer matches a silent handler fails the test.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCAN_DIRS = ("src", "hybrid_code_rag_mcp")

_LOGGER_METHODS = {"debug", "info", "warning", "warn", "error", "exception", "critical"}
_BROAD = {"Exception", "BaseException"}

# (path relative to the repo root, dotted function path) -> reason
ALLOWED = {
    ("src/shared/log.py", "_safe_write"): "the logger cannot log its own failure",
    ("src/shared/log.py", "_safe_flush"): "the logger cannot log its own failure",
    ("src/shared/log.py", "_emit"): "the logger cannot log its own failure (falls back to a safe write)",
    ("src/shared/log.py", "log_debug"): "the logger cannot log its own failure",
    ("hybrid_code_rag_mcp/_log.py", "_emit"): "the logger cannot log its own failure",
    (
        "src/index_rag.py",
        "_perform_refresh_qdrant_impl._parser_thread_fn",
    ): "parser thread: the exception is stored in _parser_error and re-raised by the main thread",
    (
        "src/shared/index_meta.py",
        "verify_provenance",
    ): "the failure is appended to check.errors and reported to the caller",
}


def _is_broad(handler: ast.ExceptHandler) -> bool:
    t = handler.type
    if t is None:
        return True
    elems = t.elts if isinstance(t, ast.Tuple) else [t]
    return any(isinstance(e, ast.Name) and e.id in _BROAD for e in elems)


def _surfaces_error(handler: ast.ExceptHandler) -> bool:
    for stmt in handler.body:
        for node in ast.walk(stmt):
            if isinstance(node, ast.Raise):
                return True
            if isinstance(node, ast.Call):
                f = node.func
                if isinstance(f, ast.Name):
                    if f.id.startswith("log") or f.id.startswith("_log"):
                        return True
                    if f.id == "print" and any(k.arg == "file" for k in node.keywords):
                        return True
                elif isinstance(f, ast.Attribute) and f.attr in _LOGGER_METHODS:
                    return True
    return False


class _Visitor(ast.NodeVisitor):
    def __init__(self) -> None:
        self.stack: list[str] = []
        self.found: list[tuple[str, int]] = []

    def _scoped(self, node) -> None:
        self.stack.append(node.name)
        self.generic_visit(node)
        self.stack.pop()

    visit_FunctionDef = _scoped
    visit_AsyncFunctionDef = _scoped

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        # Classes do not add to the dotted path: methods are listed as "Class.method"
        self.stack.append(node.name)
        self.generic_visit(node)
        self.stack.pop()

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
        if _is_broad(node) and not _surfaces_error(node):
            self.found.append((".".join(self.stack) or "<module>", node.lineno))
        self.generic_visit(node)


def _silent_handlers() -> list[tuple[str, str, int]]:
    out = []
    for d in SCAN_DIRS:
        for path in sorted((ROOT / d).rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            rel = path.relative_to(ROOT).as_posix()
            tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=rel)
            v = _Visitor()
            v.visit(tree)
            out.extend((rel, scope, line) for scope, line in v.found)
    return out


def test_broad_except_handlers_log_or_raise():
    silent = [(rel, scope, line) for rel, scope, line in _silent_handlers() if (rel, scope) not in ALLOWED]
    assert not silent, (
        "except Exception / bare except without a log call or raise (add log_warn, or "
        "log_debug(..., exc_info=True) for a probe or hot path; see AGENTS.md):\n"
        + "\n".join(f"  {rel}:{line} in {scope}" for rel, scope, line in silent)
    )


def test_allowlist_has_no_stale_entries():
    seen = {(rel, scope) for rel, scope, _ in _silent_handlers()}
    stale = sorted(set(ALLOWED) - seen)
    assert not stale, f"ALLOWED entries that match no silent handler any more: {stale}"


def test_checker_flags_a_silent_handler_and_accepts_a_logging_one():
    silent = ast.parse("def f():\n    try:\n        g()\n    except Exception:\n        pass\n")
    logged = ast.parse("def f():\n    try:\n        g()\n    except Exception as e:\n        log_warn(str(e))\n")
    reraised = ast.parse("def f():\n    try:\n        g()\n    except BaseException:\n        cleanup()\n        raise\n")
    narrow = ast.parse("def f():\n    try:\n        g()\n    except OSError:\n        pass\n")
    bare = ast.parse("def f():\n    try:\n        g()\n    except:\n        pass\n")

    def count(tree):
        v = _Visitor()
        v.visit(tree)
        return len(v.found)

    assert count(silent) == 1
    assert count(bare) == 1
    assert count(logged) == 0
    assert count(reraised) == 0
    assert count(narrow) == 0


@pytest.mark.parametrize("key", sorted(ALLOWED))
def test_allowlist_entries_have_a_reason(key):
    assert ALLOWED[key].strip()
