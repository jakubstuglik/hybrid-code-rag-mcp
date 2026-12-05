# Copyright 2025-2026 Jakub Stuglik
# SPDX-License-Identifier: Apache-2.0
"""CLI access to the engine's per-index write lock.

The lock file lives at ``{config.get_index_path()}/index.lock`` (see
``shared.index_write_lock``). Classic ``python src/index_rag.py`` uses the
same path, so the CLI and a manual indexer cannot write one collection at
the same time. The CLI sets ``HCR_INDEX_LOCK_HELD`` to that path in the
indexer subprocess so the child does not deadlock with this process.
"""

from __future__ import annotations

import sys
from pathlib import Path
from hybrid_code_rag_mcp import configgen, engine
from hybrid_code_rag_mcp.settings import Repo, Settings


def guard_lock_class():
    """The engine's ``GuardLock``, imported from the bundled or checkout tree."""
    src = str(engine.engine_root() / "src")
    if src not in sys.path:
        sys.path.insert(0, src)
    from guard_common import GuardLock  # noqa: WPS433 - engine lives next to the CLI

    return GuardLock


def _engine_lock():
    src = str(engine.engine_root() / "src")
    if src not in sys.path:
        sys.path.insert(0, src)
    from shared import index_write_lock  # noqa: WPS433 - engine lives next to the CLI

    return index_write_lock


def _index_path(settings: Settings, repo: Repo) -> Path:
    values = configgen.config_values(settings, repo)
    return Path(values["BASE_PATH"]) / values["MODEL_PATH"]


def lock_path_for_repo(settings: Settings, repo: Repo) -> Path:
    """Lock file the CLI and ``index_rag`` share for *repo*."""
    return _engine_lock().lock_path_for_index(_index_path(settings, repo))


def acquire_repo_lock(settings: Settings, repo: Repo, timeout_s: float = 0.0):
    """Acquire the write lock for *repo*, or raise ``IndexLocked``."""
    lock_mod = _engine_lock()
    collection = str(configgen.config_values(settings, repo)["COLLECTION_NAME"])
    return lock_mod.acquire_for_index(
        _index_path(settings, repo), collection, timeout_s
    )


def held_env(settings: Settings, repo: Repo) -> dict:
    """Environment marker passed to the indexer subprocess."""
    lock_mod = _engine_lock()
    return {lock_mod.LOCK_ENV: str(lock_path_for_repo(settings, repo))}


# Re-exported from the engine module (loaded from the bundled or checkout tree).
IndexLocked = _engine_lock().IndexLocked
LOCK_ENV = _engine_lock().LOCK_ENV
EXIT_LOCKED = _engine_lock().EXIT_LOCKED
