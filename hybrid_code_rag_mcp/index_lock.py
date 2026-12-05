# Copyright 2025-2026 Jakub Stuglik
# SPDX-License-Identifier: Apache-2.0
"""Exclusive per-collection lock for CLI-driven indexer runs.

The classic cron wrapper ``src/refresh_guard.py`` is left unchanged: it
still only holds ``GuardLock`` while it decides whether to start, and it
still uses the 3-strike skip rule. The installable CLI starts
``src/index_rag.py`` directly, so it needs a lock that covers the whole
subprocess. This module reuses the engine's ``GuardLock`` (msvcrt on
Windows, fcntl on Linux) for that, keyed by collection name under
``HCR_HOME/locks``.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

from hybrid_code_rag_mcp import engine, paths


class IndexLocked(RuntimeError):
    """Another process already holds the index lock for this collection."""

    def __init__(self, collection: str, path: Path) -> None:
        self.collection = collection
        self.path = path
        super().__init__(
            f"collection {collection!r} is already being indexed "
            f"(lock {path}). Wait for that run to finish, then retry."
        )


def lock_path(collection: str) -> Path:
    safe = paths.slug(collection) or "collection"
    return paths.home() / "locks" / f"{safe}.lock"


def guard_lock_class() -> Any:
    """The engine's ``GuardLock``, imported from the bundled or checkout tree."""
    src = str(engine.engine_root() / "src")
    if src not in sys.path:
        sys.path.insert(0, src)
    from guard_common import GuardLock  # noqa: WPS433 - engine lives next to the CLI

    return GuardLock


def acquire_collection_lock(collection: str, timeout_s: float = 0.0):
    """Acquire an exclusive lock for *collection*, or raise :class:`IndexLocked`.

    *timeout_s* defaults to 0: if another CLI indexer already holds the
    lock, fail immediately rather than wait.
    """
    path = lock_path(collection)
    lock = guard_lock_class()(path)
    if not lock.acquire(timeout_s=timeout_s):
        raise IndexLocked(collection, path)
    return lock
