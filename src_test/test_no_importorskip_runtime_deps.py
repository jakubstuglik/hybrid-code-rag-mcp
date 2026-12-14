# SPDX-License-Identifier: Apache-2.0
"""No ``pytest.importorskip`` may guard a runtime dependency.

A runtime dependency is a ``[project].dependencies`` entry in pyproject.toml.
``pytest.importorskip`` on such a package turns a missing install into a silent
skip and hides a broken CI install. This test AST-scans ``src_test/`` and
``tests/`` for ``importorskip`` calls whose module-name argument is a string
literal naming a runtime dependency (the top-level package before the first
dot) and fails with the file and line of every hit. The detector is a pure
function over source text plus the set of runtime import names, so the
self-test needs no filesystem access.

Deliberately not caught (known gaps): ``importorskip(variable)`` with a
non-literal module name, ``pytest.skip(allow_module_level=True)`` after a
``try/except ImportError``, and ``skipif(find_spec(...) is None)``.
"""

from __future__ import annotations

import ast
import re
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCAN_DIRS = ("src_test", "tests")

# Distribution names whose import name is not the generic '-' -> '_' form.
# Lookups are case-insensitive and treat '-' and '_' as the same character.
_IMPORT_EXCEPTIONS = {
    "pyyaml": "yaml",
    "qdrant-client": "qdrant_client",
}

# Distribution-name prefixes whose import name is the prefix itself: every
# llama-index-* distribution (llama-index-core, llama-index-vector-stores-qdrant,
# ...) provides the single ``llama_index`` import package.
_IMPORT_PREFIXES = {"llama_index_": "llama_index"}


def _norm(name: str) -> str:
    """Comparison key: lowercase, with '-' and '_' treated as the same."""
    return name.strip().lower().replace("-", "_")


def _dist_name(requirement: str) -> str:
    """Distribution name from a PEP 508 requirement string.

    Strips environment markers (``; ...``), extras (``[extra]``) and version
    specifiers; the result keeps its original case.
    """
    text = requirement.split(";", 1)[0]
    text = re.sub(r"\[[^\]]*\]", "", text)
    match = re.match(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)", text)
    return match.group(1) if match else ""


def _import_name(dist: str) -> str:
    """Top-level import name a distribution provides.

    The exception table wins; then prefix exceptions (``llama-index-*`` ->
    ``llama_index``); otherwise the generic rule applies: '-' becomes '_'.
    Both sides are normalized before comparison.
    """
    key = _norm(dist)
    for name, imp in _IMPORT_EXCEPTIONS.items():
        if _norm(name) == key:
            return _norm(imp)
    for prefix, imp in _IMPORT_PREFIXES.items():
        if key.startswith(prefix):
            return imp
    return _norm(dist)


def runtime_import_names() -> set[str]:
    """Top-level import names provided by [project].dependencies in pyproject.toml."""
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8-sig"))
    names: set[str] = set()
    for dep in data["project"]["dependencies"]:
        dist = _dist_name(dep)
        if dist:
            names.add(_import_name(dist))
    return names


def _importorskip_hits(source: str, runtime_imports: set[str]) -> list[int]:
    """Line numbers of ``importorskip(...)`` calls guarding a runtime dependency.

    Flags ``pytest.importorskip(...)`` — including ``import pytest as pt`` then
    ``pt.importorskip(...)`` — and ``importorskip(...)`` when that name is
    imported from pytest (including aliases such as
    ``from pytest import importorskip as skip_if``). The name ``pytest`` counts
    as the pytest module even without a matching import statement, so the
    canonical call form is flagged on its own. Only a call whose module-name
    argument is a string literal is flagged — positional or as the ``modname``
    keyword; the import name is the top-level package before the first dot
    (``qdrant_client.models`` -> ``qdrant_client``).
    """
    targets = {_norm(name) for name in runtime_imports}
    tree = ast.parse(source)
    pytest_names = {"pytest"}
    skip_names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "pytest" and alias.asname:
                    pytest_names.add(alias.asname)
        elif isinstance(node, ast.ImportFrom):
            if node.module == "pytest":
                for alias in node.names:
                    if alias.name == "importorskip":
                        skip_names.add(alias.asname or alias.name)
    hits: list[int] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Attribute):
            if func.attr != "importorskip":
                continue
            value = func.value
            if not (isinstance(value, ast.Name) and value.id in pytest_names):
                continue
        elif isinstance(func, ast.Name):
            if func.id not in skip_names:
                continue
        else:
            continue
        target = None
        if node.args:
            target = node.args[0]
        else:
            target = next(
                (kw.value for kw in node.keywords if kw.arg == "modname"), None
            )
        if not (isinstance(target, ast.Constant) and isinstance(target.value, str)):
            continue
        if _norm(target.value.split(".")[0]) in targets:
            hits.append(node.lineno)
    return hits


def _scan_hits(runtime_imports: set[str]) -> list[str]:
    """``file:line`` for every runtime-dep importorskip call in the tree."""
    hits: list[str] = []
    for directory in SCAN_DIRS:
        for path in sorted((ROOT / directory).rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            rel = path.relative_to(ROOT).as_posix()
            source = path.read_text(encoding="utf-8-sig")
            hits.extend(
                f"{rel}:{line}" for line in _importorskip_hits(source, runtime_imports)
            )
    return hits


def test_no_importorskip_for_runtime_dependencies():
    hits = _scan_hits(runtime_import_names())
    assert not hits, (
        "pytest.importorskip on a runtime dependency hides a missing install;"
        " install the runtime dependency in CI instead of skipping:\n"
        + "\n".join(f"  {hit}" for hit in hits)
    )


@pytest.mark.parametrize(("requirement", "expected"), [
    ("PyYAML>=6.0", "yaml"),
    ("qdrant-client==1.17.0", "qdrant_client"),
    ("typer>=0.15", "typer"),
    ("onnxruntime>=1.24.4,<1.25", "onnxruntime"),
    ("llama-index-core==0.14.15", "llama_index"),
    ("llama-index-vector-stores-qdrant==0.9.1", "llama_index"),
    ("foo[extra]>=1.0; python_version < '3.12'", "foo"),
])
def test_distribution_names_map_to_import_names(requirement, expected):
    assert _import_name(_dist_name(requirement)) == expected


# Runtime import names used by the detector self-test.
_SELF_TEST_IMPORTS = {"typer", "qdrant_client", "yaml", "llama_index"}

_FLAGGED = [
    'pytest.importorskip("typer")',
    'pytest.importorskip("qdrant_client.models")',
    'pytest.importorskip("llama_index.core")',
    'from pytest import importorskip\nimportorskip("typer")',
    'from pytest import importorskip as skip_if\nskip_if("typer")',
    'import pytest as pt\npt.importorskip("yaml")',
    'pytest.importorskip(modname="typer")',
    'from pytest import importorskip\nimportorskip(modname="yaml")',
]

_NOT_FLAGGED = [
    'pytest.importorskip("numpy")',
    'import qdrant_client',
    'pytest.importorskip(name)',
    'pytest.importorskip(modname=name)',
    'pytest.importorskip()',
    'def importorskip(name):\n    ...\nimportorskip("typer")',
]


@pytest.mark.parametrize("source", _FLAGGED)
def test_detector_flags_runtime_dependency_skips(source):
    assert _importorskip_hits(source, _SELF_TEST_IMPORTS)


@pytest.mark.parametrize("source", _NOT_FLAGGED)
def test_detector_ignores_non_runtime_skips_and_non_literal_args(source):
    assert not _importorskip_hits(source, _SELF_TEST_IMPORTS)
