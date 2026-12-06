# SPDX-License-Identifier: Apache-2.0
"""Exclusive lock for indexer runs that write to a collection.

The single owner of this lock is the ``index_rag.py`` process that writes.
It acquires the lock non-blocking for any write run and holds it until it
exits, or exits ``EXIT_LOCKED`` (75, ``EX_TEMPFAIL``) if the lock is busy.
The installable CLI does not hold the lock: it starts ``index_rag`` and
maps exit 75 to a clear "already being indexed" message. A parent dying
does not matter; the OS releases the lock only when the writer itself
dies.

Lock location
-------------
The file is ``{config.get_index_path()}/index.lock``. ``get_index_path()``
is ``BASE_PATH/MODEL_PATH`` from the project config, so a classic checkout
does not need ``HCR_HOME``. The CLI writes the same config (and therefore
the same index directory) before it starts the indexer.

An environment variable such as ``HCR_INDEX_LOCK_HELD`` is ignored if set.

``src/refresh_guard.py`` holds a different file
(``refresh_guard_state.json.lock``) only while it decides whether to start,
then waits on the indexer. It never holds this write lock. If the indexer
exits 75, the guard propagates that code and does not treat it as a
failure that changes its skip-counter state.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any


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


def acquire_for_index(index_path: Path, collection: str, timeout_s: float = 0.0):
    """Acquire the write lock for *index_path*, or raise :class:`IndexLocked`.

    *timeout_s* defaults to 0: fail immediately if another writer holds it.
    """
    from guard_common import GuardLock

    path = lock_path_for_index(index_path)
    lock = GuardLock(path)
    if not lock.acquire(timeout_s=timeout_s):
        raise IndexLocked(collection or "collection", path)
    return lock


def acquire_write_lock(cfg: Any, timeout_s: float = 0.0):
    """Acquire the write lock for *cfg*'s collection, or raise :class:`IndexLocked`."""
    collection = str(getattr(cfg, "COLLECTION_NAME", None) or "collection")
    return acquire_for_index(Path(cfg.get_index_path()), collection, timeout_s)
