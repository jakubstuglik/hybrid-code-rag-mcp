# SPDX-License-Identifier: Apache-2.0
"""Per-index write lock taken by the index_rag.py process that writes."""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
_SRC = REPO / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from guard_common import read_lock_pid  # noqa: E402  # sys.path is set up above
from shared.index_write_lock import (  # noqa: E402  # sys.path is set up above
    EXIT_LOCKED,
    IndexLocked,
    acquire_write_lock,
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
    assert lock_path_for_index(path.parent) == path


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


def test_holder_pid_is_readable_while_the_lock_is_held(tmp_path):
    cfg = _cfg(tmp_path)
    path = lock_path_for(cfg)
    lock = acquire_write_lock(cfg)
    try:
        assert read_lock_pid(path) == os.getpid()
    finally:
        lock.release()


def test_marker_env_is_ignored_by_acquire(tmp_path, monkeypatch):
    """HCR_INDEX_LOCK_HELD is not a skip token; the caller still takes or waits."""
    cfg = _cfg(tmp_path)
    path = lock_path_for(cfg)
    monkeypatch.setenv("HCR_INDEX_LOCK_HELD", str(path))
    lock = acquire_write_lock(cfg)
    try:
        assert read_lock_pid(path) == os.getpid()
        with pytest.raises(IndexLocked, match="already being indexed"):
            acquire_write_lock(cfg)
    finally:
        lock.release()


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
    _assert_lock_free(cfg)


def _assert_lock_free(cfg, timeout_s=5.0):
    last = None
    lock = None
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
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
    env["PYTHONUNBUFFERED"] = "1"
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
        [sys.executable, "-u", str(Path("src") / "index_rag.py"), *args],
        cwd=clone,
        env=env or _clone_env(clone),
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout,
    )


def _classic_lock_path(clone: Path, cfg_dir: Path) -> Path:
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
        env=_clone_env(clone),
        capture_output=True,
        text=True,
        check=False,
    )
    assert probe.returncode == 0, probe.stderr
    return Path(probe.stdout.strip())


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


_STALL_NEEDLE = "atexit.register(_release_index_lock)\n"
_STALL_INSERT = (
    _STALL_NEEDLE
    + "from pathlib import Path as _hcr_held_p\n"
    + "_hcr_held_p(str(_index_lock.path) + '.held').write_text('1', encoding='utf-8')\n"
    + "import time as _hcr_stall\n"
    + "_hcr_stall.sleep(60)\n"
)


def _stall_after_lock(clone: Path) -> None:
    path = clone / "src" / "index_rag.py"
    text = path.read_text(encoding="utf-8")
    if text.count(_STALL_NEEDLE) != 1:
        raise AssertionError("expected exactly one atexit.register(_release_index_lock)")
    path.write_text(text.replace(_STALL_NEEDLE, _STALL_INSERT, 1), encoding="utf-8")


def _popen_index_rag(clone: Path, *args: str, env: dict | None = None, log_name: str = "writer.log"):
    log_path = clone / log_name
    fh = open(log_path, "w", encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, "-u", str(Path("src") / "index_rag.py"), *args],
        cwd=clone,
        env=env or _clone_env(clone),
        stdout=fh,
        stderr=subprocess.STDOUT,
    )
    return proc, log_path, fh


def _wait_held_sidecar(lock_path: Path, proc, log_path: Path, timeout: float = 30.0) -> None:
    marker = Path(str(lock_path) + ".held")
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if marker.is_file():
            return
        if proc.poll() is not None:
            text = log_path.read_text(encoding="utf-8", errors="replace") if log_path.is_file() else ""
            raise AssertionError(
                f"writer exited {proc.returncode} before holding the lock:\n{text}"
            )
        time.sleep(0.05)
    text = log_path.read_text(encoding="utf-8", errors="replace") if log_path.is_file() else ""
    raise AssertionError(f"timed out waiting for {marker}:\n{text}")


def _stop(proc, fh=None, timeout=10):
    if proc.poll() is None:
        proc.kill()
        proc.wait(timeout=timeout)
    if fh is not None:
        try:
            fh.close()
        except OSError:
            pass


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
    assert proc.returncode == EXIT_LOCKED
    assert "already being indexed" in text
    assert "index.lock" in text


def test_two_concurrent_index_rag_writers_second_exits_75(tmp_path):
    clone = _clone_tree(tmp_path / "clone")
    _stall_after_lock(clone)
    cfg_dir = _write_classic_config(clone)
    lock_path = _classic_lock_path(clone, cfg_dir)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    first, log_path, fh = _popen_index_rag(clone, "--config", str(cfg_dir), "--yes")
    try:
        _wait_held_sidecar(lock_path, first, log_path)
        second = _index_rag(clone, "--config", str(cfg_dir), "--yes")
        text = (second.stdout or "") + (second.stderr or "")
        assert second.returncode == EXIT_LOCKED, text
        assert "already being indexed" in text
        assert first.poll() is None
    finally:
        _stop(first, fh)


def test_killing_cli_like_parent_leaves_the_child_holding_the_lock(tmp_path):
    """The CLI is only a launcher. Killing it must not drop the child's lock."""
    clone = _clone_tree(tmp_path / "clone")
    _stall_after_lock(clone)
    cfg_dir = _write_classic_config(clone)
    lock_path = _classic_lock_path(clone, cfg_dir)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    env = _clone_env(clone)
    script = (
        "import os, subprocess, sys\n"
        "from pathlib import Path\n"
        "child = subprocess.Popen(\n"
        f"    [sys.executable, '-u', str(Path('src') / 'index_rag.py'), "
        f"'--config', {str(cfg_dir)!r}, '--yes'],\n"
        "    cwd=os.getcwd(), env=os.environ,\n"
        ")\n"
        "sys.stdout.write(f'child {child.pid}\\n')\n"
        "sys.stdout.flush()\n"
        "sys.exit(child.wait())\n"
    )
    parent = subprocess.Popen(
        [sys.executable, "-u", "-c", script],
        cwd=clone,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    child_pid = None
    try:
        line = parent.stdout.readline()
        assert line.startswith("child "), (line, parent.stderr.read() if parent.poll() is not None else "")
        child_pid = int(line.split()[1])
        marker = Path(str(lock_path) + ".held")
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and not marker.is_file():
            if parent.poll() is not None:
                err = (parent.stdout.read() or "") + (parent.stderr.read() or "")
                raise AssertionError(f"parent exited {parent.returncode} before the child held the lock: {err}")
            time.sleep(0.05)
        assert marker.is_file(), "child never created the held-lock sidecar"
        parent.kill()
        parent.wait(timeout=10)
        second = _index_rag(clone, "--config", str(cfg_dir), "--yes")
        text = (second.stdout or "") + (second.stderr or "")
        assert second.returncode == EXIT_LOCKED, text
        assert "already being indexed" in text
    finally:
        if parent.poll() is None:
            parent.kill()
            parent.wait(timeout=10)
        if child_pid is not None:
            try:
                os.kill(child_pid, signal.SIGTERM)
            except OSError:
                pass
    cfg = type("C", (), {
        "COLLECTION_NAME": "classic_demo",
        "get_index_path": staticmethod(lambda: str(lock_path.parent)),
    })()
    _assert_lock_free(cfg)


def test_marker_env_is_ignored_by_index_rag_when_the_lock_is_held(tmp_path):
    clone = _clone_tree(tmp_path / "clone")
    cfg_dir = _write_classic_config(clone)
    holder = _hold_classic_lock(clone, cfg_dir)
    try:
        env = _clone_env(clone)
        env["HCR_INDEX_LOCK_HELD"] = str(_classic_lock_path(clone, cfg_dir))
        proc = _index_rag(clone, "--config", str(cfg_dir), "--yes", env=env)
    finally:
        holder.kill()
        holder.wait(timeout=10)
    text = (proc.stdout or "") + (proc.stderr or "")
    assert proc.returncode == EXIT_LOCKED
    assert "already being indexed" in text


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
    assert proc.returncode == EXIT_LOCKED
    assert "already being indexed" in text
    state_path = cfg_dir / "qdrant" / "refresh_guard_state.json"
    state = {}
    if state_path.is_file():
        import json
        state = json.loads(state_path.read_text(encoding="utf-8"))
    # Exit 75 is a temporary failure: do not leave a stuck-run skip count.
    assert int(state.get("consecutive_skips", 0) or 0) == 0


def test_log_to_file_does_not_write_when_the_lock_is_busy(tmp_path):
    clone = _clone_tree(tmp_path / "clone")
    cfg_dir = _write_classic_config(clone)
    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            "import config_loader\n"
            f"cfg = config_loader.get_config(config_path={str(cfg_dir)!r})\n"
            "print(cfg.get_index_path())\n",
        ],
        cwd=clone,
        env=_clone_env(clone),
        capture_output=True,
        text=True,
        check=False,
    )
    assert probe.returncode == 0, probe.stderr
    index_dir = Path(probe.stdout.strip())
    index_dir.mkdir(parents=True, exist_ok=True)
    before = set(index_dir.glob("index_rag_*.log"))
    holder = _hold_classic_lock(clone, cfg_dir)
    try:
        proc = _index_rag(clone, "--config", str(cfg_dir), "--yes", "--log-to-file")
    finally:
        holder.kill()
        holder.wait(timeout=10)
    text = (proc.stdout or "") + (proc.stderr or "")
    assert proc.returncode == EXIT_LOCKED
    assert "already being indexed" in text
    after = set(index_dir.glob("index_rag_*.log"))
    assert after == before


def test_calculate_histogram_exits_75_when_the_lock_is_busy(tmp_path):
    clone = _clone_tree(tmp_path / "clone")
    cfg_dir = _write_classic_config(clone)
    holder = _hold_classic_lock(clone, cfg_dir)
    try:
        proc = _index_rag(clone, "--config", str(cfg_dir), "--calculate-histogram")
    finally:
        holder.kill()
        holder.wait(timeout=10)
    text = (proc.stdout or "") + (proc.stderr or "")
    assert proc.returncode == EXIT_LOCKED
    assert "already being indexed" in text
