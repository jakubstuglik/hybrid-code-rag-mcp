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
acquiring only when the marker matches the path it would take, so the
subprocess cannot deadlock with its parent. A mismatched or missing
marker still tries to acquire (non-blocking) and exits non-zero if busy.

``src/refresh_guard.py`` is unchanged: it holds a different file
(``refresh_guard_state.json.lock``) only while it decides whether to start,
then waits on the indexer. It never holds this write lock, so the two
cannot deadlock. The indexer process itself takes this lock for the
duration of any run that writes.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Optional

LOCK_ENV = "HCR_INDEX_LOCK_HELD"
LOCK_NAME = "index.lock"


class IndexLocked(RuntimeError):
    """Another process already holds the index write lock for this collection."""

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
    """True when ``HCR_INDEX_LOCK_HELD`` names exactly *path*."""
    source = env if env is not None else os.environ
    held = source.get(LOCK_ENV, "") or ""
    return bool(held) and _same_path(held, path)


def acquire_for_index(
    index_path: Path,
    collection: str,
    timeout_s: float = 0.0,
    *,
    env: Optional[dict] = None,
):
    """Acquire the write lock for *index_path*, or raise :class:`IndexLocked`.

    *timeout_s* defaults to 0: fail immediately if another writer holds it.
    Returns ``None`` when the parent already holds this path (the
    ``HCR_INDEX_LOCK_HELD`` marker matches); the caller must not release
    a lock it does not own.
    """
    path = lock_path_for_index(index_path)
    if held_by_parent(path, env=env):
        return None
    from guard_common import GuardLock

    lock = GuardLock(path)
    if not lock.acquire(timeout_s=timeout_s):
        raise IndexLocked(collection or "collection", path)
    return lock


def acquire_write_lock(cfg: Any, timeout_s: float = 0.0, *, env: Optional[dict] = None):
    """Acquire the write lock for *cfg*'s collection, or raise :class:`IndexLocked`."""
    collection = str(getattr(cfg, "COLLECTION_NAME", None) or "collection")
    return acquire_for_index(
        Path(cfg.get_index_path()), collection, timeout_s, env=env
    )
