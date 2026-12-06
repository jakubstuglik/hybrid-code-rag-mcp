"""Helpers for handlers that swallow a failed Qdrant read."""

from __future__ import annotations

from shared.log import log_debug, log_warn


def is_not_found_error(exc: BaseException) -> bool:
    """True for Qdrant's "collection does not exist" answer (HTTP 404 / gRPC NOT_FOUND)."""
    if getattr(exc, "status_code", None) == 404:
        return True
    text = str(exc).lower()
    return "not found" in text or "doesn't exist" in text or "does not exist" in text


def log_unreadable(what: str, exc: BaseException) -> None:
    """Report a failed read that the caller turns into a default value.

    A missing collection is the normal state of a new index, so it only shows with
    ``HCR_DEBUG=1``. Any other failure (server down, auth, timeout) is a warning,
    because the caller then decides as if there were nothing in Qdrant.
    """
    if is_not_found_error(exc):
        log_debug(f"{what}: collection not found")
    else:
        log_warn(f"{what}: {exc}")
