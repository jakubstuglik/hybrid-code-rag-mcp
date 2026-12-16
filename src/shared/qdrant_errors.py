"""Helpers for handlers that swallow a failed Qdrant read."""

from __future__ import annotations

import re

from shared.log import log_debug, log_warn

_MISSING = ("not found", "doesn't exist", "does not exist", "not_found")
# The wording qdrant-client uses for a missing collection in local mode.
_LOCAL_NOT_FOUND = re.compile(r"Collection .+ not found", re.IGNORECASE)


def _mentions_missing_collection(text: str) -> bool:
    lowered = text.lower()
    return "collection" in lowered and any(p in lowered for p in _MISSING)


def _grpc_details_or_message(exc: BaseException) -> bool:
    parts = [str(exc)]
    details = getattr(exc, "details", None)
    if callable(details):
        try:
            raw = details()
        except Exception:  # noqa: BLE001  # a details() that raises fails the whole check
            return False
        if raw is not None:
            parts.append(raw if isinstance(raw, str) else str(raw))
    return _mentions_missing_collection(" ".join(parts))


def _is_grpc_not_found(exc: BaseException) -> bool:
    """True only for a gRPC ``NOT_FOUND`` that names a missing collection.

    The status alone is not proof: ``NOT_FOUND`` also means a missing point or
    payload. ``code()`` raising counts as False, and so does ``details()``
    raising. Empty or ``None`` details are not a proof either: only ``str(exc)``
    is then checked, and it must name a missing collection.

    When ``grpc`` is not installed the check falls back to duck typing: any
    exception with a callable ``code()`` whose status name (or string form) is
    ``NOT_FOUND`` counts, under the same collection-text rule.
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
        if not (getattr(status, "name", None) == "NOT_FOUND" or str(status) == "NOT_FOUND"):
            return False
        return _grpc_details_or_message(exc)
    if not isinstance(exc, grpc.RpcError):
        return False
    try:
        if exc.code() != grpc.StatusCode.NOT_FOUND:
            return False
    except Exception:  # noqa: BLE001  # a code() that raises means "not NOT_FOUND"
        return False
    return _grpc_details_or_message(exc)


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
    text = str(exc)
    if isinstance(exc.content, bytes):
        text += " " + exc.content.decode("utf-8", "replace")
    return _mentions_missing_collection(text)


def _is_local_not_found(exc: BaseException) -> bool:
    """True only for qdrant-client's local-mode "missing collection" ValueError.

    The whole message must be ``Collection <name> not found``, case-insensitive,
    with nothing before or after it. A name is required, a trailing period or any
    extra text is not enough, and another exception type with the same text is
    not enough.
    """
    return isinstance(exc, ValueError) and _LOCAL_NOT_FOUND.fullmatch(str(exc)) is not None


def is_not_found_error(exc: BaseException) -> bool:
    """True for Qdrant's "collection does not exist" answer.

    Three shapes are recognised:

    * ``qdrant_client.http.exceptions.UnexpectedResponse`` with
      ``status_code == 404`` whose message or body mentions a missing
      collection: "collection" plus "doesn't exist", "does not exist",
      "not found" or the token "not_found" (case-insensitive). Both
      ``str(exc)`` and the decoded ``.content`` are checked.
    * a gRPC ``NOT_FOUND`` whose ``details()`` and/or ``str(exc)`` mentions a
      missing collection, with the same "collection" plus wording rule as the
      REST check. The ``NOT_FOUND`` status alone is not proof, because it also
      means a missing point or payload. ``code()`` raising is False, and so is
      ``details()`` raising — no fallback to ``str(exc)`` then. Empty or
      ``None`` details are not proof either: only ``str(exc)`` is checked.
      ``UNAVAILABLE``, ``PERMISSION_DENIED``, ``INTERNAL`` and any other status
      are False even when the text talks about a collection.
    * the ``ValueError`` qdrant-client raises for a missing collection in local
      mode (``":memory:"`` or ``path=``): the full message
      ``Collection <name> not found``, case-insensitive. It is recognised
      narrowly so that ``log_unreadable`` logs DEBUG for the normal empty-index
      case instead of WARN, and so that ``clear_collection_and_local_files``,
      which catches ``Exception``, still deletes the local files. The two
      callers that catch only ``UnexpectedResponse``
      (``regenerate_manifest_qdrant`` and the ``get_collection`` block in
      ``index_rag.py``) are not affected: a local ``ValueError`` never reaches
      ``is_not_found_error`` there and those handlers are not widened.

    Everything else is False: a plain ``ValueError`` or ``Exception`` with any
    other text (even with collection wording), an error without a status code,
    ``AssertionError``, ``ConnectionError``, a non-404 ``UnexpectedResponse``,
    and an object that merely carries a ``status_code`` attribute.

    When ``grpc`` is not installed, the gRPC check falls back to duck typing:
    any exception with a callable ``code()`` whose status name (or string
    form) is ``NOT_FOUND`` counts, under the same collection-text rule. When
    ``grpc`` IS importable, only real ``grpc.RpcError`` instances qualify.
    """
    if _is_local_not_found(exc):
        return True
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
