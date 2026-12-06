"""Helpers for handlers that swallow a failed Qdrant read."""

from __future__ import annotations

from shared.log import log_debug, log_warn

_MISSING = ("not found", "doesn't exist", "does not exist", "not_found")


def is_not_found_error(exc: BaseException) -> bool:
    """True for Qdrant's "collection does not exist" answer (HTTP 404 / gRPC NOT_FOUND).

    A bare HTTP 404 (for example a reverse-proxy page that says only "Not Found")
    is not enough: the message must also mention a collection that is missing.
    The same text rule is used when there is no ``status_code`` (local errors, gRPC).
    """
    text = str(exc).lower()
    mentions_collection = "collection" in text
    mentions_missing = any(p in text for p in _MISSING)
    status = getattr(exc, "status_code", None)
    if status is not None and status != 404:
        return False
    return mentions_collection and mentions_missing


def log_unreadable(what: str, exc: BaseException) -> None:
    """Report a failed read that the caller turns into a default value.

    A missing collection is the normal state of a new index, so it only shows with
    ``HCR_DEBUG=1``. Any other failure (server down, auth, timeout, a bare 404)
    is a warning, because the caller then decides as if there were nothing in Qdrant.
    """
    if is_not_found_error(exc):
        log_debug(f"{what}: collection not found")
    else:
        log_warn(f"{what}: {exc}")
