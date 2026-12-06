# SPDX-License-Identifier: Apache-2.0
"""_ensure_full_provenance must never stamp onnx onto a pre-ONNX collection."""

from __future__ import annotations

import sys
from pathlib import Path

from qdrant_client import QdrantClient, models

_ROOT = Path(__file__).resolve().parents[1]
_SRC = _ROOT / "src"
for _p in (str(_ROOT / "src_test"), str(_SRC), str(_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from _index_rag_loader import load_index_rag, make_fake_config  # noqa: E402  # sys.path is set up above
from shared import index_meta as im  # noqa: E402  # sys.path is set up above

DIM = 8


class _Embed:
    def get_query_embedding(self, text: str):
        return [0.1] * DIM

    def get_text_embedding(self, text: str):
        return [0.1] * DIM


def _client():
    c = QdrantClient(":memory:")
    c.create_collection(
        "unit_test_collection",
        vectors_config=models.VectorParams(size=DIM, distance=models.Distance.COSINE),
    )
    return c


def _mod(tmp_path, **kw):
    cfg = make_fake_config(tmp_path, **kw)
    return load_index_rag(cfg)


def _add_point(client):
    client.upsert(
        collection_name="unit_test_collection",
        points=[
            models.PointStruct(
                id="aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
                vector=[0.1] * DIM,
                payload={"branch": "main", "file_path": "a.py"},
            )
        ],
    )


def test_ensure_full_provenance_does_not_stamp_onnx_on_legacy_points(tmp_path, monkeypatch):
    mod = _mod(tmp_path, USE_TEI=False, EMBED_BACKEND="onnx")
    monkeypatch.setattr(mod, "get_embed_model", lambda **kw: _Embed())
    client = _client()
    _add_point(client)
    mod._ensure_full_provenance(client)
    stored, legacy = im.read_provenance(client, "unit_test_collection")
    assert stored is None
    assert legacy is None


def test_ensure_full_provenance_stamps_onnx_on_empty_collection(tmp_path, monkeypatch):
    mod = _mod(tmp_path, USE_TEI=False, EMBED_BACKEND="onnx")
    monkeypatch.setattr(mod, "get_embed_model", lambda **kw: _Embed())
    client = _client()
    mod._ensure_full_provenance(client)
    stored, legacy = im.read_provenance(client, "unit_test_collection")
    assert stored is not None
    assert stored["embed_backend"] == "onnx"
    assert legacy == "onnx"


def test_ensure_full_provenance_still_backfills_tei_on_legacy_points(tmp_path, monkeypatch):
    mod = _mod(tmp_path, USE_TEI=True)
    monkeypatch.setattr(mod, "get_embed_model", lambda **kw: _Embed())
    client = _client()
    _add_point(client)
    mod._ensure_full_provenance(client)
    stored, legacy = im.read_provenance(client, "unit_test_collection")
    assert stored is not None
    assert stored["embed_backend"] == "tei"
