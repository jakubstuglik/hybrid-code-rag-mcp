# Copyright 2025-2026 Jakub Stuglik
# SPDX-License-Identifier: Apache-2.0
"""CLI helpers for the engine's per-index write lock.

The lock file lives at ``{config.get_index_path()}/index.lock`` (see
``shared.index_write_lock``). Classic ``python src/index_rag.py`` is the
sole owner of that lock. This module only computes the path (for
messages) and re-exports the exit code; the CLI does not acquire it.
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
    """Lock file ``index_rag`` uses for *repo* (computed, the file is not touched)."""
    return _engine_lock().lock_path_for_index(_index_path(settings, repo))


# Re-exported from the engine module (loaded from the bundled or checkout tree).
EXIT_LOCKED = _engine_lock().EXIT_LOCKED
