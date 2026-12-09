# Copyright 2025-2026 Jakub Stuglik
# SPDX-License-Identifier: Apache-2.0

"""Missing-collection handling in ``index_rag`` goes through ``is_not_found_error``.

``regenerate_manifest_qdrant`` and ``_perform_refresh_qdrant_impl`` treat a
missing collection as a normal state (empty manifest / create the collection)
and re-raise every other Qdrant failure. Both used to match the error text
themselves; they now share ``shared.qdrant_errors.is_not_found_error``.
Qdrant, embedding and the readers are faked.
"""

from __future__ import annotations

import types

import httpx
import pytest
from qdrant_client.http.exceptions import UnexpectedResponse

from src_test._index_rag_loader import (
    FakeQdrantClient,
    install_refresh_fakes,
    load_index_rag,
    make_fake_config,
)


def _response(status: int, body: str, reason: str = "Not Found") -> UnexpectedResponse:
    return UnexpectedResponse(
        status_code=status,
        reason_phrase=reason,
        content=body.encode("utf-8"),
        headers=httpx.Headers(),
    )


_MISSING_COLLECTION = '{"status":{"error":"Not found: Collection `c` doesn\'t exist!"}}'

# Messages ``is_not_found_error`` accepts with a 404.
NOT_FOUND_ERRORS = [
    pytest.param(_response(404, _MISSING_COLLECTION), id="404-qdrant-wording"),
    pytest.param(_response(404, '{"status":{"error":"Collection `c` does not exist"}}'), id="404-does-not-exist"),
    pytest.param(_response(404, '{"status":{"error":"collection NOT_FOUND"}}'), id="404-not_found-token"),
    pytest.param(_response(404, "COLLECTION NOT FOUND"), id="404-upper-case"),
]

# Failures that must not be mistaken for a missing collection.
OTHER_ERRORS = [
    pytest.param(_response(404, "<html>Not Found</html>"), id="bare-404-proxy-page"),
    pytest.param(_response(500, _MISSING_COLLECTION, "Internal Server Error"), id="500-with-missing-text"),
    pytest.param(_response(401, "Unauthorized", "Unauthorized"), id="401"),
    pytest.param(_response(503, "Service Unavailable", "Service Unavailable"), id="503"),
    pytest.param(_response(404, '{"status":{"error":"Not found: Point 5"}}'), id="404-other-object"),
]


@pytest.fixture
def env(tmp_path, monkeypatch):
    cfg = make_fake_config(tmp_path)
    mod = load_index_rag(cfg)
    return types.SimpleNamespace(mod=mod, cfg=cfg, tmp=tmp_path, mp=monkeypatch)


class _ScrollClient:
    """Fake whose ``scroll`` raises *exc* (or returns no points)."""

    def __init__(self, exc: BaseException | None = None) -> None:
        self.exc = exc
        self.scroll_calls = 0

    def scroll(self, **kwargs):
        self.scroll_calls += 1
        if self.exc is not None:
            raise self.exc
        return [], None


def _regenerate(env, client):
    saved: list[dict] = []
    logs: list[str] = []
    env.mp.setattr(env.mod, "get_qdrant_client", lambda cfg: client)
    env.mp.setattr(env.mod, "save_manifest", lambda m: saved.append(m))
    env.mp.setattr(env.mod, "log", lambda msg="": logs.append(str(msg)))
    return saved, logs


class TestRegenerateManifestNotFound:
    @pytest.mark.parametrize("exc", NOT_FOUND_ERRORS)
    def test_missing_collection_saves_an_empty_manifest(self, env, exc):
        client = _ScrollClient(exc)
        saved, logs = _regenerate(env, client)
        assert env.mod.regenerate_manifest_qdrant() is None
        assert saved == [{"files": {}}]
        assert client.scroll_calls == 1
        assert any("unit_test_collection" in m and "not found" in m for m in logs)

    @pytest.mark.parametrize("exc", OTHER_ERRORS)
    def test_other_qdrant_errors_are_re_raised(self, env, exc):
        saved, _ = _regenerate(env, _ScrollClient(exc))
        with pytest.raises(UnexpectedResponse) as caught:
            env.mod.regenerate_manifest_qdrant()
        assert caught.value is exc
        assert saved == []

    def test_non_qdrant_errors_are_not_swallowed(self, env):
        saved, _ = _regenerate(env, _ScrollClient(ConnectionError("down")))
        with pytest.raises(ConnectionError):
            env.mod.regenerate_manifest_qdrant()
        assert saved == []

    def test_existing_empty_collection_still_saves_an_empty_manifest(self, env):
        client = _ScrollClient()
        saved, _ = _regenerate(env, client)
        env.mod.regenerate_manifest_qdrant()
        assert saved == [{"files": {}}]
        assert client.scroll_calls == 1


class _MissingCollectionClient(FakeQdrantClient):
    """``get_collection`` fails with *exc*; creating the collection is recorded."""

    def __init__(self, exc: BaseException) -> None:
        super().__init__()
        self.exc = exc
        self.created: list[dict] = []

    def get_collection(self, collection_name: str):
        raise self.exc

    def create_collection(self, **kwargs):
        self.created.append(kwargs)


EMPTY_ACTIONS = {"add": [], "modify": [], "delete": []}


class _FakeEmbed:
    def get_text_embedding(self, text):
        return [0.1, 0.2, 0.3]


def _refresh(env, client):
    install_refresh_fakes(env.mod, env.mp, client)
    env.mp.setattr(env.mod, "get_embed_model", lambda **kw: _FakeEmbed())
    steps: list[str] = []
    env.mp.setattr(env.mod, "ensure_symbol_payload_index", lambda c: steps.append("symbol-index"))
    env.mp.setattr(env.mod, "ensure_file_path_payload_index", lambda c: steps.append("file-index"))
    env.mp.setattr(env.mod, "_write_new_collection_provenance", lambda c, m, d: steps.append(f"provenance-{d}"))
    env.mp.setattr(env.mod, "save_manifest", lambda m: None)
    env.mp.setattr(env.mod, "get_current_file_states", lambda: {})
    return steps


class TestPerformRefreshNotFound:
    @pytest.mark.parametrize("exc", NOT_FOUND_ERRORS)
    def test_missing_collection_is_created(self, env, exc):
        client = _MissingCollectionClient(exc)
        steps = _refresh(env, client)
        result = env.mod.perform_refresh_qdrant(EMPTY_ACTIONS, {"files": {}}, file_states={})
        assert result is True
        assert len(client.created) == 1
        assert client.created[0]["collection_name"] == "unit_test_collection"
        assert client.created[0]["vectors_config"].size == 3  # the faked embedder's dimension
        assert steps == ["symbol-index", "file-index", "provenance-3"]

    def test_missing_collection_in_hybrid_mode_gets_named_dense_and_sparse_vectors(self, tmp_path, monkeypatch):
        cfg = make_fake_config(tmp_path, INDEXING_MODE="hybrid")
        mod = load_index_rag(cfg)
        env = types.SimpleNamespace(mod=mod, cfg=cfg, tmp=tmp_path, mp=monkeypatch)
        client = _MissingCollectionClient(_response(404, _MISSING_COLLECTION))
        _refresh(env, client)
        import qdrant.vector_store as vector_store

        monkeypatch.setattr(vector_store, "get_sparse_encoder", lambda **kw: (lambda texts: []))
        mod.perform_refresh_qdrant(EMPTY_ACTIONS, {"files": {}}, file_states={})
        created = client.created[0]
        assert set(created["vectors_config"]) == {"text-dense"}
        assert set(created["sparse_vectors_config"]) == {"text-sparse-new"}

    @pytest.mark.parametrize("exc", OTHER_ERRORS)
    def test_other_qdrant_errors_are_re_raised_and_nothing_is_created(self, env, exc):
        client = _MissingCollectionClient(exc)
        steps = _refresh(env, client)
        with pytest.raises(UnexpectedResponse) as caught:
            env.mod.perform_refresh_qdrant(EMPTY_ACTIONS, {"files": {}}, file_states={})
        assert caught.value is exc
        assert client.created == []
        assert steps == []

    def test_existing_collection_is_left_alone(self, env):
        client = FakeQdrantClient()
        steps = _refresh(env, client)
        client.create_collection = lambda **kw: pytest.fail("existing collection must not be recreated")
        assert env.mod.perform_refresh_qdrant(EMPTY_ACTIONS, {"files": {}}, file_states={}) is True
        assert steps == []
