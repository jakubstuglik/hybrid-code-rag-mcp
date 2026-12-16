# SPDX-License-Identifier: Apache-2.0
"""Index state, tombstones and embedding provenance stored in Qdrant.

Uses qdrant-client's in-memory mode (supports collection metadata) and a
wrapper that emulates a server without collection metadata.
"""

from __future__ import annotations

import hashlib
import math
import sys
import threading
import types
from pathlib import Path

from unittest.mock import patch

import pytest

_SRC = Path(__file__).resolve().parents[2] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from qdrant_client import QdrantClient, models  # noqa: E402  # sys.path is set up above

from shared import index_meta as im  # noqa: E402  # sys.path is set up above
from shared.branch_dedup import build_branch_filter  # noqa: E402  # sys.path is set up above

DIM = 8


class FakeEmbed:
    """Deterministic embedding model: a hash of seed + text."""

    def __init__(self, dim: int = DIM, seed: str = "model-a", served: str | None = None):
        self.dim = dim
        self.seed = seed
        self.served = served
        self.calls = 0

    def get_query_embedding(self, text: str):
        self.calls += 1
        digest = hashlib.sha256(f"{self.seed}|{text}".encode()).digest()
        raw = [(digest[i % len(digest)] - 127.5) / 127.5 for i in range(self.dim)]
        norm = math.sqrt(sum(x * x for x in raw)) or 1.0
        return [x / norm for x in raw]

    def served_model_name(self):
        return self.served


class Noisy(FakeEmbed):
    """Same model as FakeEmbed plus a small perturbation (other precision)."""

    def __init__(self, eps: float, **kw):
        super().__init__(**kw)
        self.eps = eps

    def get_query_embedding(self, text: str):
        vec = super().get_query_embedding(text)
        return [x + (self.eps if i % 2 else -self.eps) for i, x in enumerate(vec)]


class NoMetadataClient:
    """Proxy for a Qdrant server without collection metadata support.

    mode="reject": update_collection(metadata=...) raises;
    mode="ignore": accepted but never stored (get_collection hides it).
    """

    def __init__(self, inner: QdrantClient, mode: str = "reject"):
        self._inner = inner
        self._mode = mode

    def update_collection(self, collection_name, metadata=None, **kw):
        if metadata is not None and self._mode == "reject":
            raise RuntimeError("Unknown field 'metadata'")
        if kw:
            return self._inner.update_collection(collection_name=collection_name, **kw)
        return True

    def get_collection(self, collection_name):
        info = self._inner.get_collection(collection_name=collection_name)
        info.config.metadata = None
        return info

    def __getattr__(self, name):
        return getattr(self._inner, name)


def _cfg(**kw):
    values = dict(
        MODEL_NAME="org/model-a",
        EMBEDDING_QUANT=None,
        EMBED_QUERY_PREFIX=None,
        EMBED_TEXT_PREFIX=None,
        EMBED_TRUNCATE_DIM=None,
        SPARSE_MODEL_NAME="Qdrant/bm25",
        EMBED_BACKEND=None,
        USE_TEI=True,
        EMBEDDING_MODE=None,
    )
    values.update(kw)
    return types.SimpleNamespace(**values)


@pytest.fixture
def client():
    c = QdrantClient(":memory:")
    c.create_collection(
        "dense",
        vectors_config=models.VectorParams(size=DIM, distance=models.Distance.COSINE),
    )
    c.create_collection(
        "hybrid",
        vectors_config={"text-dense": models.VectorParams(size=DIM, distance=models.Distance.COSINE)},
        sparse_vectors_config={"text-sparse": models.SparseVectorParams()},
    )
    return c


def _add_chunk(client, name, pid, branch, file_path="a.py"):
    layout = im.collection_vector_params(client, name)
    vec = FakeEmbed().get_query_embedding(file_path)
    vector = {"text-dense": vec} if layout["names"] else vec
    client.upsert(
        collection_name=name,
        points=[models.PointStruct(id=pid, vector=vector, payload={"branch": branch, "file_path": file_path})],
    )


# ── Helpers ──────────────────────────────────────────────────────


def test_tombstone_ids_are_deterministic_and_distinct():
    assert im.tombstone_point_id("feat", 0, "ab") == im.tombstone_point_id("feat", 0, "ab")
    assert im.tombstone_point_id("feat", 0, "ab") != im.tombstone_point_id("feat", 1, "ab")
    assert im.tombstone_point_id("feat", 0, "ab") != im.tombstone_point_id("other", 0, "ab")
    assert im.tombstone_point_id("feat", 0, "ab") != im.tombstone_point_id("feat", 0, "cd")


def test_tombstone_ids_depend_on_per_point_and_legacy_call_is_stable():
    """Ids are a pure function of label, digest, per_point and part.

    ``tombstone_point_id(label, part, digest)`` (per_point omitted) stays the
    legacy id. Two series that differ only in per_point never share an id.
    """
    digest = "abcdef0123456789ffff"
    legacy = im.tombstone_point_id("feat", 0, digest)
    assert legacy == im.tombstone_point_id("feat", 0, digest, per_point=None)
    series_a = [im.tombstone_point_id("feat", i, digest, per_point=1000) for i in range(3)]
    series_b = [im.tombstone_point_id("feat", i, digest, per_point=900) for i in range(3)]
    assert series_a == [im.tombstone_point_id("feat", i, digest, per_point=1000) for i in range(3)]
    assert series_a[0] != series_a[1]
    assert set(series_a).isdisjoint(series_b)
    assert legacy not in series_a
    other_digest = "1234567890abcdef0000"
    assert im.tombstone_point_id("feat", 0, digest, per_point=1000) != im.tombstone_point_id(
        "feat", 0, other_digest, per_point=1000
    )
    recorded = {
        "tombstone_parts": 2,
        "tombstones_sha256": digest,
        "tombstone_per_point": 1000,
    }
    legacy_entry = {"tombstone_parts": 2, "tombstones_sha256": digest}
    assert im._part_ids("feat", recorded) == [
        im.tombstone_point_id("feat", i, digest, per_point=1000) for i in range(2)
    ]
    assert im._part_ids("feat", legacy_entry) == [
        im.tombstone_point_id("feat", i, digest) for i in range(2)
    ]


def _ids(client, name, label):
    doc, _ = im.read_index_state(client, name)
    return im._part_ids(label, doc["overlays"][label])


def test_chunk_tombstones_sorted_unique_and_bounded():
    parts = im.chunk_tombstones(["c", "a", "b", "a"], per_point=2)
    assert parts == [["a", "b"], ["c"]]
    assert im.chunk_tombstones([], per_point=5) == []
    with pytest.raises(ValueError):
        im.chunk_tombstones(["a"], per_point=0)


def test_vector_layout_unnamed_and_named(client):
    dense = im.collection_vector_params(client, "dense")
    assert dense["dimension"] == DIM and dense["names"] is None and not dense["hybrid"]
    assert dense["distance"].lower() == "cosine"
    hybrid = im.collection_vector_params(client, "hybrid")
    assert hybrid["names"] == ["text-dense"] and hybrid["hybrid"]
    assert im.collection_vector_params(client, "missing") is None


# ── Index state ──────────────────────────────────────────────────


def _doc(*labels):
    return {"collection": "dense", "indexed_files": 3, "repo_commits": {"r": {"commit": "abc"}},
            "overlays": {label: {"branch": label, "kind": "branch"} for label in labels}}


def test_old_collection_without_state(client):
    assert im.read_index_state(client, "dense") == (None, None)
    cache = im.IndexStateCache(lambda: client, "dense")
    assert cache.state() == (None, None)
    assert cache.tombstones("feat") is None  # caller falls back to the manifest


def test_publish_into_metadata(client):
    stats = im.publish_index_state(client, "dense", _doc("feat"), {"feat": ["x.py", "y.py"]})
    assert stats.target == im.SOURCE_METADATA
    assert stats.state_bytes > 0 and stats.tombstone_points_written == 1
    doc, source = im.read_index_state(client, "dense")
    assert source == im.SOURCE_METADATA
    assert doc["repo_commits"]["r"]["commit"] == "abc"
    entry = doc["overlays"]["feat"]
    assert entry["tombstone_count"] == 2 and entry["tombstone_parts"] == 1
    # The state point is not used when metadata works
    assert im.read_reserved_points(client, "dense", [im.STATE_POINT_ID]) == {}
    cache = im.IndexStateCache(lambda: client, "dense")
    assert cache.tombstones("feat") == ["x.py", "y.py"]
    assert cache.tombstones("not-indexed") == []


def test_metadata_patch_keeps_other_keys(client):
    client.update_collection(collection_name="dense", metadata={"owner_key": {"a": 1}})
    im.publish_index_state(client, "dense", _doc(), {})
    meta = im.read_collection_metadata(client, "dense")
    assert meta["owner_key"] == {"a": 1} and im.INDEX_STATE_KEY in meta


@pytest.mark.parametrize("mode", ["reject", "ignore"])
def test_fallback_without_metadata_support(client, mode):
    proxy = NoMetadataClient(client, mode)
    stats = im.publish_index_state(proxy, "hybrid", _doc("feat"), {"feat": ["d.py"]})
    assert stats.target == im.SOURCE_STATE_POINT
    doc, source = im.read_index_state(proxy, "hybrid")
    assert source == im.SOURCE_STATE_POINT
    assert doc["overlays"]["feat"]["tombstone_count"] == 1
    assert im.IndexStateCache(lambda: proxy, "hybrid").tombstones("feat") == ["d.py"]


def test_metadata_wins_over_stale_state_point(client):
    proxy = NoMetadataClient(client, "reject")
    im.publish_index_state(proxy, "dense", {**_doc(), "indexed_files": 1}, {})
    im.publish_index_state(client, "dense", {**_doc(), "indexed_files": 2}, {})
    doc, source = im.read_index_state(client, "dense")
    assert source == im.SOURCE_METADATA and doc["indexed_files"] == 2


def test_oversized_tombstones_split_shrink_and_remove(client):
    keys = [f"dir/file_{i:05d}.py" for i in range(2500)]
    stats = im.publish_index_state(client, "dense", _doc("big"), {"big": keys}, per_point=1000)
    assert stats.tombstone_points_written == 3
    doc, _ = im.read_index_state(client, "dense")
    assert doc["overlays"]["big"]["tombstone_parts"] == 3
    # The state document itself stays small: no keys in metadata
    assert stats.state_bytes < 2000
    cache = im.IndexStateCache(lambda: client, "dense", ttl_s=0)
    assert cache.tombstones("big") == sorted(keys)

    # Unchanged digest: nothing rewritten
    again = im.publish_index_state(client, "dense", _doc("big"), {"big": keys}, per_point=1000)
    assert again.tombstone_points_written == 0 and again.tombstone_points_deleted == 0

    # Shrink to one part: the new set is written next to the old one, then
    # the three old parts are deleted
    old_ids = _ids(client, "dense", "big")
    shrink = im.publish_index_state(client, "dense", _doc("big"), {"big": keys[:10]}, per_point=1000)
    assert shrink.tombstone_points_written == 1 and shrink.tombstone_points_deleted == 3
    assert im.read_reserved_points(client, "dense", old_ids) == {}
    new_ids = _ids(client, "dense", "big")
    assert len(new_ids) == 1 and list(im.read_reserved_points(client, "dense", new_ids)) == new_ids
    assert cache.tombstones("big") == sorted(keys[:10])

    # Overlay removed from config: all its parts deleted
    gone = im.publish_index_state(client, "dense", _doc(), {})
    assert gone.tombstone_points_deleted == 1
    assert im.read_reserved_points(client, "dense", new_ids) == {}
    assert cache.tombstones("big") == []


def test_reader_of_previous_document_keeps_its_tombstones(client):
    im.publish_index_state(client, "dense", _doc("feat"), {"feat": ["a"]})
    old_doc, _ = im.read_index_state(client, "dense")
    cache = im.IndexStateCache(lambda: client, "dense", ttl_s=0)
    assert cache.tombstones("feat") == ["a"]
    # Simulate the window after the new parts are written but before the
    # metadata switch: old parts still readable through the old document
    with patch.object(im, "delete_reserved_points"):
        im.publish_index_state(client, "dense", _doc("feat"), {"feat": ["a", "b"]})
    entry = {**old_doc["overlays"]["feat"], "label": "feat"}
    assert im.read_tombstones(client, "dense", entry) == ["a"]
    assert cache.tombstones("feat") == ["a", "b"]


def test_unreadable_parts_fall_back_to_previous_set(client):
    im.publish_index_state(client, "dense", _doc("feat"), {"feat": ["a"]})
    cache = im.IndexStateCache(lambda: client, "dense", ttl_s=0)
    assert cache.tombstones("feat") == ["a"]
    im.publish_index_state(client, "dense", _doc("feat"), {"feat": ["a", "b"]})
    im.delete_reserved_points(client, "dense", _ids(client, "dense", "feat"))
    assert cache.tombstones("feat") == ["a"]  # stale but complete


def test_missing_tombstone_part_raises_and_serving_falls_back(client):
    keys = [f"k{i}" for i in range(5)]
    im.publish_index_state(client, "dense", _doc("feat"), {"feat": keys}, per_point=2)
    im.delete_reserved_points(client, "dense", [_ids(client, "dense", "feat")[1]])
    cache = im.IndexStateCache(lambda: client, "dense")
    with pytest.raises(RuntimeError, match="missing"):
        cache.tombstones("feat")
    assert im.serving_tombstones(cache, "feat", lambda: ["from-manifest"]) == ["from-manifest"]


def test_serving_tombstones_prefers_qdrant(client):
    im.publish_index_state(client, "dense", _doc("feat"), {"feat": ["q.py"]})
    cache = im.IndexStateCache(lambda: client, "dense")
    assert im.serving_tombstones(cache, "feat", lambda: ["manifest.py"]) == ["q.py"]
    empty = im.IndexStateCache(lambda: client, "hybrid")  # nothing published
    assert im.serving_tombstones(empty, "feat", lambda: ["manifest.py"]) == ["manifest.py"]


_JOIN_S = 10


class _CountingClient:
    """In-memory client proxy that counts tombstone ``retrieve`` calls.

    Inner calls are serialized so the local Qdrant client is not entered
    from two threads. The count still goes up once per ``retrieve`` that
    reaches this proxy, which is what single-flight has to collapse.

    ``peer_target`` makes the first caller wait until that many retrieves
    have started (or ``_JOIN_S``). Callers are already inside ``tombstones``
    before this runs, and the first caller has not stored a cache entry yet,
    so an unfixed lookup lets every peer miss the cache. A single-flight
    lookup never reaches the target; the wait then times out and one read
    remains.
    """

    def __init__(self, inner, gate=None, peer_target=0):
        self._inner = inner
        self._io = threading.Lock()
        self._count_lock = threading.Lock()
        self.reads = 0
        self.gate = gate
        self.peer_target = peer_target
        self._peers = threading.Event()

    def retrieve(self, *args, **kwargs):
        with self._count_lock:
            self.reads += 1
            arrived = self.reads
            if self.peer_target and arrived >= self.peer_target:
                self._peers.set()
        # Every caller waits, not only the first: a later caller must not
        # store the cache while earlier peers are still missing it.
        if self.peer_target:
            if not self._peers.wait(timeout=_JOIN_S):
                # Single-flight: the other callers never reach retrieve.
                pass
        with self._io:
            result = self._inner.retrieve(*args, **kwargs)
        gate = self.gate
        if gate is not None and gate["arm"]:
            gate["arm"] = False
            gate["entered"].set()
            if not gate["release"].wait(timeout=_JOIN_S):
                raise TimeoutError("tombstone reader was not released")
        return result

    def __getattr__(self, name):
        target = getattr(self._inner, name)
        if not callable(target):
            return target

        def wrapped(*args, **kwargs):
            with self._io:
                return target(*args, **kwargs)

        return wrapped


def _overlay_keys(cache, via):
    if via == "tombstones":
        return cache.tombstones("feat")
    return im.serving_tombstones(cache, "feat", lambda: [])


@pytest.mark.parametrize("preload", [False, True])
@pytest.mark.parametrize("via", ["tombstones", "serving"])
def test_stale_state_within_ttl_serves_published_tombstones(client, preload, via):
    """A publish that deletes the cached series is visible inside the TTL.

    ``state()`` has already loaded digest D1. With or without that series
    sitting in the tombstone cache, the next lookup must return the new
    keys: not raise, not fall back to ``[]``, and not keep D1.
    """
    im.publish_index_state(client, "dense", _doc("feat"), {"feat": ["old.py"]})
    now = [0.0]
    cache = im.IndexStateCache(lambda: client, "dense", ttl_s=60, clock=lambda: now[0])
    doc, _ = cache.state()
    old_ids = im._part_ids("feat", doc["overlays"]["feat"])
    old_digest = doc["overlays"]["feat"]["tombstones_sha256"]
    if preload:
        assert cache.tombstones("feat") == ["old.py"]
    im.publish_index_state(client, "dense", _doc("feat"), {"feat": ["new.py"]})
    assert now[0] == 0.0  # still inside the state TTL
    assert im.read_reserved_points(client, "dense", old_ids) == {}
    fresh, _ = im.read_index_state(client, "dense")
    assert fresh["overlays"]["feat"]["tombstones_sha256"] != old_digest

    got = _overlay_keys(cache, via)
    assert got == ["new.py"]
    if via == "tombstones":
        got.append("extra.py")
        assert cache.tombstones("feat") == ["new.py"]


def test_slow_tombstone_reader_does_not_replace_newer_cache(client):
    """A reader that started on D1 must not store D1 after D2 is cached.

    The follow-up lookup is the probe: D2 is already cached, so it must
    not retrieve tombstone points again.
    """
    im.publish_index_state(client, "dense", _doc("feat"), {"feat": ["old.py"]})
    gate = {"arm": True, "entered": threading.Event(), "release": threading.Event()}
    proxy = _CountingClient(client, gate)
    now = [0.0]
    cache = im.IndexStateCache(lambda: proxy, "dense", ttl_s=10, clock=lambda: now[0])
    assert cache.state()[0]["overlays"]["feat"]["tombstones_sha256"]

    box = {}

    def slow():
        try:
            box["slow"] = cache.tombstones("feat")
        except Exception as exc:  # noqa: BLE001  # fail the test from the main thread
            box["slow_error"] = exc

    def fast():
        try:
            box["fast"] = cache.tombstones("feat")
        except Exception as exc:  # noqa: BLE001  # fail the test from the main thread
            box["fast_error"] = exc

    slow_thread = threading.Thread(target=slow, daemon=True)
    slow_thread.start()
    assert gate["entered"].wait(timeout=_JOIN_S), "slow reader did not reach retrieve"
    im.publish_index_state(client, "dense", _doc("feat"), {"feat": ["new.py"]})
    now[0] = 100.0  # state TTL expired; the fast reader must observe D2
    fast_thread = threading.Thread(target=fast, daemon=True)
    fast_thread.start()
    fast_thread.join(timeout=_JOIN_S)
    assert not fast_thread.is_alive(), "fast reader did not finish"
    assert "fast_error" not in box
    assert box["fast"] == ["new.py"]

    baseline = proxy.reads
    gate["release"].set()
    slow_thread.join(timeout=_JOIN_S)
    assert not slow_thread.is_alive(), "slow reader did not finish"
    assert "slow_error" not in box
    assert box["slow"] == ["old.py"]

    assert cache.tombstones("feat") == ["new.py"]
    assert proxy.reads == baseline, (
        f"newer tombstone cache was replaced: follow-up did {proxy.reads - baseline} reads"
    )


def test_concurrent_tombstone_lookup_is_single_flight(client):
    """One cold miss serves every waiter from a single tombstone read."""
    im.publish_index_state(client, "dense", _doc("feat"), {"feat": ["a.py", "b.py"]})
    proxy = _CountingClient(client, peer_target=8)
    cache = im.IndexStateCache(lambda: proxy, "dense", ttl_s=30)
    original = cache.tombstones
    started = {"n": 0}
    started_lock = threading.Lock()
    all_started = threading.Event()

    def tombstones(label):
        # Every caller is inside the lookup before any of them can store.
        with started_lock:
            started["n"] += 1
            if started["n"] == 8:
                all_started.set()
        assert all_started.wait(timeout=_JOIN_S), "lookups did not start together"
        return original(label)

    cache.tombstones = tombstones
    results = [None] * 8
    errors = []

    def work(index):
        try:
            results[index] = cache.tombstones("feat")
        except Exception as exc:  # noqa: BLE001  # reported from the main thread
            errors.append(exc)

    threads = [threading.Thread(target=work, args=(i,), daemon=True) for i in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=_JOIN_S + 5)
        assert not thread.is_alive(), "tombstone reader did not finish"
    assert errors == []
    assert results == [["a.py", "b.py"]] * 8
    results[0].append("z.py")
    assert results[1] == ["a.py", "b.py"]
    assert proxy.reads == 1, f"tombstone points were read {proxy.reads} times"


def test_digest_mismatch_raises(client):
    im.publish_index_state(client, "dense", _doc("feat"), {"feat": ["a", "b"]})
    doc, _ = im.read_index_state(client, "dense")
    pid = _ids(client, "dense", "feat")[0]
    im.write_reserved_point(client, "dense", pid, {im.TOMBSTONES_KEY: {"keys": ["a"]}})
    entry = {**doc["overlays"]["feat"], "label": "feat"}
    with pytest.raises(RuntimeError, match="digest"):
        im.read_tombstones(client, "dense", entry)


# ── Tombstone publish: per_point changes, interrupted publishes (H19–H21) ──


def _tomb_points(client, name="dense"):
    return set(im.tombstone_point_ids_in_collection(client, name))


def _referenced(client, name="dense"):
    doc, _ = im.read_index_state(client, name)
    return {pid for label, e in (doc["overlays"] or {}).items() for pid in im._part_ids(label, e)}


def _fresh_read(client, label, name="dense"):
    """What a newly started serving-only MCP server reads."""
    return im.IndexStateCache(lambda: client, name, ttl_s=0).tombstones(label)


_KEYS = [f"src/f{i:05d}.py" for i in range(2500)]


@pytest.mark.parametrize("first,second", [(1000, 2000), (2000, 1000), (1000, 900), (1000, 1), (1, 5000)])
def test_per_point_change_with_same_set_keeps_the_series(client, first, second):
    """Same tombstones under another per_point stay a complete series.

    Readers see every key, no unreferenced part is left behind, and a second
    run with the same settings writes and deletes nothing.
    """
    im.publish_index_state(client, "dense", _doc("feat"), {"feat": _KEYS}, per_point=first)
    assert _fresh_read(client, "feat") == _KEYS
    im.publish_index_state(client, "dense", _doc("feat"), {"feat": _KEYS}, per_point=second)
    assert _fresh_read(client, "feat") == _KEYS
    assert _tomb_points(client) == _referenced(client)
    # The next run with the same settings changes nothing and stays complete
    again = im.publish_index_state(client, "dense", _doc("feat"), {"feat": _KEYS}, per_point=second)
    assert again.tombstone_points_written == 0 and again.tombstone_points_deleted == 0
    assert _fresh_read(client, "feat") == _KEYS


def test_per_point_change_writes_a_disjoint_series(client):
    """Another per_point is a different series, not a shorter prefix of the old ids.

    2500 keys at 1000 per point are 3 parts; at 2000 per point, 2 parts.
    All 3 old points are deleted after the switch. None of them is reused.
    """
    im.publish_index_state(client, "dense", _doc("feat"), {"feat": _KEYS}, per_point=1000)
    old = _ids(client, "dense", "feat")
    assert len(old) == 3
    stats = im.publish_index_state(client, "dense", _doc("feat"), {"feat": _KEYS}, per_point=2000)
    assert stats.tombstone_points_written == 2 and stats.tombstone_points_deleted == 3
    new = _ids(client, "dense", "feat")
    assert len(new) == 2 and set(new).isdisjoint(old)
    assert im.read_reserved_points(client, "dense", old) == {}
    doc, _ = im.read_index_state(client, "dense")
    assert doc["overlays"]["feat"]["tombstone_per_point"] == 2000
    assert _tomb_points(client) == _referenced(client)
    assert _fresh_read(client, "feat") == _KEYS


def test_reader_of_previous_document_during_per_point_change(client):
    im.publish_index_state(client, "dense", _doc("feat"), {"feat": _KEYS}, per_point=1000)
    old_doc, _ = im.read_index_state(client, "dense")
    old_ids = _ids(client, "dense", "feat")
    old_payloads = im.read_reserved_points(client, "dense", old_ids)
    with patch.object(im, "delete_reserved_points"):  # the window before the cleanup
        im.publish_index_state(client, "dense", _doc("feat"), {"feat": _KEYS}, per_point=2000)
    # The previous document's points are not rewritten while the new series is stored.
    assert im.read_reserved_points(client, "dense", old_ids) == old_payloads
    entry = {**old_doc["overlays"]["feat"], "label": "feat"}
    assert im.read_tombstones(client, "dense", entry) == _KEYS


@pytest.mark.parametrize(
    "n_keys,second",
    [(1000, 900), (5, 1)],
)
def test_interrupted_per_point_change_keeps_the_live_series(client, n_keys, second):
    """H21: a publisher that dies after writing the other per_point series,
    and before the document switch, must not destroy the live parts.

    A smaller per_point writes more parts. On the old id scheme those writes
    reuse the live ids, so a reader of the still-live document concatenates
    a torn split and the digest check fails.
    """
    keys = [f"src/f{i:04d}.py" for i in range(n_keys)]
    im.publish_index_state(client, "dense", _doc("feat"), {"feat": keys}, per_point=1000)
    old_doc, _ = im.read_index_state(client, "dense")
    with patch.object(im, "write_collection_metadata", side_effect=RuntimeError("killed")):
        with pytest.raises(RuntimeError, match="killed"):
            im.publish_index_state(
                client, "dense", _doc("feat"), {"feat": keys}, per_point=second
            )
    live, _ = im.read_index_state(client, "dense")
    assert live["overlays"]["feat"]["tombstone_parts"] == old_doc["overlays"]["feat"][
        "tombstone_parts"
    ]
    entry = {**old_doc["overlays"]["feat"], "label": "feat"}
    assert im.read_tombstones(client, "dense", entry) == keys
    assert _fresh_read(client, "feat") == keys
    orphans = _tomb_points(client) - _referenced(client)
    stats = im.publish_index_state(client, "dense", _doc("feat"), {"feat": keys}, per_point=1000)
    assert stats.tombstone_points_written == 0
    assert stats.tombstone_points_deleted == len(orphans)
    assert _tomb_points(client) == _referenced(client)
    assert _fresh_read(client, "feat") == keys


def test_legacy_document_is_readable_and_migrated(client):
    """A document with no tombstone_per_point names the legacy ids.

    The next publish writes a new-scheme series, switches the document and
    deletes the legacy parts (including a stray legacy orphan).
    """
    keys = ["src/f001.py", "src/f002.py", "src/f003.py"]
    per_point = 2
    parts = im.chunk_tombstones(keys, per_point=per_point)
    digest = im.tombstones_digest(keys)
    legacy_ids = []
    for i, chunk in enumerate(parts):
        pid = im.tombstone_point_id("feat", i, digest)
        legacy_ids.append(pid)
        im.write_reserved_point(
            client,
            "dense",
            pid,
            {im.TOMBSTONES_KEY: {
                "overlay": "feat", "part": i, "parts": len(parts),
                "sha256": digest, "keys": chunk,
            }},
        )
    stray = im.tombstone_point_id("feat", 9, digest)
    im.write_reserved_point(
        client,
        "dense",
        stray,
        {im.TOMBSTONES_KEY: {
            "overlay": "feat", "part": 9, "parts": len(parts),
            "sha256": digest, "keys": ["src/stray.py"],
        }},
    )
    entry = {
        "branch": "feat",
        "kind": "branch",
        "tombstone_count": len(keys),
        "tombstone_parts": len(parts),
        "tombstones_sha256": digest,
    }
    doc = _doc("feat")
    doc["overlays"]["feat"] = entry
    doc["schema"] = im.STATE_SCHEMA
    assert im.write_collection_metadata(client, "dense", {im.INDEX_STATE_KEY: doc})
    assert im.read_tombstones(client, "dense", {**entry, "label": "feat"}) == sorted(keys)
    assert _fresh_read(client, "feat") == sorted(keys)

    stats = im.publish_index_state(
        client, "dense", _doc("feat"), {"feat": keys}, per_point=per_point
    )
    assert stats.tombstone_points_written == len(parts)
    assert stats.tombstone_points_deleted == len(legacy_ids) + 1
    stored, _ = im.read_index_state(client, "dense")
    assert stored["overlays"]["feat"]["tombstone_per_point"] == per_point
    new_ids = _ids(client, "dense", "feat")
    assert set(new_ids).isdisjoint(legacy_ids)
    assert im.read_reserved_points(client, "dense", legacy_ids + [stray]) == {}
    assert _tomb_points(client) == _referenced(client)
    assert _fresh_read(client, "feat") == sorted(keys)

    again = im.publish_index_state(
        client, "dense", _doc("feat"), {"feat": keys}, per_point=per_point
    )
    assert again.tombstone_points_written == 0 and again.tombstone_points_deleted == 0


def test_unchanged_series_with_a_missing_part_is_rewritten(client):
    keys = [f"k{i}" for i in range(5)]
    im.publish_index_state(client, "dense", _doc("feat"), {"feat": keys}, per_point=2)
    ids = _ids(client, "dense", "feat")
    im.delete_reserved_points(client, "dense", [ids[1]])
    stats = im.publish_index_state(client, "dense", _doc("feat"), {"feat": keys}, per_point=2)
    assert stats.tombstone_points_written == 3 and stats.tombstone_points_deleted == 0
    assert _fresh_read(client, "feat") == keys


def test_series_lost_by_an_earlier_release_is_restored(client):
    """A document that names parts which are all gone (left by the H19 bug)
    is repaired by the next publish of the same set."""
    im.publish_index_state(client, "dense", _doc("feat"), {"feat": _KEYS}, per_point=2000)
    im.delete_reserved_points(client, "dense", _ids(client, "dense", "feat"))
    with pytest.raises(RuntimeError, match="missing"):
        _fresh_read(client, "feat")
    stats = im.publish_index_state(client, "dense", _doc("feat"), {"feat": _KEYS}, per_point=2000)
    assert stats.tombstone_points_written == 2
    assert _fresh_read(client, "feat") == _KEYS


def test_unchanged_check_rewrites_when_existence_cannot_be_checked(client):
    im.publish_index_state(client, "dense", _doc("feat"), {"feat": ["a"]})
    ids = _ids(client, "dense", "feat")

    class RetrieveDown(NoMetadataClient):
        def retrieve(self, *a, **kw):
            raise ConnectionError("down")

    assert im._missing_reserved_points(RetrieveDown(client), "dense", ids)
    assert not im._missing_reserved_points(client, "dense", [])
    assert not im._missing_reserved_points(client, "dense", ids)


@pytest.mark.parametrize("per_point", [1, 2, 1000])
def test_growing_and_shrinking_sets_leave_no_unreferenced_parts(client, per_point):
    sets = [["a"], ["a", "b", "c"], [], ["b"], ["a", "b", "c", "d", "e"], ["e"]]
    for keys in sets:
        im.publish_index_state(client, "dense", _doc("feat"), {"feat": keys}, per_point=per_point)
        assert _fresh_read(client, "feat") == sorted(keys)
        assert _tomb_points(client) == _referenced(client)


def test_publish_stopped_before_the_switch_leaves_no_orphan_for_good(client):
    """H20 (b): new parts written, then the run stops before the switch."""
    im.publish_index_state(client, "dense", _doc("feat"), {"feat": ["a.py", "b.py"]}, per_point=1)
    with patch.object(im, "write_collection_metadata", side_effect=KeyboardInterrupt("kill")):
        with pytest.raises(KeyboardInterrupt):
            im.publish_index_state(client, "dense", _doc("feat"), {"feat": ["a.py"]}, per_point=1)
    # Readers still see the previous, complete document
    assert _fresh_read(client, "feat") == ["a.py", "b.py"]
    assert len(_tomb_points(client)) == 3  # 2 referenced + 1 orphan
    stats = im.publish_index_state(client, "dense", _doc("feat"), {"feat": ["c.py"]}, per_point=1)
    assert stats.tombstone_points_deleted == 3
    assert _tomb_points(client) == _referenced(client)
    assert _fresh_read(client, "feat") == ["c.py"]


def test_cleanup_failed_after_the_switch_is_finished_by_the_next_publish(client):
    """H20 (a): the switch succeeded, deleting the old parts failed."""
    im.publish_index_state(client, "dense", _doc("feat"), {"feat": ["a.py", "b.py"]}, per_point=1)
    with patch.object(im, "delete_reserved_points", side_effect=RuntimeError("qdrant down")):
        with pytest.raises(RuntimeError):
            im.publish_index_state(client, "dense", _doc("feat"), {"feat": ["a.py"]}, per_point=1)
    assert _fresh_read(client, "feat") == ["a.py"]  # switched, complete
    assert len(_tomb_points(client)) == 3
    # Same set again: nothing to write, but the leftovers are deleted
    stats = im.publish_index_state(client, "dense", _doc("feat"), {"feat": ["a.py"]}, per_point=1)
    assert stats.tombstone_points_written == 0 and stats.tombstone_points_deleted == 2
    assert _tomb_points(client) == _referenced(client)


def test_failed_orphan_sweep_only_logs(client):
    im.publish_index_state(client, "dense", _doc("feat"), {"feat": ["a"]})
    with patch.object(im, "tombstone_point_ids_in_collection", side_effect=RuntimeError("scroll")):
        stats = im.publish_index_state(client, "dense", _doc("feat"), {"feat": ["b"]})
    assert stats.tombstone_points_deleted == 1  # the previous part, by id
    assert _fresh_read(client, "feat") == ["b"]


def test_other_overlays_and_other_points_are_untouched(client):
    _add_chunk(client, "dense", 1, "master", "a.py")
    _add_chunk(client, "dense", 2, "feat", "b.py")
    im.write_provenance(client, "dense", im.build_provenance(
        _cfg(), FakeEmbed(), im.collection_vector_params(client, "dense"), backend_family="tei"))
    many = [f"o{i}" for i in range(7)]
    im.publish_index_state(client, "dense", _doc("feat", "other"),
                           {"feat": ["x"], "other": many}, per_point=3)
    for keys, pp in ((["x", "y"], 3), (["x", "y"], 1), (["z"], 2)):
        im.publish_index_state(client, "dense", _doc("feat", "other"),
                               {"feat": keys, "other": many}, per_point=pp)
        assert _fresh_read(client, "feat") == sorted(keys)
        assert _fresh_read(client, "other") == many
        assert _tomb_points(client) == _referenced(client)
    # Chunks and the provenance sentinel survive every sweep
    assert {1, 2} <= {p.id for p in client.retrieve("dense", ids=[1, 2])}
    assert im.read_reserved_points(client, "dense", [im.PROVENANCE_POINT_ID])


def test_sweep_keeps_the_state_point_on_servers_without_metadata(client):
    proxy = NoMetadataClient(client)
    im.publish_index_state(proxy, "dense", _doc("feat"), {"feat": ["a", "b"]}, per_point=1)
    im.publish_index_state(proxy, "dense", _doc("feat"), {"feat": ["a"]}, per_point=1)
    doc, source = im.read_index_state(proxy, "dense")
    assert source == im.SOURCE_STATE_POINT
    assert im.read_tombstones(proxy, "dense", {**doc["overlays"]["feat"], "label": "feat"}) == ["a"]
    assert len(_tomb_points(client)) == 1


def test_tombstone_point_scan_pages_and_ignores_other_points(client):
    _add_chunk(client, "dense", 1, "master", "a.py")
    keys = [f"k{i}" for i in range(7)]
    im.publish_index_state(client, "dense", _doc("feat"), {"feat": keys}, per_point=1)
    ids = im.tombstone_point_ids_in_collection(client, "dense", page_size=2)
    assert sorted(ids) == sorted(_ids(client, "dense", "feat"))
    assert im.tombstone_point_ids_in_collection(client, "hybrid") == []


def test_state_cache_ttl_and_errors(client):
    now = [0.0]
    reads = []

    def client_fn():
        reads.append(1)
        return client

    cache = im.IndexStateCache(client_fn, "dense", ttl_s=10, clock=lambda: now[0])
    cache.state()
    cache.state()
    assert len(reads) == 1
    now[0] = 11
    cache.state()
    assert len(reads) == 2

    im.publish_index_state(client, "dense", _doc(), {})
    now[0] = 30
    assert cache.state()[0] is not None

    def broken():
        raise ConnectionError("down")

    cache._client_fn = broken
    now[0] = 50
    assert cache.state()[0] is not None  # keeps serving the last good state


def test_reserved_points_hidden_by_branch_filter(client):
    _add_chunk(client, "hybrid", 1, "master", "a.py")
    _add_chunk(client, "hybrid", 2, "feat", "b.py")
    im.publish_index_state(NoMetadataClient(client), "hybrid", _doc("feat"), {"feat": ["c.py"]})
    im.write_provenance(client, "hybrid", im.build_provenance(
        _cfg(), FakeEmbed(), im.collection_vector_params(client, "hybrid"), backend_family="tei"))
    flt = build_branch_filter(main_branch="master", feature_branch="feat")
    points, _ = client.scroll("hybrid", scroll_filter=flt, limit=100, with_payload=True)
    assert sorted(p.id for p in points) == [1, 2]
    # Reserved points carry the reserved branch label
    total, _ = client.scroll("hybrid", limit=100, with_payload=True)
    reserved = [p for p in total if (p.payload or {}).get("branch") == im.RESERVED_BRANCH]
    assert len(reserved) == 3  # state point, tombstone part, provenance sentinel


# ── Provenance ───────────────────────────────────────────────────


def _store(client, name="dense", cfg=None, model=None, family="tei"):
    cfg = cfg or _cfg()
    model = model or FakeEmbed()
    prov = im.build_provenance(cfg, model, im.collection_vector_params(client, name),
                               backend_family=family)
    im.write_provenance(client, name, prov)
    return prov


def test_provenance_roundtrip_and_metadata_summary(client):
    prov = _store(client, cfg=_cfg(EMBEDDING_QUANT="fp16"), model=FakeEmbed(served="org/model-a"))
    stored, legacy = im.read_provenance(client, "dense")
    assert legacy == "tei"
    assert stored["model_name"] == "org/model-a" and stored["quant"] == "fp16"
    assert stored["dimension"] == DIM and stored["distance"].lower() == "cosine"
    assert stored["served_model"] == "org/model-a"
    assert len(stored["fingerprint"]["vectors"]) == len(im.FINGERPRINT_TEXTS)
    meta = im.read_collection_metadata(client, "dense")[im.PROVENANCE_KEY]
    assert "vectors" not in meta["fingerprint"] and meta["model_name"] == prov["model_name"]
    lines = im.format_provenance(stored)
    assert any("org/model-a" in line and "fp16" in line for line in lines)


def test_provenance_from_metadata_when_sentinel_missing(client):
    _store(client)
    im.delete_reserved_points(client, "dense", [im.PROVENANCE_POINT_ID])
    stored, legacy = im.read_provenance(client, "dense")
    assert legacy is None and stored["model_name"] == "org/model-a"
    check = im.verify_provenance(stored, _cfg(), FakeEmbed(), im.collection_vector_params(client, "dense"))
    assert check.ok and any("fingerprint" in w for w in check.warnings)


def test_verify_same_setup_passes(client):
    stored = _store(client)
    check = im.verify_provenance(stored, _cfg(), FakeEmbed(), im.collection_vector_params(client, "dense"))
    assert check.ok, check.errors
    assert check.min_cosine == pytest.approx(1.0, abs=1e-5)


def test_verify_other_precision_passes(client):
    stored = _store(client)
    check = im.verify_provenance(stored, _cfg(), Noisy(1e-3), im.collection_vector_params(client, "dense"))
    assert check.ok and check.min_cosine > 0.99


@pytest.mark.parametrize(
    "cfg_kw, model, needle",
    [
        ({"MODEL_NAME": "org/other"}, None, "model name"),
        ({"EMBED_QUERY_PREFIX": "query: "}, None, "query prefix"),
        ({"EMBED_TEXT_PREFIX": "passage: "}, None, "document prefix"),
        ({"EMBED_TRUNCATE_DIM": 4}, None, "truncate dim"),
        ({}, FakeEmbed(seed="other-weights"), "fingerprint"),
        ({}, FakeEmbed(dim=DIM * 2), "dimension"),
    ],
)
def test_verify_mismatches_are_errors(client, cfg_kw, model, needle):
    stored = _store(client)
    check = im.verify_provenance(stored, _cfg(**cfg_kw), model or FakeEmbed(),
                                 im.collection_vector_params(client, "dense"))
    assert not check.ok
    assert any(needle in e for e in check.errors), check.errors


def test_verify_quant(client):
    stored = _store(client, cfg=_cfg(EMBEDDING_QUANT="fp16"))
    layout = im.collection_vector_params(client, "dense")
    bad = im.verify_provenance(stored, _cfg(EMBEDDING_QUANT="q8_0"), FakeEmbed(), layout)
    assert any("quantization" in e for e in bad.errors)
    same = im.verify_provenance(stored, _cfg(EMBEDDING_QUANT="FP16"), FakeEmbed(), layout)
    assert same.ok and not same.warnings
    one_side = im.verify_provenance(stored, _cfg(), FakeEmbed(), layout)
    assert one_side.ok and any("one side" in w for w in one_side.warnings)


def test_verify_sparse_model_on_hybrid(client):
    stored = _store(client, name="hybrid")
    layout = im.collection_vector_params(client, "hybrid")
    check = im.verify_provenance(stored, _cfg(SPARSE_MODEL_NAME="other/sparse"), FakeEmbed(), layout)
    assert any("sparse model" in e for e in check.errors)


def test_verify_without_model_only_warns(client):
    stored = _store(client)
    check = im.verify_provenance(stored, _cfg(), None, im.collection_vector_params(client, "dense"))
    assert check.ok and check.warnings


def test_verify_endpoint_failure_is_error(client):
    class Down(FakeEmbed):
        def get_query_embedding(self, text):
            raise ConnectionError("refused")

    stored = _store(client)
    check = im.verify_provenance(stored, _cfg(), Down(), im.collection_vector_params(client, "dense"))
    assert any("endpoint failed" in e for e in check.errors)


def test_fingerprint_threshold_config():
    assert im.fingerprint_min_cosine(_cfg()) == im.DEFAULT_FINGERPRINT_MIN_COSINE
    assert im.fingerprint_min_cosine(_cfg(EMBEDDING_FINGERPRINT_MIN_COSINE=0.5)) == 0.5
    with pytest.raises(ValueError):
        im.fingerprint_min_cosine(_cfg(EMBEDDING_FINGERPRINT_MIN_COSINE=1.5))


def test_threshold_controls_noisy_model(client):
    stored = _store(client)
    layout = im.collection_vector_params(client, "dense")
    strict = _cfg(EMBEDDING_FINGERPRINT_MIN_COSINE=0.999999)
    assert not im.verify_provenance(stored, strict, Noisy(0.05), layout).ok


def test_families_compatible():
    assert im.families_compatible("tei", "openai")
    assert im.families_compatible("openai", "tei")
    assert im.families_compatible("tei", "tei")
    assert im.families_compatible("onnx", "onnx")
    assert im.families_compatible(None, "pytorch")
    assert im.families_compatible(None, "tei")
    assert im.families_compatible(None, "openai")
    assert im.families_compatible(None, "onnx")
    assert im.families_compatible("onnx", None)
    assert im.families_compatible(None, "pytorch", collection_nonempty=True)
    assert im.families_compatible(None, "tei", collection_nonempty=True)
    assert im.families_compatible(None, "openai", collection_nonempty=True)
    assert not im.families_compatible(None, "onnx", collection_nonempty=True)
    assert im.can_backfill_provenance(None, "onnx", nonempty=False)
    assert not im.can_backfill_provenance(None, "onnx", nonempty=True)
    assert im.can_backfill_provenance(None, "tei", nonempty=True)
    assert im.can_backfill_provenance("onnx", "onnx", nonempty=True)
    assert not im.families_compatible("pytorch", "tei")
    assert not im.families_compatible("openai", "pytorch")
    assert not im.families_compatible("onnx", "tei")
    assert not im.families_compatible("tei", "onnx")
    assert not im.families_compatible("onnx", "pytorch")
    assert not im.families_compatible("pytorch", "onnx")
    assert not im.families_compatible("onnx", "openai")
    assert not im.families_compatible("openai", "onnx")


def test_verify_same_backend_family_is_ok(client):
    stored = _store(client, family="onnx", cfg=_cfg(EMBED_BACKEND="onnx", USE_TEI=False,
                                                    EMBED_MAX_SEQ_LENGTH=1024))
    check = im.verify_provenance(
        stored, _cfg(EMBED_BACKEND="onnx", USE_TEI=False, EMBED_MAX_SEQ_LENGTH=1024),
        FakeEmbed(), im.collection_vector_params(client, "dense"),
    )
    assert check.ok, check.errors
    tei = _store(client, name="hybrid", family="tei")
    assert im.verify_provenance(
        tei, _cfg(), FakeEmbed(), im.collection_vector_params(client, "hybrid"),
    ).ok


def test_verify_onnx_to_tei_and_tei_to_onnx_are_blocked(client):
    fix = "re-index with --clear, or switch the config back to the original backend"
    tei = _store(client, family="tei", cfg=_cfg(EMBED_MAX_SEQ_LENGTH=1024))
    to_onnx = im.verify_provenance(
        tei, _cfg(EMBED_BACKEND="onnx", USE_TEI=False, EMBED_MAX_SEQ_LENGTH=1024),
        FakeEmbed(), im.collection_vector_params(client, "dense"),
    )
    assert not to_onnx.ok
    assert any("backend family" in e and "tei" in e and "onnx" in e and fix in e for e in to_onnx.errors), to_onnx.errors
    onnx = _store(client, name="hybrid", family="onnx",
                  cfg=_cfg(EMBED_BACKEND="onnx", USE_TEI=False, EMBED_MAX_SEQ_LENGTH=1024))
    to_tei = im.verify_provenance(
        onnx, _cfg(USE_TEI=True, EMBED_MAX_SEQ_LENGTH=1024),
        FakeEmbed(), im.collection_vector_params(client, "hybrid"),
    )
    assert not to_tei.ok
    assert any("backend family" in e and "onnx" in e and "tei" in e and fix in e for e in to_tei.errors), to_tei.errors


def test_verify_missing_backend_family_is_legacy_ok(client):
    stored = _store(client, family="tei")
    stored.pop("embed_backend", None)
    # tei / pytorch / openai still work on a legacy record (master behaviour).
    assert im.verify_provenance(
        stored, _cfg(), FakeEmbed(), im.collection_vector_params(client, "dense"),
    ).ok
    assert im.verify_provenance(
        stored, _cfg(USE_TEI=False), FakeEmbed(), im.collection_vector_params(client, "dense"),
    ).ok
    # ONNX did not exist when this record was written.
    check = im.verify_provenance(
        stored, _cfg(EMBED_BACKEND="onnx", USE_TEI=False),
        FakeEmbed(), im.collection_vector_params(client, "dense"),
    )
    assert not check.ok
    assert any("backend family" in e and "onnx" in e and "legacy" in e
               and "re-index with --clear" in e for e in check.errors), check.errors


def test_verify_rejects_different_model_even_across_onnx_and_tei(client):
    stored = _store(client, family="tei")
    check = im.verify_provenance(
        stored, _cfg(EMBED_BACKEND="onnx", USE_TEI=False, MODEL_NAME="org/other"),
        FakeEmbed(), im.collection_vector_params(client, "dense"),
    )
    assert not check.ok
    assert any("model name" in e for e in check.errors)
    assert any("backend family" in e for e in check.errors)


def test_verify_max_length_and_pooling_when_stored(client):
    stored = _store(client, cfg=_cfg(EMBED_MAX_SEQ_LENGTH=1024, EMBED_POOLING="mean"))
    layout = im.collection_vector_params(client, "dense")
    bad_len = im.verify_provenance(stored, _cfg(EMBED_MAX_SEQ_LENGTH=4096), FakeEmbed(), layout)
    assert any("max length" in e for e in bad_len.errors)
    bad_pool = im.verify_provenance(stored, _cfg(EMBED_MAX_SEQ_LENGTH=1024, EMBED_POOLING="cls"), FakeEmbed(), layout)
    assert any("pooling" in e for e in bad_pool.errors)
    # Records written before these fields existed are not rejected.
    legacy = dict(stored)
    legacy.pop("max_length")
    legacy.pop("pooling")
    check = im.verify_provenance(legacy, _cfg(EMBED_MAX_SEQ_LENGTH=4096, EMBED_POOLING="cls"), FakeEmbed(), layout)
    assert check.ok, check.errors


# ── Serving startup check ────────────────────────────────────────


def test_serving_check_passes_and_logs(client):
    _store(client)
    lines = im.check_serving_provenance(client, "dense", _cfg(), FakeEmbed(served="org/model-a"))
    assert any("org/model-a" in line for line in lines)
    assert any("min cosine" in line for line in lines)


def test_serving_check_wrong_model_is_fatal(client):
    _store(client)
    with pytest.raises(im.ProvenanceMismatchError, match="model name"):
        im.check_serving_provenance(client, "dense", _cfg(MODEL_NAME="org/wrong"), FakeEmbed())
    with pytest.raises(im.ProvenanceMismatchError, match="fingerprint"):
        im.check_serving_provenance(client, "dense", _cfg(), FakeEmbed(seed="random"))


def test_serving_check_old_collection_warns_but_checks_dimension(client):
    lines = im.check_serving_provenance(client, "dense", _cfg(), FakeEmbed())
    assert "no embedding provenance" in lines[0]
    with pytest.raises(im.ProvenanceMismatchError, match="dimension"):
        im.check_serving_provenance(client, "dense", _cfg(), FakeEmbed(dim=DIM + 1))


def test_serving_check_legacy_sentinel_tei_vs_openai_passes(client):
    layout = im.collection_vector_params(client, "dense")
    im.write_reserved_point(client, "dense", im.PROVENANCE_POINT_ID,
                            {"embed_backend": "tei", "_provenance_sentinel": True}, layout)
    lines = im.check_serving_provenance(client, "dense", _cfg(EMBEDDING_MODE="remote"), FakeEmbed())
    assert "no embedding provenance" in lines[0]


def test_serving_check_legacy_tei_vs_onnx_is_fatal(client):
    layout = im.collection_vector_params(client, "dense")
    im.write_reserved_point(client, "dense", im.PROVENANCE_POINT_ID,
                            {"embed_backend": "tei", "_provenance_sentinel": True}, layout)
    with pytest.raises(im.ProvenanceMismatchError, match="backend family"):
        im.check_serving_provenance(client, "dense", _cfg(USE_TEI=False, EMBED_BACKEND="onnx"), FakeEmbed())


def test_serving_check_full_provenance_blocks_onnx_vs_tei(client):
    _store(client, family="onnx", cfg=_cfg(EMBED_BACKEND="onnx", USE_TEI=False))
    with pytest.raises(im.ProvenanceMismatchError, match="backend family"):
        im.check_serving_provenance(client, "dense", _cfg(), FakeEmbed())


def test_serving_check_legacy_nonempty_collection_blocks_onnx(client):
    _add_chunk(client, "dense", "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa", "main")
    with pytest.raises(im.ProvenanceMismatchError, match="backend family"):
        im.check_serving_provenance(
            client, "dense", _cfg(USE_TEI=False, EMBED_BACKEND="onnx"), FakeEmbed()
        )


def test_serving_check_empty_collection_allows_onnx(client):
    lines = im.check_serving_provenance(
        client, "dense", _cfg(USE_TEI=False, EMBED_BACKEND="onnx"), FakeEmbed()
    )
    assert "no embedding provenance" in lines[0]


def test_collection_has_points(client):
    assert not im.collection_has_points(client, "dense")
    _add_chunk(client, "dense", "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa", "main")
    assert im.collection_has_points(client, "dense")


def test_main_branch_from_state():
    assert im.main_branch_from_state(None) is None
    assert im.main_branch_from_state({"repo_commits": {}}) is None
    doc = {"repo_commits": {"b": {"main_branch": "develop"}, "a": {"main_branch": "main"}}}
    assert im.main_branch_from_state(doc) == "main"


def test_main_branch_from_state_strips_padding():
    """REGRESSION: a padded label must match the real branch name."""
    doc = {"repo_commits": {"a": {"main_branch": " master "}}}
    assert im.main_branch_from_state(doc) == "master"


def test_main_branch_from_state_skips_blank_labels():
    """A blank first repo does not hide the next repo's label."""
    doc = {"repo_commits": {"a": {"main_branch": "   "}, "b": {"main_branch": "develop"}}}
    assert im.main_branch_from_state(doc) == "develop"
    doc = {"repo_commits": {"a": {"main_branch": ""}, "b": {"main_branch": "develop"}}}
    assert im.main_branch_from_state(doc) == "develop"


def test_main_branch_from_state_skips_non_dict_and_missing():
    """Non-dict entries, missing and None main_branch are skipped."""
    doc = {"repo_commits": {"a": "not-a-dict", "b": {"nope": 1},
                            "c": {"main_branch": None}, "d": {"main_branch": "main"}}}
    assert im.main_branch_from_state(doc) == "main"


def test_main_branch_from_state_all_blank_returns_none():
    """Every repo blank or missing yields None, not an empty string."""
    doc = {"repo_commits": {"a": {"main_branch": ""}, "b": {"main_branch": "   "},
                            "c": {"nope": 1}, "d": {"main_branch": None}}}
    assert im.main_branch_from_state(doc) is None
