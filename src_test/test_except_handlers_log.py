# SPDX-License-Identifier: Apache-2.0
"""A broad ``except`` in the shipped code must log or re-raise.

``except Exception`` (or a bare ``except``) that swallows an error with no trace
hides failures. Every such handler in ``src/`` and ``hybrid_code_rag_mcp/`` must
contain a recognised log call or a ``raise`` that is a direct statement of the
handler, or sits in a nested ``if`` / ``try`` inside it. A log or raise inside a
nested ``def``, ``lambda`` or ``class``, or under ``if False`` (or another
constant-false test), does not count. A conditional ``raise`` counts only when
every path logs or raises.

Recognised log calls are the ``log_*`` helpers from ``shared.log`` and
``hybrid_code_rag_mcp._log``, ``log_unreadable``, and ``print(..., file=sys.stderr)``.
``login()``, ``client.info()`` and similar names are not log calls.

Handlers that surface the error another way are listed in ``ALLOWED`` with the
reason. The key is (file, function, handler index in that function), so a new
silent handler in an already-allowlisted function still fails, and an entry that
no longer matches a silent handler fails the test.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCAN_DIRS = ("src", "hybrid_code_rag_mcp")

_BROAD = {"Exception", "BaseException"}
_LOG_HELPERS = {
    "log",
    "log_raw",
    "log_warn",
    "log_error",
    "log_debug",
    "log_unreadable",
    "_log",
    "_log_raw",
    "_log_warn",
    "_log_error",
    "_log_debug",
}

# (path relative to the repo root, dotted function path, 0-based index of the
# broad handler in that function) -> reason
ALLOWED = {
    ("src/shared/log.py", "_safe_write", 0): "the logger cannot log its own failure",
    ("src/shared/log.py", "_safe_write", 1): "the logger cannot log its own failure",
    ("src/shared/log.py", "_safe_flush", 0): "the logger cannot log its own failure",
    ("src/shared/log.py", "_emit", 0): "the logger cannot log its own failure (falls back to a safe write)",
    ("src/shared/log.py", "log_debug", 0): "the logger cannot log its own failure",
    ("hybrid_code_rag_mcp/_log.py", "_emit", 0): "the logger cannot log its own failure",
    (
        "src/index_rag.py",
        "_perform_refresh_qdrant_impl._parser_thread_fn",
        0,
    ): "parser thread: the exception is stored in _parser_error and re-raised by the main thread",
    (
        "src/shared/index_meta.py",
        "verify_provenance",
        0,
    ): "the failure is appended to check.errors and reported to the caller",
    (
        "src/shared/index_meta.py",
        "IndexStateCache._read_series",
        0,
    ): "every path re-raises or returns a retry; the caller surfaces the error",
    (
        "src/shared/upsert_batching.py",
        "upsert_in_batches._send",
        0,
    ): "too-large batches are split and retried; a single point or a non-size error is re-raised",
}


def _is_broad_type(node: ast.AST | None) -> bool:
    if node is None:
        return True
    if isinstance(node, ast.Name):
        return node.id in _BROAD
    if isinstance(node, ast.Attribute):
        return node.attr in _BROAD
    return False


def _is_broad(handler: ast.ExceptHandler) -> bool:
    t = handler.type
    if t is None:
        return True
    elems = t.elts if isinstance(t, ast.Tuple) else [t]
    return any(_is_broad_type(e) for e in elems)


def _const_bool(node: ast.AST) -> bool | None:
    """True/False when the test is a constant, else None."""
    if isinstance(node, ast.Constant):
        if isinstance(node.value, bool):
            return node.value
        if node.value in (0, 1):
            return bool(node.value)
        if node.value in ("", b"", None):
            return False
        return None
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        inner = _const_bool(node.operand)
        return None if inner is None else (not inner)
    if isinstance(node, ast.Name) and node.id in {"True", "False", "None"}:
        return {"True": True, "False": False, "None": False}[node.id]
    return None


def _is_sys_stderr(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and node.attr == "stderr"
        and isinstance(node.value, ast.Name)
        and node.value.id == "sys"
    )


def _is_log_call(node: ast.Call) -> bool:
    f = node.func
    if isinstance(f, ast.Name):
        return f.id in _LOG_HELPERS
    if isinstance(f, ast.Attribute):
        # shared.log.log_warn(...) or _log.log_debug(...)
        return f.attr in _LOG_HELPERS
    return False


def _is_stderr_print(node: ast.Call) -> bool:
    f = node.func
    if not (isinstance(f, ast.Name) and f.id == "print"):
        return False
    for kw in node.keywords:
        if kw.arg == "file" and kw.value is not None and _is_sys_stderr(kw.value):
            return True
    return False


def _call_is_recognised(node: ast.AST) -> bool:
    return isinstance(node, ast.Call) and (_is_log_call(node) or _is_stderr_print(node))


class _SkipNested(ast.NodeVisitor):
    """Walk a handler, skipping nested defs, lambdas and classes."""

    def __init__(self) -> None:
        self.calls: list[ast.Call] = []
        self.raises: list[ast.Raise] = []

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        return

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        return

    def visit_Lambda(self, node: ast.Lambda) -> None:
        return

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        return

    def visit_If(self, node: ast.If) -> None:
        flag = _const_bool(node.test)
        if flag is True:
            for stmt in node.body:
                self.visit(stmt)
        elif flag is False:
            for stmt in node.orelse:
                self.visit(stmt)
        else:
            self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        self.calls.append(node)
        self.generic_visit(node)

    def visit_Raise(self, node: ast.Raise) -> None:
        self.raises.append(node)
        self.generic_visit(node)


def _has_recognised_log(body: list[ast.stmt]) -> bool:
    v = _SkipNested()
    for stmt in body:
        v.visit(stmt)
    return any(_call_is_recognised(c) for c in v.calls)


def _all_paths_surface(stmts: list[ast.stmt]) -> bool:
    """True when every path through *stmts* logs or raises (no implicit fall-through)."""
    for stmt in stmts:
        if isinstance(stmt, ast.Raise):
            return True
        if isinstance(stmt, ast.Expr) and _call_is_recognised(stmt.value):
            return True
        if isinstance(stmt, ast.If):
            flag = _const_bool(stmt.test)
            if flag is True:
                if _all_paths_surface(stmt.body):
                    return True
                continue
            if flag is False:
                if _all_paths_surface(stmt.orelse):
                    return True
                continue
            if _all_paths_surface(stmt.body) and _all_paths_surface(stmt.orelse):
                return True
            continue
        if isinstance(stmt, ast.Try):
            # The try surfaces only if the body and every handler (and else) do.
            # A bare finally does not count as surfacing the error.
            parts = [stmt.body]
            parts.extend(h.body for h in stmt.handlers)
            if stmt.orelse:
                parts.append(stmt.orelse)
            if parts and all(_all_paths_surface(p) for p in parts):
                return True
            continue
        if isinstance(stmt, ast.With):
            if _all_paths_surface(stmt.body):
                return True
            continue
    return False


def _surfaces_error(handler: ast.ExceptHandler) -> bool:
    if _has_recognised_log(handler.body):
        return True
    return _all_paths_surface(handler.body)


def _is_broad_suppress(item: ast.withitem) -> bool:
    ctx = item.context_expr
    if not isinstance(ctx, ast.Call):
        return False
    f = ctx.func
    name = None
    if isinstance(f, ast.Name):
        name = f.id
    elif isinstance(f, ast.Attribute):
        name = f.attr
    if name != "suppress":
        return False
    for arg in ctx.args:
        elems = arg.elts if isinstance(arg, ast.Tuple) else [arg]
        if any(_is_broad_type(e) for e in elems):
            return True
    return False


class _Visitor(ast.NodeVisitor):
    def __init__(self) -> None:
        self.stack: list[str] = []
        # (scope, lineno, index_in_function) — index filled in after the visit
        self.found: list[tuple[str, int]] = []
        self._broad_counts: dict[str, int] = {}
        self.indexed: list[tuple[str, int, int]] = []

    def _scope(self) -> str:
        return ".".join(self.stack) or "<module>"

    def _scoped(self, node) -> None:
        self.stack.append(node.name)
        self.generic_visit(node)
        self.stack.pop()

    visit_FunctionDef = _scoped
    visit_AsyncFunctionDef = _scoped

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        # Classes *do* add to the dotted path: methods are listed as "Class.method".
        self.stack.append(node.name)
        self.generic_visit(node)
        self.stack.pop()

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
        if _is_broad(node) and not _surfaces_error(node):
            self.found.append((self._scope(), node.lineno))
        self.generic_visit(node)

    def visit_With(self, node: ast.With) -> None:
        if any(_is_broad_suppress(item) for item in node.items) and not (
            _has_recognised_log(node.body) or _all_paths_surface(node.body)
        ):
            self.found.append((self._scope(), node.lineno))
        self.generic_visit(node)

    def visit_AsyncWith(self, node: ast.AsyncWith) -> None:
        self.visit_With(node)  # type: ignore[arg-type]


def _with_indices(found: list[tuple[str, int]]) -> list[tuple[str, int, int]]:
    counts: dict[str, int] = {}
    out = []
    for scope, line in found:
        idx = counts.get(scope, 0)
        counts[scope] = idx + 1
        out.append((scope, line, idx))
    return out


def _visit(tree: ast.AST) -> list[tuple[str, int, int]]:
    v = _Visitor()
    v.visit(tree)
    return _with_indices(v.found)


def _silent_handlers() -> list[tuple[str, str, int, int]]:
    out = []
    for d in SCAN_DIRS:
        for path in sorted((ROOT / d).rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            rel = path.relative_to(ROOT).as_posix()
            tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=rel)
            out.extend((rel, scope, idx, line) for scope, line, idx in _visit(tree))
    return out


def test_broad_except_handlers_log_or_raise():
    silent = [
        (rel, scope, idx, line)
        for rel, scope, idx, line in _silent_handlers()
        if (rel, scope, idx) not in ALLOWED
    ]
    assert not silent, (
        "except Exception / bare except without a log call or raise (add log_warn, or "
        "log_debug(..., exc_info=True) for a probe or hot path; see AGENTS.md):\n"
        + "\n".join(f"  {rel}:{line} in {scope} [handler {idx}]" for rel, scope, idx, line in silent)
    )


def test_allowlist_has_no_stale_entries():
    seen = {(rel, scope, idx) for rel, scope, idx, _ in _silent_handlers()}
    stale = sorted(set(ALLOWED) - seen)
    assert not stale, f"ALLOWED entries that match no silent handler any more: {stale}"


def _count(src: str) -> int:
    return len(_visit(ast.parse(src)))


def _scopes(src: str) -> list[tuple[str, int]]:
    return [(scope, idx) for scope, _line, idx in _visit(ast.parse(src))]


def test_checker_flags_a_silent_handler_and_accepts_a_logging_one():
    silent = "def f():\n    try:\n        g()\n    except Exception:\n        pass\n"
    logged = "def f():\n    try:\n        g()\n    except Exception as e:\n        log_warn(str(e))\n"
    reraised = "def f():\n    try:\n        g()\n    except BaseException:\n        cleanup()\n        raise\n"
    narrow = "def f():\n    try:\n        g()\n    except OSError:\n        pass\n"
    bare = "def f():\n    try:\n        g()\n    except:\n        pass\n"
    assert _count(silent) == 1
    assert _count(bare) == 1
    assert _count(logged) == 0
    assert _count(reraised) == 0
    assert _count(narrow) == 0


def test_log_in_nested_def_or_lambda_or_class_does_not_count():
    nested_def = (
        "def f():\n"
        "    try:\n"
        "        g()\n"
        "    except Exception:\n"
        "        def inner():\n"
        "            log_warn('x')\n"
        "        pass\n"
    )
    nested_lambda = (
        "def f():\n"
        "    try:\n"
        "        g()\n"
        "    except Exception:\n"
        "        _ = lambda: log_warn('x')\n"
    )
    nested_class = (
        "def f():\n"
        "    try:\n"
        "        g()\n"
        "    except Exception:\n"
        "        class H:\n"
        "            def m(self):\n"
        "                log_warn('x')\n"
    )
    assert _count(nested_def) == 1
    assert _count(nested_lambda) == 1
    assert _count(nested_class) == 1


def test_constant_false_log_does_not_count_runtime_if_does():
    if_false = (
        "def f():\n"
        "    try:\n"
        "        g()\n"
        "    except Exception:\n"
        "        if False:\n"
        "            log_warn('x')\n"
    )
    if_zero = (
        "def f():\n"
        "    try:\n"
        "        g()\n"
        "    except Exception:\n"
        "        if 0:\n"
        "            log_warn('x')\n"
    )
    if_not_true = (
        "def f():\n"
        "    try:\n"
        "        g()\n"
        "    except Exception:\n"
        "        if not True:\n"
        "            log_warn('x')\n"
    )
    if_true = (
        "def f():\n"
        "    try:\n"
        "        g()\n"
        "    except Exception:\n"
        "        if True:\n"
        "            log_warn('x')\n"
    )
    runtime_if = (
        "def f():\n"
        "    try:\n"
        "        g()\n"
        "    except Exception as e:\n"
        "        if e:\n"
        "            log_warn('x')\n"
    )
    in_try = (
        "def f():\n"
        "    try:\n"
        "        g()\n"
        "    except Exception:\n"
        "        try:\n"
        "            log_debug('x')\n"
        "        except OSError:\n"
        "            pass\n"
    )
    assert _count(if_false) == 1
    assert _count(if_zero) == 1
    assert _count(if_not_true) == 1
    assert _count(if_true) == 0
    assert _count(runtime_if) == 0
    assert _count(in_try) == 0


def test_lookalike_calls_do_not_count_as_logging():
    src = (
        "def f():\n"
        "    try:\n"
        "        g()\n"
        "    except Exception:\n"
        "        login()\n"
        "        logical(1)\n"
        "        client.info()\n"
        "        parser.error('x')\n"
        "        x.warn()\n"
        "        print('to stdout')\n"
    )
    assert _count(src) == 1


def test_print_to_sys_stderr_counts_other_print_does_not():
    ok = (
        "def f():\n"
        "    try:\n"
        "        g()\n"
        "    except Exception as e:\n"
        "        print(e, file=sys.stderr)\n"
    )
    other = (
        "def f():\n"
        "    try:\n"
        "        g()\n"
        "    except Exception as e:\n"
        "        print(e, file=_stream)\n"
    )
    assert _count(ok) == 0
    assert _count(other) == 1


def test_conditional_raise_counts_only_when_every_path_surfaces():
    one_sided = (
        "def f():\n"
        "    try:\n"
        "        g()\n"
        "    except Exception as e:\n"
        "        if isinstance(e, KeyError):\n"
        "            raise\n"
    )
    both = (
        "def f():\n"
        "    try:\n"
        "        g()\n"
        "    except Exception as e:\n"
        "        if isinstance(e, KeyError):\n"
        "            raise\n"
        "        else:\n"
        "            log_warn(str(e))\n"
    )
    raise_then_unrelated = (
        "def f():\n"
        "    try:\n"
        "        g()\n"
        "    except Exception as e:\n"
        "        if isinstance(e, KeyError):\n"
        "            raise\n"
        "        log_warn(str(e))\n"
    )
    assert _count(one_sided) == 1
    assert _count(both) == 0
    assert _count(raise_then_unrelated) == 0


def test_builtins_exception_and_contextlib_suppress_are_detected():
    builtins_exc = (
        "def f():\n"
        "    try:\n"
        "        g()\n"
        "    except builtins.Exception:\n"
        "        pass\n"
    )
    suppress_broad = (
        "def f():\n"
        "    with contextlib.suppress(Exception):\n"
        "        g()\n"
    )
    suppress_narrow = (
        "def f():\n"
        "    with contextlib.suppress(OSError):\n"
        "        g()\n"
    )
    assert _count(builtins_exc) == 1
    assert _count(suppress_broad) == 1
    assert _count(suppress_narrow) == 0


def test_allowlist_is_per_handler_not_per_function():
    src = (
        "def f():\n"
        "    try:\n"
        "        g()\n"
        "    except Exception:\n"
        "        pass\n"
        "    try:\n"
        "        g()\n"
        "    except Exception:\n"
        "        pass\n"
    )
    assert _scopes(src) == [("f", 0), ("f", 1)]


@pytest.mark.parametrize("key", sorted(ALLOWED))
def test_allowlist_entries_have_a_reason(key):
    assert ALLOWED[key].strip()
