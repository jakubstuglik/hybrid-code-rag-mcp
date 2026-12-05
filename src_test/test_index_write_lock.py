# SPDX-License-Identifier: Apache-2.0
"""Per-index write lock taken by index_rag.py (and shared with the CLI)."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
_SRC = REPO / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from shared.index_write_lock import (  # noqa: E402
    LOCK_ENV,
    IndexLocked,
    acquire_for_index,
    acquire_write_lock,
    held_by_parent,
    lock_path_for,
    lock_path_for_index,
)


def _cfg(tmp_path, name="unit_collection"):
    import types

    index_dir = tmp_path / "index" / name
    index_dir.mkdir(parents=True, exist_ok=True)
    return types.SimpleNamespace(
        COLLECTION_NAME=name,
        get_index_path=lambda: str(index_dir),
    )


def test_lock_path_is_derived_from_index_dir_not_hcr_home(tmp_path, monkeypatch):
    monkeypatch.delenv("HCR_HOME", raising=False)
    cfg = _cfg(tmp_path)
    path = lock_path_for(cfg)
    assert path == Path(cfg.get_index_path()) / "index.lock"
    assert "HCR_HOME" not in str(path)
    assert path.parent == Path(cfg.get_index_path())


def test_manual_vs_manual_lock_is_exclusive(tmp_path):
    cfg = _cfg(tmp_path)
    first = acquire_write_lock(cfg)
    try:
        with pytest.raises(IndexLocked, match="already being indexed"):
            acquire_write_lock(cfg)
        other = acquire_write_lock(_cfg(tmp_path, "other_collection"))
        other.release()
    finally:
        first.release()
    again = acquire_write_lock(cfg)
    again.release()


def test_parent_marker_skips_acquire_so_cli_child_does_not_self_block(tmp_path):
    cfg = _cfg(tmp_path)
    path = lock_path_for(cfg)
    parent = acquire_write_lock(cfg)
    try:
        assert held_by_parent(path, env={LOCK_ENV: str(path)})
        skipped = acquire_write_lock(cfg, env={LOCK_ENV: str(path)})
        assert skipped is None
        with pytest.raises(IndexLocked):
            acquire_write_lock(cfg, env={LOCK_ENV: str(tmp_path / "wrong.lock")})
        with pytest.raises(IndexLocked):
            acquire_write_lock(cfg)
    finally:
        parent.release()


def test_lock_is_released_after_holder_is_killed(tmp_path):
    cfg = _cfg(tmp_path)
    path = lock_path_for(cfg)
    script = (
        "import sys, time\n"
        f"sys.path.insert(0, {str(_SRC)!r})\n"
        "from pathlib import Path\n"
        "from shared.index_write_lock import acquire_for_index\n"
        f"lock = acquire_for_index(Path({str(path.parent)!r}), 'unit_collection')\n"
        "sys.stdout.write('held\\n')\n"
        "sys.stdout.flush()\n"
        "time.sleep(60)\n"
        "lock.release()\n"
    )
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(_SRC), str(REPO), env.get("PYTHONPATH", "")]))
    proc = subprocess.Popen(
        [sys.executable, "-c", script],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        line = proc.stdout.readline()
        assert line.strip() == "held", (line, proc.stderr.read())
        with pytest.raises(IndexLocked):
            acquire_write_lock(cfg)
    finally:
        proc.kill()
        proc.wait(timeout=10)
        if proc.stdout:
            proc.stdout.close()
        if proc.stderr:
            proc.stderr.close()
    # Windows releases msvcrt locks when the process handle is fully
    # torn down; wait briefly rather than assuming it is instant.
    last = None
    lock = None
    for _ in range(50):
        try:
            lock = acquire_write_lock(cfg)
            break
        except IndexLocked as exc:
            last = exc
            time.sleep(0.1)
    assert lock is not None, last
    lock.release()


def _clone_tree(dest: Path) -> Path:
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


def _write_classic_config(clone: Path) -> Path:
    cfg_dir = clone / "project-configs" / "demo"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "qdrant").mkdir(parents=True)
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
    return cfg_dir


def _index_rag(clone: Path, *args: str, env: dict | None = None, timeout: float = 60.0):
    return subprocess.run(
        [sys.executable, str(Path("src") / "index_rag.py"), *args],
        cwd=clone,
        env=env or _clone_env(clone),
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout,
    )


def _hold_classic_lock(clone: Path, cfg_dir: Path):
    """Start a short-lived process that holds the same lock index_rag would take."""
    env = _clone_env(clone)
    script = (
        "import sys, time\n"
        "import config_loader\n"
        "from shared.index_write_lock import acquire_write_lock\n"
        f"cfg = config_loader.get_config(config_path={str(cfg_dir)!r})\n"
        "lock = acquire_write_lock(cfg)\n"
        "sys.stdout.write('held\\n')\n"
        "sys.stdout.flush()\n"
        "time.sleep(60)\n"
        "lock.release()\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", script],
        cwd=clone,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    line = proc.stdout.readline()
    if line.strip() != "held":
        proc.kill()
        raise AssertionError((line, proc.stderr.read()))
    return proc


def test_manual_index_rag_exits_when_the_same_lock_is_held(tmp_path):
    clone = _clone_tree(tmp_path / "clone")
    cfg_dir = _write_classic_config(clone)
    holder = _hold_classic_lock(clone, cfg_dir)
    try:
        proc = _index_rag(clone, "--config", str(cfg_dir), "--yes")
    finally:
        holder.kill()
        holder.wait(timeout=10)
    text = (proc.stdout or "") + (proc.stderr or "")
    assert proc.returncode != 0
    assert "already being indexed" in text
    assert "index.lock" in text


def test_dry_run_and_help_take_no_lock(tmp_path):
    clone = _clone_tree(tmp_path / "clone")
    cfg_dir = _write_classic_config(clone)
    holder = _hold_classic_lock(clone, cfg_dir)
    try:
        help_proc = _index_rag(clone, "--help")
        ver_proc = _index_rag(clone, "--version")
        dry = _index_rag(clone, "--config", str(cfg_dir), "--dry-run")
    finally:
        holder.kill()
        holder.wait(timeout=10)
    assert help_proc.returncode == 0, help_proc.stderr
    assert ver_proc.returncode == 0, ver_proc.stderr
    dry_text = (dry.stdout or "") + (dry.stderr or "")
    assert "already being indexed" not in dry_text
    assert "unrecognized arguments" not in dry_text.lower()
    assert dry.returncode != 2


def test_cli_marker_lets_index_rag_pass_the_lock_it_already_holds(tmp_path):
    clone = _clone_tree(tmp_path / "clone")
    cfg_dir = _write_classic_config(clone)
    holder = _hold_classic_lock(clone, cfg_dir)
    try:
        # Discover the path the holder took.
        env = _clone_env(clone)
        probe = subprocess.run(
            [
                sys.executable,
                "-c",
                "import config_loader\n"
                "from shared.index_write_lock import lock_path_for\n"
                f"cfg = config_loader.get_config(config_path={str(cfg_dir)!r})\n"
                "print(lock_path_for(cfg))\n",
            ],
            cwd=clone,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert probe.returncode == 0, probe.stderr
        lock_path = probe.stdout.strip()
        env[LOCK_ENV] = lock_path
        proc = _index_rag(clone, "--config", str(cfg_dir), "--yes", env=env)
    finally:
        holder.kill()
        holder.wait(timeout=10)
    text = (proc.stdout or "") + (proc.stderr or "")
    assert "already being indexed" not in text
    # No Qdrant is listening; the run must get past the lock to that check.
    assert proc.returncode != 0
    assert "Qdrant" in text or "qdrant" in text.lower() or "Cannot proceed" in text or "not available" in text.lower()


def test_refresh_guard_does_not_deadlock_with_the_write_lock(tmp_path):
    """refresh_guard uses a different lock and must return when index_rag is busy."""
    clone = _clone_tree(tmp_path / "clone")
    cfg_dir = _write_classic_config(clone)
    holder = _hold_classic_lock(clone, cfg_dir)
    try:
        t0 = time.monotonic()
        proc = subprocess.run(
            [
                sys.executable,
                str(Path("src") / "refresh_guard.py"),
                "--config",
                "demo",
                "--yes",
            ],
            cwd=clone,
            env=_clone_env(clone),
            capture_output=True,
            text=True,
            check=False,
            timeout=45,
        )
        elapsed = time.monotonic() - t0
    finally:
        holder.kill()
        holder.wait(timeout=10)
    text = (proc.stdout or "") + (proc.stderr or "")
    assert elapsed < 40
    # The guard starts the indexer; the indexer fails immediately on the lock.
    assert proc.returncode != 0
    assert "already being indexed" in text
