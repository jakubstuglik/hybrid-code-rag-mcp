# Copyright 2025-2026 Jakub Stuglik
# SPDX-License-Identifier: Apache-2.0
"""Where the front end keeps its state (settings, repo configs, indexes, binaries)."""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

APP = "hybrid-code-rag-mcp"


def home() -> Path:
    """Data directory. ``HCR_HOME`` overrides the per-user default."""
    env = os.environ.get("HCR_HOME")
    if env:
        return Path(env).expanduser().resolve()
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return (Path(base) / APP).resolve()
    if sys.platform == "darwin":
        return (Path.home() / "Library" / "Application Support" / APP).resolve()
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return (Path(base) / APP).resolve()


def settings_file() -> Path:
    return home() / "settings.toml"


def repos_dir() -> Path:
    return home() / "repos"


def repo_dir(name: str) -> Path:
    return repos_dir() / name


def bin_dir() -> Path:
    return home() / "bin"


def models_dir() -> Path:
    return home() / "models"


def qdrant_storage() -> Path:
    return home() / "qdrant-storage"


def logs_dir() -> Path:
    return home() / "logs"


def slug(text: str) -> str:
    """Safe repo name: lowercase letters, digits, ``_`` and ``-``."""
    s = re.sub(r"[^a-z0-9_-]+", "-", text.strip().lower()).strip("-")
    return s or "repo"


def collection_name(name: str) -> str:
    return "hcr_" + re.sub(r"[^a-z0-9_]", "_", slug(name))
