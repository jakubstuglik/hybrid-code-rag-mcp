"""Helpers for handlers that swallow a failed Qdrant read."""

from __future__ import annotations

from shared.log import log_debug, log_warn

_MISSING = ("not found", "doesn't exist", "does not exist", "not_found")


def _is_grpc_not_found(exc: BaseException) -> bool:
    """True only for a real ``grpc.RpcError`` whose ``code()`` is NOT_FOUND.

    ``code()`` raising counts as False. When ``grpc`` is not installed the
    check falls back to duck typing: any exception with a callable ``code()``
    whose status name (or string form) is ``NOT_FOUND`` counts.
    """
    try:
        import grpc
    except ImportError:
        code = getattr(exc, "code", None)
        if not callable(code):
            return False
        try:
            status = code()
        except Exception:  # noqa: BLE001  # a code() that raises means "not a gRPC status"
            return False
        return getattr(status, "name", None) == "NOT_FOUND" or str(status) == "NOT_FOUND"
    if not isinstance(exc, grpc.RpcError):
        return False
    try:
        return exc.code() == grpc.StatusCode.NOT_FOUND
    except Exception:  # noqa: BLE001  # a code() that raises means "not NOT_FOUND"
        return False


def _is_rest_not_found(exc: BaseException) -> bool:
    """True only for a 404 ``UnexpectedResponse`` whose body mentions a
    missing collection. Both ``str(exc)`` and the decoded ``.content`` are
    checked; a match in either is enough. A bare 404 is not enough.
    """
    try:
        from qdrant_client.http.exceptions import UnexpectedResponse
    except ImportError:
        return False
    if not isinstance(exc, UnexpectedResponse) or exc.status_code != 404:
        return False
    text = str(exc).lower()
    if isinstance(exc.content, bytes):
        text += " " + exc.content.decode("utf-8", "replace").lower()
    return "collection" in text and any(p in text for p in _MISSING)


def is_not_found_error(exc: BaseException) -> bool:
    """True for Qdrant's "collection does not exist" answer.

    Only two shapes are recognised:

    * ``qdrant_client.http.exceptions.UnexpectedResponse`` with
      ``status_code == 404`` whose message or body mentions a missing
      collection: "collection" plus "doesn't exist", "does not exist",
      "not found" or the token "not_found" (case-insensitive). Both
      ``str(exc)`` and the decoded ``.content`` are checked.
    * a ``grpc.RpcError`` whose ``code()`` is ``NOT_FOUND`` — the gRPC
      status alone is proof, no collection text is required. ``code()``
      raising means False.

    Everything else is False: a plain ``Exception`` (even with collection
    text or "404" in it), an error without a status code, ``AssertionError``,
    ``ConnectionError``, a non-404 ``UnexpectedResponse``, and an object
    that merely carries a ``status_code`` attribute.

    When ``grpc`` is not installed, the gRPC check falls back to duck typing:
    any exception with a callable ``code()`` whose status name (or string
    form) is ``NOT_FOUND`` counts. When ``grpc`` IS importable, only real
    ``grpc.RpcError`` instances qualify.
    """
    return _is_grpc_not_found(exc) or _is_rest_not_found(exc)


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