"""The documented clone workflow still works from a fresh copy of the tree.

A real `git clone` of this branch plus `python src/index_rag.py` /
`python src/rag_mcp.py` with a classic `config.py` must keep working the
same way as on master: these tests copy `src/` and the root `config.py`
into an isolated directory (the shape of a fresh clone) and run those
entry points from there.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def _fresh_clone(dest: Path) -> Path:
    dest.mkdir(parents=True)
    shutil.copytree(
        REPO / "src",
        dest / "src",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".pytest_cache"),
    )
    shutil.copy2(REPO / "config.py", dest / "config.py")
    return dest


def _clone_env(clone: Path) -> dict:
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join([str(clone), str(clone / "src")])
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _run(clone: Path, script: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(Path("src") / script), *args],
        cwd=clone,
        env=_clone_env(clone),
        capture_output=True,
        text=True,
        check=False,
    )


def test_classic_index_rag_and_rag_mcp_entry_points_from_a_clone(tmp_path):
    clone = _fresh_clone(tmp_path / "clone")
    ver = _run(clone, "index_rag.py", "--version")
    assert ver.returncode == 0, ver.stderr
    text = (ver.stdout or "") + (ver.stderr or "")
    assert any(ch.isdigit() for ch in text), text

    idx_help = _run(clone, "index_rag.py", "--help")
    assert idx_help.returncode == 0, idx_help.stderr
    idx_text = (idx_help.stdout or "") + (idx_help.stderr or "")
    for flag in ("--config", "--yes", "--clear", "--dry-run"):
        assert flag in idx_text, flag

    mcp_help = _run(clone, "rag_mcp.py", "--help")
    assert mcp_help.returncode == 0, mcp_help.stderr
    mcp_text = (mcp_help.stdout or "") + (mcp_help.stderr or "")
    assert "--config" in mcp_text and "--transport" in mcp_text


def test_classic_project_config_loads_from_a_clone(tmp_path):
    clone = _fresh_clone(tmp_path / "clone")
    cfg_dir = clone / "project-configs" / "demo"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "config.py").write_text(
        "SOURCE_DIRS = [\n"
        "    {'type': 'source_set', 'path': '.', 'extensions': ['.py'], 'sources': "
        "[{'path': '.', 'extensions': ['.py']}]},\n"
        "]\n"
        "COLLECTION_NAME = 'classic_demo'\n"
        "MODEL_PATH = 'index_classic_demo'\n"
        "QDRANT_MODE = 'remote'\n"
        "QDRANT_HOST = '127.0.0.1'\n"
        "QDRANT_PORT = 16999\n"
        "MCP_TOOL_NAME = 'search_classic_demo'\n",
        encoding="utf-8",
    )
    # Isolated import: the clone's config_loader, not a previously imported copy.
    env = _clone_env(clone)
    probe = (
        "import config_loader, sys\n"
        "cfg = config_loader.get_config(config_path=sys.argv[1])\n"
        "assert cfg.COLLECTION_NAME == 'classic_demo'\n"
        "assert cfg.QDRANT_MODE == 'remote' and cfg.QDRANT_HOST == '127.0.0.1'\n"
        "assert cfg.QDRANT_PORT == 16999\n"
        "assert cfg.MCP_TOOL_NAME == 'search_classic_demo'\n"
        "print('classic-config-ok')\n"
    )
    script = tmp_path / "load_cfg.py"
    script.write_text(probe, encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, str(script), str(cfg_dir)],
        cwd=clone,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "classic-config-ok" in proc.stdout


def test_classic_index_rag_accepts_a_classic_config_and_dry_run_flag(tmp_path):
    """Documented command line: python src/index_rag.py --config <dir> --dry-run.

    The run may exit non-zero if no Qdrant is listening; what we require is
    that the classic --config path is accepted (not a usage error) and that
    the process gets as far as the engine, not an import or argparse failure.
    """
    clone = _fresh_clone(tmp_path / "clone")
    cfg_dir = clone / "project-configs" / "demo"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "config.py").write_text(
        "SOURCE_DIRS = [\n"
        "    {'type': 'source_set', 'path': '.', 'extensions': ['.py'], 'sources': "
        "[{'path': '.', 'extensions': ['.py']}]},\n"
        "]\n"
        "COLLECTION_NAME = 'classic_demo'\n"
        "MODEL_PATH = 'index_classic_demo'\n"
        "QDRANT_MODE = 'remote'\n"
        "QDRANT_HOST = '127.0.0.1'\n"
        "QDRANT_PORT = 16999\n",
        encoding="utf-8",
    )
    proc = _run(clone, "index_rag.py", "--config", str(cfg_dir), "--dry-run")
    combined = (proc.stdout or "") + (proc.stderr or "")
    assert "unrecognized arguments" not in combined.lower()
    assert "usage:" not in combined.lower() or proc.returncode != 2
    # Must not fail because the documented script or config loader is missing.
    assert "ModuleNotFoundError" not in combined
    assert "No such file" not in combined
