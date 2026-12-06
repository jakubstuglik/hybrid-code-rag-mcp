# Copyright 2025-2026 Jakub Stuglik
# SPDX-License-Identifier: Apache-2.0
"""Locate and run the unchanged indexer / MCP server scripts.

The wheel ships the classic tree (``config.py`` + ``src/``) under
``hybrid_code_rag_mcp/_engine``. In a git checkout the repository root is
used instead. Both are run exactly like ``python src/index_rag.py`` with
``PYTHONPATH=<root>;<root>/src``, so old and new entry points share one code
path and the bare top-level module names (``config``, ``shared``, ``qdrant``)
never land in site-packages.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Dict, List, Optional

_LOG = logging.getLogger(__name__)

_PKG = Path(__file__).resolve().parent


def engine_root() -> Path:
    bundled = _PKG / "_engine"
    if (bundled / "src" / "index_rag.py").is_file():
        return bundled
    checkout = _PKG.parent
    if (checkout / "src" / "index_rag.py").is_file():
        return checkout
    raise RuntimeError("hybrid-code-rag-mcp engine files not found (broken install?)")


def engine_version() -> str:
    try:
        text = (engine_root() / "src" / "shared" / "version.py").read_text(encoding="utf-8")
    except (OSError, RuntimeError):
        return "0+unknown"
    m = re.search(r'__version__\s*=\s*"([^"]+)"', text)
    return m.group(1) if m else "0+unknown"


def _nltk_data_dir(home: Path) -> Optional[str]:
    """Private copy of llama-index's bundled NLTK data when it is hard-linked.

    uv installs packages as hard links to its cache on Windows. NLTK >= 3.10
    refuses to open multiply-linked files ("Security Violation [pathsec.open]"),
    which breaks llama-index's sentence splitter. A plain copy fixes it.
    """
    try:
        import llama_index.core as lic
    except Exception:  # noqa: BLE001  # the engine reports its own import errors
        _LOG.debug("llama_index.core is not importable", exc_info=True)
        return None
    src = Path(lic.__file__).resolve().parent / "_static" / "nltk_cache"
    if not src.is_dir():
        return None
    probe = next((p for p in src.rglob("*") if p.is_file()), None)
    if probe is None or os.stat(probe).st_nlink <= 1:
        return None
    dst = home / "nltk_cache"
    marker = dst / ".complete"
    if not marker.exists():
        if dst.exists():
            shutil.rmtree(dst, ignore_errors=True)
        shutil.copytree(src, dst, copy_function=shutil.copy2)
        marker.write_text("ok", encoding="utf-8")
    return str(dst)


def child_env(home: Path, extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    root = engine_root()
    env = dict(os.environ)
    pp = [str(root), str(root / "src")]
    if env.get("PYTHONPATH"):
        pp.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = os.pathsep.join(pp)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUNBUFFERED"] = "1"
    env.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")
    env.setdefault("TOKENIZERS_PARALLELISM", "false")
    nltk_dir = _nltk_data_dir(home)
    if nltk_dir:
        env["NLTK_DATA"] = nltk_dir
    if extra:
        env.update(extra)
    return env


def python_exe() -> str:
    return sys.executable


def indexer_cmd(config_py: Path, *flags: str) -> List[str]:
    root = engine_root()
    return [python_exe(), "-u", str(root / "src" / "index_rag.py"), "--config", str(config_py), *flags]


def server_cmd(config_py: Path, transport: str = "stdio", lazy: bool = False) -> List[str]:
    root = engine_root()
    cmd = [python_exe(), str(root / "src" / "rag_mcp.py"), "--config", str(config_py), "--transport", transport]
    if lazy:
        cmd.append("--lazy-init")
    return cmd


def run_passthrough(cmd: List[str], env: Dict[str, str]) -> int:
    """Run with inherited stdio (the MCP stdio channel must stay untouched)."""
    return subprocess.call(cmd, env=env, cwd=str(engine_root()))
