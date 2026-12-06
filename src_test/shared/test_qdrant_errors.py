# SPDX-License-Identifier: Apache-2.0
"""A failed Qdrant read that a handler turns into a default must be visible."""

from __future__ import annotations

import io

import pytest

import shared.log as log_module
from shared.index_meta import (
    collection_has_points,
    collection_vector_params,
    read_collection_metadata,
)
from shared.qdrant_errors import is_not_found_error, log_unreadable
from qdrant.vector_store import detect_collection_mode


class _NotFound(Exception):
    status_code = 404


@pytest.fixture
def out(monkeypatch):
    buf = io.StringIO()
    original = log_module._stream
    log_module._stream = buf
    monkeypatch.delenv("HCR_DEBUG", raising=False)
    yield buf
    log_module._stream = original


class _Client:
    def __init__(self, exc):
        self._exc = exc

    def get_collection(self, collection_name):
        raise self._exc


class TestIsNotFound:
    def test_status_code_needs_collection_wording(self):
        assert is_not_found_error(_NotFound("Not found: Collection `c` doesn't exist!"))
        assert not is_not_found_error(_NotFound("x"))
        assert not is_not_found_error(_NotFound("404 Not Found"))

    def test_text(self):
        assert is_not_found_error(Exception("Collection `c` doesn't exist!"))
        assert is_not_found_error(Exception("Not found: Collection c"))

    def test_other_errors(self):
        assert not is_not_found_error(ConnectionError("connection refused"))
        assert not is_not_found_error(Exception("timeout"))


class TestLogUnreadable:
    def test_not_found_is_silent_by_default(self, out):
        log_unreadable("Could not read c", _NotFound("Not found: Collection `c` doesn't exist!"))
        assert out.getvalue() == ""

    def test_not_found_shows_with_debug(self, out, monkeypatch):
        monkeypatch.setenv("HCR_DEBUG", "1")
        log_unreadable("Could not read c", _NotFound("Not found: Collection `c` doesn't exist!"))
        assert "[DEBUG] Could not read c: collection not found" in out.getvalue()

    def test_other_errors_warn(self, out):
        log_unreadable("Could not read c", ConnectionError("connection refused"))
        assert "[WARN] Could not read c: connection refused" in out.getvalue()

    def test_bare_http_404_warns(self, out):
        log_unreadable("Could not read c", _NotFound("404 Not Found"))
        assert "[WARN]" in out.getvalue()


class TestDecisionHandlers:
    """Return values stay as before; only the logging differs."""

    def test_has_points_false_and_warns_when_qdrant_is_down(self, out):
        assert collection_has_points(_Client(ConnectionError("down")), "c") is False
        assert "[WARN]" in out.getvalue()

    def test_has_points_false_and_quiet_for_a_new_collection(self, out):
        assert collection_has_points(_Client(_NotFound("Not found: Collection `c` doesn't exist!")), "c") is False
        assert out.getvalue() == ""

    def test_vector_params_none_and_warns(self, out):
        assert collection_vector_params(_Client(ConnectionError("down")), "c") is None
        assert "[WARN]" in out.getvalue()

    def test_collection_metadata_none_and_warns(self, out):
        assert read_collection_metadata(_Client(ConnectionError("down")), "c") is None
        assert "[WARN]" in out.getvalue()

    def test_collection_mode_unknown_and_warns(self, out):
        assert detect_collection_mode(_Client(ConnectionError("down")), "c") == "unknown"
        assert "[WARN]" in out.getvalue()

    def test_collection_mode_unknown_and_quiet_for_a_new_collection(self, out):
        assert detect_collection_mode(_Client(_NotFound("Not found: Collection `c` doesn't exist!")), "c") == "unknown"
        assert out.getvalue() == ""
