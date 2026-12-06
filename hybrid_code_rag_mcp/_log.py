# Copyright 2025-2026 Jakub Stuglik
# SPDX-License-Identifier: Apache-2.0
"""Minimal stderr logging for the launcher package.

The launcher runs before the engine (``src/shared/log.py``) is on ``sys.path``, so it
cannot use that module. ``log_debug`` prints only when ``HCR_DEBUG=1`` (same switch as
the engine); ``log_warn`` always prints. Both go to stderr and never raise.
"""

from __future__ import annotations

import os
import sys
import traceback


def _emit(text: str) -> None:
    try:
        print(text, file=sys.stderr, flush=True)
    except Exception:  # noqa: BLE001  # logging must never crash the caller
        pass


def log_warn(msg: str) -> None:
    """Print a warning line to stderr."""
    _emit(f"[WARN] {msg}")


def log_debug(msg: str, exc_info: bool = False) -> None:
    """Print a debug line to stderr when ``HCR_DEBUG=1``; with ``exc_info`` add the traceback."""
    if os.environ.get("HCR_DEBUG") != "1":
        return
    text = f"[DEBUG] {msg}"
    if exc_info:
        tb = traceback.format_exc().rstrip()
        if tb and tb != "NoneType: None":
            text += "\n" + tb
    _emit(text)
