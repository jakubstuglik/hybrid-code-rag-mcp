# SPDX-License-Identifier: Apache-2.0
"""Exclusive lock for indexer runs that write to a collection.

Classic ``python src/index_rag.py`` and the installable CLI share one lock
so they cannot write the same collection at the same time.

Lock location
-------------
The file is ``{config.get_index_path()}/index.lock``. ``get_index_path()``
is ``BASE_PATH/MODEL_PATH`` from the project config, so a classic checkout
does not need ``HCR_HOME``. The CLI writes the same config (and therefore
the same index directory) before it starts the indexer.

The CLI acquires the lock first, then starts ``index_rag.py`` with
``HCR_INDEX_LOCK_HELD`` set to that absolute path. The child skips
acquiring only when all of these hold: the marker matches the path it
would take, the PID written in the lock file equals ``os.getppid()``, and
a non-blocking acquire attempt fails (the lock is really held). A spoofed
or stale marker is ignored: the child tries to acquire normally and exits
``EXIT_LOCKED`` (75, ``EX_TEMPFAIL``) if another writer holds the lock.

``src/refresh_guard.py`` holds a different file
(``refresh_guard_state.json.lock``) only while it decides whether to start,
then waits on the indexer. It never holds this write lock. If the indexer
exits 75, the guard propagates that code and does not treat it as a
failure that changes its skip-counter state.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Optional

LOCK_ENV = "HCR_INDEX_LOCK_HELD"
LOCK_NAME = "index.lock"
# sysexits.h EX_TEMPFAIL: temporary failure, the user can retry.
EXIT_LOCKED = 75


class IndexLocked(RuntimeError):
    """Another process already holds the index write lock for this collection."""

    exit_code = EXIT_LOCKED

    def __init__(self, collection: str, path: Path) -> None:
        self.collection = collection
        self.path = path
        super().__init__(
            f"collection {collection!r} is already being indexed "
            f"(lock {path}). Wait for that run to finish, then retry."
        )


def lock_path_for_index(index_path: Path) -> Path:
    """Return the lock file path for an index directory."""
    return Path(index_path) / LOCK_NAME


def lock_path_for(cfg: Any) -> Path:
    """Lock file derived from *cfg* (``get_index_path()`` / ``index.lock``)."""
    return lock_path_for_index(Path(cfg.get_index_path()))


def _same_path(left: str, right: Path) -> bool:
    try:
        return Path(left).resolve() == Path(right).resolve()
    except OSError:
        return os.path.normcase(os.path.normpath(left)) == os.path.normcase(
            os.path.normpath(str(right))
        )


def held_by_parent(path: Path, env: Optional[dict] = None) -> bool:
    """True when ``HCR_INDEX_LOCK_HELD`` names exactly *path*.

    This is only the path half of the parent check; :func:`acquire_for_index`
    also verifies the holder PID and that the lock is actually held.
    """
    source = env if env is not None else os.environ
    held = source.get(LOCK_ENV, "") or ""
    return bool(held) and _same_path(held, path)


def acquire_for_index(
    index_path: Path,
    collection: str,
    timeout_s: float = 0.0,
    *,
    env: Optional[dict] = None,
    parent_pid: Optional[int] = None,
):
    """Acquire the write lock for *index_path*, or raise :class:`IndexLocked`.

    *timeout_s* defaults to 0: fail immediately if another writer holds it.
    Returns ``None`` only when the parent already holds this path (the
    ``HCR_INDEX_LOCK_HELD`` marker matches, the lock file PID is this process's parent or ancestor
    (see ``os.getppid()`` / a Windows venv launcher), and a non-blocking
    probe shows the lock is actually held). The caller must
    not release a lock it does not own. A marker without a real parent
    holder is ignored.
    """
    from guard_common import (
        GuardLock,
        ancestor_pids,
        probe_lock_held,
        read_lock_pid,
    )

    path = lock_path_for_index(index_path)
    marker_ok = held_by_parent(path, env=env)
    if marker_ok and _marker_parent_holds(path, parent_pid):
        return None
    lock = GuardLock(path)
    if lock.acquire(timeout_s=timeout_s):
        return lock
    raise IndexLocked(collection or "collection", path)


def _marker_parent_holds(path: Path, parent_pid: Optional[int]) -> bool:
    """True when the lock is held by our parent (or an ancestor).

    ``os.getppid()`` is the usual parent. On Windows a venv ``python.exe``
    launcher may sit between the CLI and ``index_rag``, so a holder PID in
    the ancestor chain also counts. A stale marker (PID on disk but the
    lock not held) is rejected, and the caller acquires normally.
    """
    from guard_common import ancestor_pids, probe_lock_held, read_lock_pid

    holder = read_lock_pid(path)
    if holder is None:
        return False
    if parent_pid is not None:
        expected = {parent_pid}
    else:
        expected = ancestor_pids() - {os.getpid()}
    return holder in expected and probe_lock_held(path)


def acquire_write_lock(
    cfg: Any,
    timeout_s: float = 0.0,
    *,
    env: Optional[dict] = None,
    parent_pid: Optional[int] = None,
):
    """Acquire the write lock for *cfg*'s collection, or raise :class:`IndexLocked`."""
    collection = str(getattr(cfg, "COLLECTION_NAME", None) or "collection")
    return acquire_for_index(
        Path(cfg.get_index_path()),
        collection,
        timeout_s,
        env=env,
        parent_pid=parent_pid,
    )
