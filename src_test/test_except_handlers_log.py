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

In the critical modules listed in ``FAIL_OPEN_FILES``, a broad handler that does
not raise on every path is fail-open; each matching handler must be listed in
``FAIL_OPEN_ALLOWED`` with a reviewed one-line justification.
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
    (
        "src/shared/qdrant_errors.py",
        "_grpc_details_or_message",
        0,
    ): "if details() raises the error is not a missing collection; the caller reports the original exception",
    (
        "src/shared/qdrant_errors.py",
        "_is_grpc_not_found",
        0,
    ): "if code() raises the status is not NOT_FOUND, so returning False is correct; the caller reports the original exception",
    (
        "src/shared/qdrant_errors.py",
        "_is_grpc_not_found",
        1,
    ): "if code() raises the status is not NOT_FOUND, so returning False is correct; the caller reports the original exception",
}

# Critical modules where a broad handler with a path that does not raise is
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
    (
        "src/index_rag.py",
        "run_branch_overlay_indexing",
        0,
    ): "a failed diff skips this overlay; no points are deleted and no success signature is stored; later overlays still run",
    (
        "src/index_rag.py",
        "run_branch_overlay_indexing",
        1,
    ): "a failed git read leaves no temp dir, so unread files are not deleted and no success signature is stored",
    (
        "src/index_rag.py",
        "run_branch_overlay_indexing",
        2,
    ): "the hash-failed file is not deleted and the success signature is not stored; the next run retries",
    (
        "src/index_rag.py",
        "run_branch_overlay_indexing",
        3,
    ): "a failed count forces a full re-index; the overlay is not marked up to date",
    (
        "src/index_rag.py",
        "run_branch_overlay_indexing",
        4,
    ): "failed deletes keep the manifest entries and no success signature is stored; the next run retries",
    (
        "src/index_rag.py",
        "_cleanup_stale_branches",
        0,
    ): "the delete failure continues before the unlink, so the corrupt manifest is kept and retried",
    (
        "src/index_rag.py",
        "_cleanup_stale_branches",
        1,
    ): "the delete failure continues before the unlink, so the removed-overlay manifest is kept and retried",
    (
        "src/index_rag.py",
        "ensure_file_path_payload_index",
        0,
    ): "the optional file_path payload index is skipped; only filtering speed suffers, no point is deleted",
    (
        "src/index_rag.py",
        "_publish_index_state",
        0,
    ): "publishing the index-state document is skipped; no point is deleted and no re-index is skipped",
    (
        "src/index_rag.py",
        "_update_source_snapshots",
        0,
    ): "optional source_snapshots bookkeeping is skipped; the manifest files stay, so nothing is deleted",
    (
        "src/index_rag.py",
        "ensure_branch_payload_index",
        0,
    ): "the optional branch payload index is skipped; filtering degrades but no point or manifest changes",
    (
        "src/index_rag.py",
        "_write_new_collection_provenance",
        0,
    ): "the degraded legacy sentinel (backend family and dim) replaces full provenance, so no false model is claimed",
    (
        "src/index_rag.py",
        "ensure_symbol_payload_index",
        0,
    ): "the symbol-lookup payload index is skipped; the lookup falls back to a scan, no point is deleted",
    (
        "src/index_rag.py",
        "_stamp_overlay_manifest",
        0,
    ): "only the optional indexed_at timestamp is skipped; the overlay signature is already stamped, so no re-index is skipped",
    (
        "src/index_rag.py",
        "_upsert_and_record",
        0,
    ): "the failed file is counted as errored by the caller, no manifest entry is written, and the journal entry stays unresolved for the next run",
    (
        "src/index_rag.py",
        "perform_refresh_qdrant",
        0,
    ): "a failed post-failure manifest save is logged, but the original exception is re-raised, so the run is still reported as failed",
    (
        "src/index_rag.py",
        "_perform_refresh_qdrant_impl",
        0,
    ): "unreachable Qdrant returns reached_end=False, so the caller reports the run as failed and the manifest is untouched",
    (
        "src/index_rag.py",
        "_perform_refresh_qdrant_impl",
        1,
    ): "the failed delete chunk counts every file as errored and manifest entries are removed only after a successful delete, so the next run retries",
    (
        "src/index_rag.py",
        "_perform_refresh_qdrant_impl",
        2,
    ): "deferring HNSW is an optimisation only; on failure the threshold stays at default and upserts run in normal mode",
    (
        "src/index_rag.py",
        "_perform_refresh_qdrant_impl._do_background_upsert",
        0,
    ): "the bulk upsert failure marks every file of the batch as errored and no manifest entry is written, leaving the journal unresolved for the next run",
    (
        "src/index_rag.py",
        "_perform_refresh_qdrant_impl._parser_thread_fn",
        0,
    ): "the parser thread stores the exception in _parser_error and the main thread re-raises it, inside the loop and after it",
    (
        "src/index_rag.py",
        "_perform_refresh_qdrant_impl",
        3,
    ): "the failed delete skips the file and counts it as errored, so its old manifest entry and points stay and the next refresh retries",
    (
        "src/index_rag.py",
        "_perform_refresh_qdrant_impl",
        4,
    ): "the manifest is saved right after, so a failed threshold restore only leaves the HNSW graph unbuilt",
    (
        "src/index_rag.py",
        "_perform_refresh_qdrant_impl",
        5,
    ): "the histogram file is reporting only; the manifest and the upserts are already committed",
    (
        "src/index_rag.py",
        "_print_refresh_summary",
        0,
    ): "the summary falls back to placeholder collection stats; no point or manifest entry depends on them",
    (
        "src/index_rag.py",
        "run_calculate_histogram",
        0,
    ): "a chunking failure is counted and only the histogram loses that file; the manifest is untouched",
    (
        "src/index_rag.py",
        "run_calculate_histogram",
        1,
    ): "the overlay histogram is statistics only and a failed read is logged with its traceback",
    (
        "src/index_rag.py",
        "clear_collection_and_local_files",
        0,
    ): "only a missing collection is ignored; any other delete error is re-raised before local files are removed",
    (
        "src/index_rag.py",
        "<module>",
        0,
    ): "GPU auto-detection keeps the configured device instead of guessing; only the perf-stats collector is affected",
    (
        "src/index_rag.py",
        "<module>",
        1,
    ): "GPU auto-detection keeps the configured device instead of guessing; only the perf-stats collector is affected",
    (
        "src/rag_mcp.py",
        "main._index_state_tool",
        0,
    ): "the failure is returned to the caller as an error report with the exception text, not as an empty result",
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


class _ScopeVisitor(ast.NodeVisitor):
    """Base for the AST visitors: tracks the dotted scope stack.

    Function and class definitions push their name, so a handler inside a
    method of a class is reported as ``"Class.method"`` (``"<module>"`` at
    top level).
    """

    def __init__(self) -> None:
        self.stack: list[str] = []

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


class _Visitor(_ScopeVisitor):
    def __init__(self) -> None:
        super().__init__()
        # (scope, lineno, index_in_function) — index filled in after the visit
        self.found: list[tuple[str, int]] = []
        self._broad_counts: dict[str, int] = {}
        self.indexed: list[tuple[str, int, int]] = []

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
# FAIL_OPEN_ALLOWED: broad handlers that may not raise on every path
# ────────────────────────────────────────────────


def _contains_transfer(node: ast.AST | list[ast.AST]) -> bool:
    """True when *node* (or any statement of a list) has a ``return`` /
    ``break`` / ``continue`` in its subtree. Nested ``def`` / ``lambda`` /
    ``class`` bodies are skipped: they transfer in another scope."""
    if isinstance(node, list):
        return any(_contains_transfer(child) for child in node)
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
        return False
    if isinstance(node, (ast.Return, ast.Break, ast.Continue)):
        return True
    return any(_contains_transfer(child) for child in ast.iter_child_nodes(node))


def _try_always_raises(stmt: ast.Try, after: list[ast.stmt]) -> bool:
    """Always-raising analysis for a ``try`` statement followed by *after*."""
    if _contains_transfer(stmt.finalbody):
        return False  # finally cancels the raise
    if _always_raises(stmt.finalbody):
        return True
    if (
        _contains_transfer(stmt.body)
        or any(_contains_transfer(h.body) for h in stmt.handlers)
        or _contains_transfer(stmt.orelse)
    ):
        return False
    # A handler that falls through continues with the statements after the try.
    handlers_raise = all(_always_raises(h.body) or _always_raises(after) for h in stmt.handlers)
    if _always_raises(stmt.body):
        return handlers_raise  # the else never runs; handlers still count
    return _always_raises(stmt.orelse + after) and handlers_raise


def _always_raises(stmts: list[ast.stmt]) -> bool:
    """True only when every path through *stmts* ends in an explicit ``raise``.

    Coverage contract:
    - Only an explicit ``raise`` statement counts as raising: function calls
      (including ``sys.exit()``) and ``assert`` do not count, so a handler that
      only calls or asserts is fail-open.
    - ``raise`` ends the path as raising; ``return`` (of any value), ``break``
      and ``continue`` end it as not raising.
    - ``pass``, assignments, expression calls, imports, nested ``def`` /
      ``class`` and ``match`` do not end the path; scanning continues over the
      following statements.
    - ``if`` without ``else`` is always-raising only when its body plus the
      statements after it, and the statements after it, all always-raise; with
      ``else`` only when both branches plus the statements after them all
      always-raise.
    - ``with`` / ``async with`` count only when the body plus the statements
      after it always-raise.
    - ``for`` / ``while`` / ``async for`` never prove a raise by themselves
      (zero iterations fall through): a loop whose body or ``else`` contains no
      return/break/continue is judged by the statements after it, so a loop as
      the last statement is fail-open even when its body is only ``raise``.
      Transfers inside a nested ``def`` / ``lambda`` / ``class`` do not count.
    - ``try`` counts only when the finally (if any) has no return/break/
      continue and either always-raises itself or does not cancel: then a
      transfer in the body, a handler or the else is fail-open, the success
      path (else plus the statements after) must always-raise when the body
      does not, and every handler must either always-raise or fall through to
      statements that always-raise. If the body always-raises, the else does
      not run and the handlers still count.

    Known gaps:
    - A ``match`` statement is scanned like an ordinary statement, so a match
      whose cases return, followed by a raise, is not flagged.
    - ``with contextlib.suppress(...): raise`` counts as raising, because a
      ``with`` is judged only by its body.
    - ``except*`` is ``ast.TryStar``, not a subclass of ``ast.Try``, so it is
      not analyzed as a try.
    """
    for i, stmt in enumerate(stmts):
        after = stmts[i + 1:]
        if isinstance(stmt, ast.Raise):
            return True
        if isinstance(stmt, (ast.Return, ast.Break, ast.Continue)):
            return False
        if isinstance(stmt, ast.If):
            branches = _always_raises(stmt.body + after)
            other = _always_raises(stmt.orelse + after) if stmt.orelse else _always_raises(after)
            return branches and other
        if isinstance(stmt, (ast.With, ast.AsyncWith)):
            return _always_raises(stmt.body + after)
        if isinstance(stmt, ast.Try):
            return _try_always_raises(stmt, after)
        if isinstance(stmt, (ast.For, ast.AsyncFor, ast.While)):
            if _contains_transfer(stmt.body) or _contains_transfer(stmt.orelse):
                return False
            return _always_raises(after)
        # Match, assignments, calls, pass, imports and anything else do not
        # raise; keep scanning. A block that reaches its end without a raise
        # falls through (fail-open).
    return False


def _is_fail_open(handler: ast.ExceptHandler) -> bool:
    """True when some path through the handler's body does not raise.

    A broad handler is fail-open unless every path ends in an explicit
    ``raise``; a logging call before the last statement does not change the
    result.
    """
    return not _always_raises(handler.body)


class _FailOpenVisitor(_ScopeVisitor):
    def __init__(self) -> None:
        super().__init__()
        # (scope, lineno) — index filled in after the visit, like _Visitor
        self.found: list[tuple[str, int]] = []

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
        if _is_broad(node) and _is_fail_open(node):
            self.found.append((self._scope(), node.lineno))
        self.generic_visit(node)


def _fail_open_matches(source: str) -> list[tuple[str, int, int]]:
    """(scope, lineno, index) for every broad ``except`` with a path that does
    not raise.

    The index is the 0-based position among the matching fail-open handlers of
    the same scope — the same scheme the ``ALLOWED`` keys use.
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
    # Must match: every return shape — any returned value continues instead of raising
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
    # Must match: returns of any value (the path continues with a value)
    pytest.param(
        "def f():\n    try:\n        g()\n    except Exception:\n        return 'error'\n",
        [("f", 0)],
        id="return-non-empty-string",
    ),
    pytest.param(
        "def f():\n    try:\n        g()\n    except Exception:\n        return [0]\n",
        [("f", 0)],
        id="return-non-empty-list",
    ),
    pytest.param(
        "def f():\n    try:\n        g()\n    except Exception:\n        return {'ok': True}\n",
        [("f", 0)],
        id="return-non-empty-dict",
    ),
    pytest.param(
        "def f():\n    try:\n        g()\n    except Exception:\n        return 1\n",
        [("f", 0)],
        id="return-non-zero-int",
    ),
    pytest.param(
        "def f():\n    try:\n        g()\n    except Exception:\n        result = None\n        return result\n",
        [("f", 0)],
        id="return-name-not-literal",
    ),
    pytest.param(
        "def f():\n    try:\n        g()\n    except Exception:\n        return (False, 0)\n",
        [("f", 0)],
        id="return-constant-tuple",
    ),
    pytest.param(
        "def f():\n    try:\n        g()\n    except Exception:\n        return {'reached_end': False, 'errors': 0}\n",
        [("f", 0)],
        id="return-constant-dict",
    ),
    pytest.param(
        "def f():\n    try:\n        g()\n    except Exception:\n        return 0.0\n",
        [("f", 0)],
        id="return-zero-float",
    ),
    pytest.param(
        "def f():\n    try:\n        g()\n    except Exception:\n        return b''\n",
        [("f", 0)],
        id="return-empty-bytes",
    ),
    pytest.param(
        "def f():\n    try:\n        g()\n    except Exception:\n        return list()\n",
        [("f", 0)],
        id="return-list-call",
    ),
    pytest.param(
        "def f():\n    try:\n        g()\n    except Exception:\n        return dict()\n",
        [("f", 0)],
        id="return-dict-call",
    ),
    pytest.param(
        "def f():\n    try:\n        g()\n    except Exception:\n        return frozenset()\n",
        [("f", 0)],
        id="return-frozenset-call",
    ),
    pytest.param(
        "def get_config():\n    try:\n        load()\n    except Exception:\n        return base_config\n",
        [("get_config", 0)],
        id="return-name-in-get-config",
    ),
    # Must match: other paths that do not raise
    pytest.param(
        "def f():\n    try:\n        g()\n    except Exception:\n        continue\n",
        [("f", 0)],
        id="continue-last-statement",
    ),
    pytest.param(
        "def f():\n    try:\n        g()\n    except Exception:\n        break\n",
        [("f", 0)],
        id="break-last-statement",
    ),
    pytest.param(
        "def f():\n    try:\n        g()\n    except Exception:\n        pass\n",
        [("f", 0)],
        id="pass-last-statement",
    ),
    pytest.param(
        "def f():\n    try:\n        g()\n    except Exception:\n        log_warn('x')\n",
        [("f", 0)],
        id="log-then-fall-through",
    ),
    pytest.param(
        "def f():\n    try:\n        g()\n    except Exception:\n        if cond:\n            raise\n",
        [("f", 0)],
        id="if-without-else-raising",
    ),
    pytest.param(
        "def f():\n    try:\n        g()\n    except Exception:\n        if cond:\n            return None\n        else:\n            raise\n",
        [("f", 0)],
        id="if-else-return-and-raise",
    ),
    pytest.param(
        "def f():\n    try:\n        g()\n    except Exception:\n        if cond:\n            return None\n        log_warn('x')\n",
        [("f", 0)],
        id="last-statement-is-if",
    ),
    pytest.param(
        "def f():\n    try:\n        g()\n    except Exception:\n        for item in items:\n            raise\n",
        [("f", 0)],
        id="for-only-raise",
    ),
    pytest.param(
        "def f():\n    try:\n        g()\n    except Exception:\n        with open(path):\n            pass\n",
        [("f", 0)],
        id="with-falls-through",
    ),
    pytest.param(
        "def f():\n"
        "    try:\n"
        "        g()\n"
        "    except Exception:\n"
        "        try:\n"
        "            raise\n"
        "        finally:\n"
        "            return 0\n",
        [("f", 0)],
        id="finally-return-cancels-raise",
    ),
    # Must NOT match: narrow types, and handlers whose every path raises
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
        "def f():\n    try:\n        g()\n    except Exception:\n        log_warn('x')\n        raise\n",
        [],
        id="log-then-raise",
    ),
    pytest.param(
        "def f():\n    try:\n        g()\n    except Exception:\n        if cond:\n            raise\n        else:\n            raise\n",
        [],
        id="if-else-both-raise",
    ),
    pytest.param(
        "def f():\n    try:\n        g()\n    except Exception:\n        pass\n        raise\n",
        [],
        id="pass-then-raise",
    ),
    pytest.param(
        "def f():\n    try:\n        g()\n    except Exception:\n        with open(path):\n            raise\n",
        [],
        id="with-only-raise",
    ),
    pytest.param(
        "def f():\n    try:\n        g()\n    except Exception:\n        if cond:\n            log_warn('x')\n        raise\n",
        [],
        id="if-log-then-raise",
    ),
    pytest.param(
        "def f():\n    try:\n        g()\n    except Exception:\n        with c:\n            log_warn('x')\n        raise\n",
        [],
        id="with-log-then-raise",
    ),
    pytest.param(
        "def f():\n    try:\n        g()\n    except Exception:\n        for x in xs:\n            log_warn(x)\n        raise\n",
        [],
        id="for-log-then-raise",
    ),
    pytest.param(
        "def f():\n"
        "    try:\n"
        "        g()\n"
        "    except Exception:\n"
        "        try:\n"
        "            h()\n"
        "        except Exception:\n"
        "            log_warn('x')\n"
        "        raise\n",
        [("f", 0)],
        id="inner-handler-logs-outer-raises",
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
        "broad except handlers in the critical modules with a path that does "
        "not raise (add a reviewed one-line justification to "
        "FAIL_OPEN_ALLOWED):\n"
        + "\n".join(f"  {rel} in {scope} [handler {idx}]" for rel, scope, idx in unlisted)
    )


def test_fail_open_allowlist_has_no_stale_entries():
    seen = set(_fail_open_on_disk())
    stale = sorted(set(FAIL_OPEN_ALLOWED) - seen)
    assert not stale, f"FAIL_OPEN_ALLOWED entries that match no handler any more: {stale}"


@pytest.mark.parametrize("key", sorted(FAIL_OPEN_ALLOWED))
def test_fail_open_allowlist_entries_have_a_reason(key):
    assert FAIL_OPEN_ALLOWED[key].strip()


def test_fail_open_allowlist_never_covers_get_config():
    """get_config is not allowlisted, and returning the base config is fail-open."""
    covering = [
        key
        for key in FAIL_OPEN_ALLOWED
        if key[1] == "get_config" or key[1].endswith(".get_config")
    ]
    assert not covering, f"FAIL_OPEN_ALLOWED must not cover get_config: {sorted(covering)}"

    source = (
        "def get_config():\n"
        "    try:\n"
        "        load()\n"
        "    except Exception:\n"
        "        return base_config\n"
    )
    assert _fail_open_scopes(source) == [("get_config", 0)]
