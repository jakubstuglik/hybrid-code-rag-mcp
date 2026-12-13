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

# Critical modules where a broad handler that ends in an empty/falsy return is
# fail-open by default: every matching handler must be listed in
# FAIL_OPEN_ALLOWED with a reviewed one-line justification.
FAIL_OPEN_FILES = (
    "src/config_loader.py",
    "src/index_rag.py",
    "src/rag_mcp.py",
)

# Same key scheme as ALLOWED (path relative to the repo root, dotted function
# path, 0-based index among the matching fail-open handlers in that function)
# -> one-line justification of the current behavior.
FAIL_OPEN_ALLOWED = {
    (
        "src/index_rag.py",
        "get_current_file_states._state_for_file",
        0,
    ): "the unreadable file is skipped by the caller (debug log kept)",
    (
        "src/index_rag.py",
        "_purge_corrupt_overlay_manifest",
        0,
    ): "a failed purge keeps the manifest; the overlay is skipped this run and the next run retries",
    (
        "src/index_rag.py",
        "_overlay_unchanged_since_last_run",
        0,
    ): "a failed count is treated as 'not indexed', so the overlay is re-embedded (safe direction)",
    (
        "src/index_rag.py",
        "_main_branch_labels",
        0,
    ): "fail-closed sentinel: None makes every caller refuse deletion and keep every manifest",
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


# ────────────────────────────────────────────────
# FAIL_OPEN_ALLOWED: broad handlers that return an empty/falsy value
# ────────────────────────────────────────────────


def _is_falsy_literal(node: ast.AST) -> bool:
    """True for the literals None, False, "", 0, [], {}, (), set(), tuple()."""
    if isinstance(node, ast.Constant):
        value = node.value
        if value is None:
            return True
        if isinstance(value, bool):
            return not value
        if isinstance(value, int):
            return value == 0
        return isinstance(value, str) and value == ""
    if isinstance(node, (ast.List, ast.Tuple)):
        return not node.elts
    if isinstance(node, ast.Dict):
        return not node.keys
    if isinstance(node, ast.Call) and not node.args and not node.keywords:
        func = node.func
        name = None
        if isinstance(func, ast.Name):
            name = func.id
        elif isinstance(func, ast.Attribute):
            name = func.attr
        return name in {"set", "tuple"}
    return False


def _ends_with_falsy_return(handler: ast.ExceptHandler) -> bool:
    """True when the handler's LAST statement is a falsy return or a bare ``return``."""
    if not handler.body:
        return False
    last = handler.body[-1]
    if not isinstance(last, ast.Return):
        return False
    if last.value is None:
        return True  # bare `return`
    return _is_falsy_literal(last.value)


class _FailOpenVisitor(ast.NodeVisitor):
    def __init__(self) -> None:
        self.stack: list[str] = []
        # (scope, lineno) — index filled in after the visit, like _Visitor
        self.found: list[tuple[str, int]] = []

    def _scope(self) -> str:
        return ".".join(self.stack) or "<module>"

    def _scoped(self, node) -> None:
        self.stack.append(node.name)
        self.generic_visit(node)
        self.stack.pop()

    visit_FunctionDef = _scoped
    visit_AsyncFunctionDef = _scoped

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        # Same dotted-path rule as _Visitor: classes add a path segment.
        self.stack.append(node.name)
        self.generic_visit(node)
        self.stack.pop()

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
        if _is_broad(node) and _ends_with_falsy_return(node):
            self.found.append((self._scope(), node.lineno))
        self.generic_visit(node)


def _fail_open_matches(source: str) -> list[tuple[str, int, int]]:
    """(scope, lineno, index) for every broad ``except`` whose body's LAST
    statement returns an empty/falsy literal (or a bare ``return``).

    The index is the 0-based position among the matching handlers of the same
    scope — the same scheme the ``ALLOWED`` keys use.
    """
    v = _FailOpenVisitor()
    v.visit(ast.parse(source))
    return _with_indices(v.found)


def _fail_open_on_disk() -> list[tuple[str, str, int]]:
    """(rel, scope, idx) for every fail-open handler in the critical modules."""
    out: list[tuple[str, str, int]] = []
    for rel in FAIL_OPEN_FILES:
        source = (ROOT / rel).read_text(encoding="utf-8-sig")
        out.extend((rel, scope, idx) for scope, _line, idx in _fail_open_matches(source))
    return out


def _fail_open_scopes(source: str) -> list[tuple[str, int]]:
    return [(scope, idx) for scope, _line, idx in _fail_open_matches(source)]


FAIL_OPEN_CASES = [
    # Must match: broad handler types
    pytest.param(
        "def f():\n    try:\n        g()\n    except Exception:\n        return None\n",
        [("f", 0)],
        id="exception-return-none",
    ),
    pytest.param(
        "def f():\n    try:\n        g()\n    except Exception:\n        log_warn('x')\n        return None\n",
        [("f", 0)],
        id="log-then-return-none",
    ),
    pytest.param(
        "def f():\n    try:\n        g()\n    except Exception:\n        return\n",
        [("f", 0)],
        id="exception-bare-return",
    ),
    pytest.param(
        "def f():\n    try:\n        g()\n    except:\n        return False\n",
        [("f", 0)],
        id="bare-except-return-false",
    ),
    pytest.param(
        "def f():\n    try:\n        g()\n    except BaseException:\n        return None\n",
        [("f", 0)],
        id="baseexception-return-none",
    ),
    pytest.param(
        "def f():\n    try:\n        g()\n    except (OSError, Exception):\n        return []\n",
        [("f", 0)],
        id="tuple-with-exception-return-empty-list",
    ),
    # Must match: every falsy literal shape
    pytest.param(
        "def f():\n    try:\n        g()\n    except Exception:\n        return False\n",
        [("f", 0)],
        id="return-false",
    ),
    pytest.param(
        "def f():\n    try:\n        g()\n    except Exception:\n        return ''\n",
        [("f", 0)],
        id="return-empty-string",
    ),
    pytest.param(
        "def f():\n    try:\n        g()\n    except Exception:\n        return 0\n",
        [("f", 0)],
        id="return-zero",
    ),
    pytest.param(
        "def f():\n    try:\n        g()\n    except Exception:\n        return []\n",
        [("f", 0)],
        id="return-empty-list",
    ),
    pytest.param(
        "def f():\n    try:\n        g()\n    except Exception:\n        return {}\n",
        [("f", 0)],
        id="return-empty-dict",
    ),
    pytest.param(
        "def f():\n    try:\n        g()\n    except Exception:\n        return set()\n",
        [("f", 0)],
        id="return-set",
    ),
    pytest.param(
        "def f():\n    try:\n        g()\n    except Exception:\n        return tuple()\n",
        [("f", 0)],
        id="return-tuple",
    ),
    # Must NOT match: narrow types, non-falsy returns, non-literal values,
    # and last-statement rules
    pytest.param(
        "def f():\n    try:\n        g()\n    except ValueError:\n        return None\n",
        [],
        id="narrow-type-return-none",
    ),
    pytest.param(
        "def f():\n    try:\n        g()\n    except (OSError, ValueError):\n        return None\n",
        [],
        id="tuple-without-exception-return-none",
    ),
    pytest.param(
        "def f():\n    try:\n        g()\n    except Exception:\n        raise RuntimeError('x')\n",
        [],
        id="exception-raise",
    ),
    pytest.param(
        "def f():\n    try:\n        g()\n    except Exception:\n        return 'error'\n",
        [],
        id="return-non-empty-string",
    ),
    pytest.param(
        "def f():\n    try:\n        g()\n    except Exception:\n        return [0]\n",
        [],
        id="return-non-empty-list",
    ),
    pytest.param(
        "def f():\n    try:\n        g()\n    except Exception:\n        return {'ok': True}\n",
        [],
        id="return-non-empty-dict",
    ),
    pytest.param(
        "def f():\n    try:\n        g()\n    except Exception:\n        return 1\n",
        [],
        id="return-non-zero-int",
    ),
    pytest.param(
        "def f():\n    try:\n        g()\n    except Exception:\n        result = None\n        return result\n",
        [],
        id="return-name-not-literal",
    ),
    pytest.param(
        "def f():\n    try:\n        g()\n    except Exception:\n        if cond:\n            return None\n        log_warn('x')\n",
        [],
        id="last-statement-is-if",
    ),
    # The index counts matching handlers of the same scope (ALLOWED scheme)
    pytest.param(
        "def f():\n"
        "    try:\n"
        "        g()\n"
        "    except Exception:\n"
        "        raise\n"
        "    try:\n"
        "        g()\n"
        "    except Exception:\n"
        "        return None\n",
        [("f", 0)],
        id="index-counts-matching-handlers-only",
    ),
]


@pytest.mark.parametrize(("source", "expected"), FAIL_OPEN_CASES)
def test_fail_open_detector_matches_required_shapes(source, expected):
    assert _fail_open_scopes(source) == expected


def test_fail_open_handlers_on_disk_are_allowlisted():
    unlisted = [key for key in _fail_open_on_disk() if key not in FAIL_OPEN_ALLOWED]
    assert not unlisted, (
        "broad except handlers in the critical modules whose last statement "
        "returns an empty/falsy value (add a reviewed one-line justification "
        "to FAIL_OPEN_ALLOWED):\n"
        + "\n".join(f"  {rel} in {scope} [handler {idx}]" for rel, scope, idx in unlisted)
    )


def test_fail_open_allowlist_has_no_stale_entries():
    seen = set(_fail_open_on_disk())
    stale = sorted(set(FAIL_OPEN_ALLOWED) - seen)
    assert not stale, f"FAIL_OPEN_ALLOWED entries that match no handler any more: {stale}"


def test_fail_open_allowlist_never_covers_get_config():
    for scope in FAIL_OPEN_ALLOWED:
        func = scope[1]
        assert func != "get_config" and not func.endswith(".get_config"), (
            f"{scope}: get_config must fail closed, so it may never be "
            "fail-open allowlisted"
        )


def test_fail_open_main_branch_labels_entry_states_the_sentinel():
    for key, reason in FAIL_OPEN_ALLOWED.items():
        if key[1] == "_main_branch_labels":
            assert "fail-closed" in reason and "refuse" in reason, (
                f"{key}: the justification must state that None is a "
                "fail-closed sentinel and every caller refuses deletion"
            )


@pytest.mark.parametrize("key", sorted(FAIL_OPEN_ALLOWED))
def test_fail_open_allowlist_entries_have_a_reason(key):
    assert FAIL_OPEN_ALLOWED[key].strip()
