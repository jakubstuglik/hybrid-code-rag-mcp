"""Overlay manifest validation: one shared guard used by every reader.

``shared.overlay.overlay_manifest_problem`` is the validation helper behind
the corrupted-manifest guard. These readers consult it:

- ``_cleanup_stale_branches`` and ``_load_branch_manifest`` in ``index_rag.py``
- ``list_branch_overlays`` and ``load_overlay_manifests`` in ``shared.index_state``
- ``get_branch_tombstones`` in ``shared.branch_dedup``

``_load_branch_manifest``, the index-state readers and ``get_branch_tombstones``
skip a flagged manifest with a warning that names the file and the reason,
and they never delete or overwrite the file. A reader never crashes on a
corrupted manifest. ``_load_branch_manifest`` returns the empty structure.
``get_branch_tombstones`` returns an empty list. ``_cleanup_stale_branches``
applies a safety invariant to a corrupted manifest: when its ``branch``
label is ambiguous (unreadable JSON, non-object root, missing, non-string or
empty), when the overlay is still configured (the indexing path rebuilds it)
or when the label is a main-branch label, the file is kept with one warning
and zero Qdrant calls. A corrupted manifest of a stale overlay with an
unambiguous ``branch`` label is purged: its points are deleted with the
label-only ``branch ==`` filter (the corrupt ``files``/``vector_ids`` are
never read) and the file is removed only after that delete succeeds; a
failed delete keeps the file untouched so the next run retries. ``kind``
values ``false`` and ``0`` still fail validation, so the valid path never
walks ``vector_ids`` or trusts ``kind``; but a stale manifest whose ``branch``
is a usable string is purged by that label like any other corruption.
``tombstones``, when present, must be a list of strings.

The indexing path is different: ``run_branch_overlay_indexing`` detects a
corrupted manifest of a configured overlay before the unchanged and
empty-diff short-circuits and warns once about it. It then purges the
overlay's Qdrant points with a filter scoped to that overlay label (refused
for a main-branch label; the manifest is kept when the delete fails, so the
next run retries) and rebuilds the overlay from the full diff against the
base, replacing the corrupt file with a fresh valid manifest. See
``TestCorruptOverlayRebuild`` below.

The tests drive the real functions against temporary index folders; Qdrant is
faked and nothing touches the network, TEI or Docker. The project logs through
``shared.log``, which prints (not the ``logging`` module), so warnings are
captured by patching ``log_warn``. ``caplog`` and ``capfd`` cannot see that
print output.
"""

from __future__ import annotations

import io
import json
import types
from pathlib import Path

import pytest
from qdrant_client import models

from shared import index_state
from shared.overlay import overlay_manifest_problem
from src_test._index_rag_loader import FakeQdrantClient, load_index_rag, make_fake_config

PREFIX = "index_manifest_branch_"

VALID_MANIFESTS = [
    pytest.param({"branch": "feature/x"}, id="minimal"),
    pytest.param({"branch": "feature/x", "kind": "tag", "files": {}}, id="empty-files"),
    pytest.param({"branch": "feature/x", "files": {"a.py": {}}}, id="no-vector-ids"),
    pytest.param(
        {"branch": "feature/x", "files": {"a.py": {"vector_ids": []}}}, id="empty-ids"
    ),
    pytest.param(
        {"branch": "feature/x", "tombstones": ["src/gone.py", "src/old.py"]},
        id="tombstones-strings",
    ),
    pytest.param(
        {
            "branch": "feature/x",
            "kind": "branch",
            "merge_base": None,
            "files": {
                "a.py": {
                    "file_path": "a.py",
                    "hash": "h",
                    # The writer stores UUID strings; Qdrant also takes int ids.
                    "vector_ids": ["5d41402abc4b2a76b9719d911017c592", 42],
                }
            },
            "tombstones": [],
        },
        id="writer-shape",
    ),
]

CORRUPTED_OBJECTS = [
    pytest.param({}, '"branch" is NoneType', id="branch-missing"),
    pytest.param({"branch": None}, '"branch" is NoneType', id="branch-null"),
    pytest.param({"branch": True}, '"branch" is bool', id="branch-bool"),
    pytest.param({"branch": 5}, '"branch" is int', id="branch-int"),
    pytest.param({"branch": ["x"]}, '"branch" is list', id="branch-list"),
    pytest.param({"branch": {"name": "x"}}, '"branch" is dict', id="branch-dict"),
    pytest.param({"branch": ""}, '"branch" is empty', id="branch-empty"),
    pytest.param({"branch": "  \t "}, '"branch" is empty', id="branch-whitespace"),
    pytest.param({"branch": "ok", "kind": 5}, '"kind" is int', id="kind-int"),
    pytest.param({"branch": "ok", "kind": True}, '"kind" is bool', id="kind-bool"),
    pytest.param({"branch": "ok", "kind": False}, '"kind" is bool', id="kind-false"),
    pytest.param({"branch": "ok", "kind": 0}, '"kind" is int', id="kind-zero"),
    pytest.param({"branch": "ok", "files": None}, '"files" is NoneType', id="files-null"),
    pytest.param({"branch": "ok", "files": []}, '"files" is list', id="files-array"),
    pytest.param({"branch": "ok", "files": "a.py"}, '"files" is str', id="files-string"),
    pytest.param({"branch": "ok", "files": {"a.py": None}}, "file entry 'a.py'", id="entry-null"),
    pytest.param(
        {"branch": "ok", "files": {"a.py": ["x"]}}, "file entry 'a.py'", id="entry-list"
    ),
    pytest.param(
        {"branch": "ok", "files": {"a.py": {"vector_ids": None}}},
        '"vector_ids"',
        id="vector-ids-null",
    ),
    pytest.param(
        {"branch": "ok", "files": {"a.py": {"vector_ids": "ab"}}},
        '"vector_ids"',
        id="vector-ids-string",
    ),
    pytest.param(
        {"branch": "ok", "files": {"a.py": {"vector_ids": {"0": 1}}}},
        '"vector_ids"',
        id="vector-ids-dict",
    ),
    pytest.param(
        {"branch": "ok", "files": {"a.py": {"vector_ids": 5}}}, '"vector_ids"', id="vector-ids-int"
    ),
    pytest.param(
        {"branch": "ok", "files": {"a.py": {"vector_ids": [None]}}},
        "contains NoneType",
        id="vector-ids-null-item",
    ),
    pytest.param(
        {"branch": "ok", "files": {"a.py": {"vector_ids": [True]}}},
        "contains bool",
        id="vector-ids-bool-item",
    ),
    pytest.param(
        {"branch": "ok", "files": {"a.py": {"vector_ids": [1.5]}}},
        "contains float",
        id="vector-ids-float-item",
    ),
    pytest.param(
        {"branch": "ok", "files": {"a.py": {"vector_ids": [["x"]]}}},
        "contains list",
        id="vector-ids-list-item",
    ),
    pytest.param({"branch": "ok", "tombstones": "gone.py"}, '"tombstones" is str', id="tombstones-string"),
    pytest.param({"branch": "ok", "tombstones": {"a": "gone.py"}}, '"tombstones" is dict', id="tombstones-dict"),
    pytest.param({"branch": "ok", "tombstones": None}, '"tombstones" is NoneType', id="tombstones-null"),
    pytest.param({"branch": "ok", "tombstones": ["ok", 1]}, '"tombstones" contains int', id="tombstones-int-item"),
    pytest.param({"branch": "ok", "tombstones": [True]}, '"tombstones" contains bool', id="tombstones-bool-item"),
]

NON_OBJECT_ROOTS = [
    pytest.param("[]", "list", id="array"),
    pytest.param('[{"branch": "old"}]', "list", id="array-of-objects"),
    pytest.param("null", "NoneType", id="null"),
    pytest.param("42", "int", id="number"),
    pytest.param('"old"', "str", id="string"),
    pytest.param("true", "bool", id="boolean"),
]


class TestValidationHelper:
    @pytest.mark.parametrize("data", VALID_MANIFESTS)
    def test_valid_manifests_have_no_problem(self, data):
        assert overlay_manifest_problem(data) is None

    @pytest.mark.parametrize(("data", "reason"), CORRUPTED_OBJECTS)
    def test_corrupted_shapes_are_rejected_with_a_reason(self, data, reason):
        problem = overlay_manifest_problem(data)
        assert problem is not None
        assert reason in problem


@pytest.fixture
def env(tmp_path, monkeypatch):
    cfg = make_fake_config(tmp_path)
    mod = load_index_rag(cfg)
    client = FakeQdrantClient()
    warnings: list[str] = []
    real_labels = mod._main_branch_labels  # before the fixture stubs it out
    monkeypatch.setattr(mod, "get_qdrant_client", lambda c: client)
    monkeypatch.setattr(mod, "_main_branch_labels", lambda: set())
    monkeypatch.setattr(mod, "log_warn", lambda msg="": warnings.append(str(msg)))
    monkeypatch.setattr(mod, "log", lambda msg="": None)
    return types.SimpleNamespace(
        mod=mod, index=Path(cfg.get_index_path()), client=client, warnings=warnings,
        real_main_branch_labels=real_labels,
    )


def _write(index: Path, name: str, content: str) -> Path:
    path = index / f"{PREFIX}{name}.json"
    path.write_text(content, encoding="utf-8")
    return path


def _unambiguous_branch(data: dict) -> bool:
    """True when ``branch`` is a non-empty string, the only unambiguous label."""
    branch = data.get("branch")
    return isinstance(branch, str) and branch.strip() != ""


def _assert_label_only_filter(call: dict, label: str) -> None:
    """The selector is a single ``branch == label`` filter and nothing else."""
    selector = call["points_selector"]
    assert isinstance(selector, models.Filter)  # not a PointIdsList
    assert len(selector.must) == 1
    assert selector.must[0].key == "branch"
    assert selector.must[0].match.value == label
    assert not selector.should
    assert not selector.must_not


class TestCleanupSkipsCorruptedManifests:
    @pytest.mark.parametrize(
        ("data", "reason"),
        [p for p in CORRUPTED_OBJECTS if not _unambiguous_branch(p.values[0])],
    )
    def test_corrupted_manifest_with_ambiguous_branch_is_kept_never_reaches_qdrant(
        self, env, data, reason
    ):
        bad = _write(env.index, "bad", json.dumps(data))
        env.mod._cleanup_stale_branches(set())
        assert bad.exists()  # ambiguous label: kept, zero Qdrant calls
        assert env.client.delete_calls == []
        assert len(env.warnings) == 1
        assert env.warnings[0].startswith(f"Skipping branch manifest {bad}: ")
        assert reason in env.warnings[0]
        assert "ambiguous label" in env.warnings[0]

    @pytest.mark.parametrize(
        ("data", "reason"),
        [p for p in CORRUPTED_OBJECTS if _unambiguous_branch(p.values[0])],
    )
    def test_corrupted_manifest_with_stale_label_is_purged_and_removed(self, env, data, reason):
        bad = _write(env.index, "bad", json.dumps(data))
        env.mod._cleanup_stale_branches(set())
        assert not bad.exists()  # removed only after the delete succeeded
        # Exactly one delete: the label-only filter; corrupt files/vector_ids
        # were never read into a point-id batch.
        assert len(env.client.delete_calls) == 1
        _assert_label_only_filter(env.client.delete_calls[0], data["branch"])
        assert len(env.warnings) == 1
        assert str(bad) in env.warnings[0]
        assert reason in env.warnings[0]
        assert f"'{data['branch']}'" in env.warnings[0]
        assert "skip" not in env.warnings[0].lower()

    @pytest.mark.parametrize(("content", "type_name"), NON_OBJECT_ROOTS)
    def test_non_object_json_root_is_skipped_with_a_warning(self, env, content, type_name):
        bad = _write(env.index, "bad", content)
        env.mod._cleanup_stale_branches(set())
        assert bad.exists()
        assert env.client.delete_calls == []
        assert len(env.warnings) == 1
        assert str(bad) in env.warnings[0]
        assert "expected a JSON object" in env.warnings[0]
        assert type_name in env.warnings[0]

    def test_malformed_json_is_skipped_with_a_warning(self, env):
        bad = _write(env.index, "broken", "{not json")
        env.mod._cleanup_stale_branches(set())
        assert bad.exists()
        assert env.client.delete_calls == []
        assert len(env.warnings) == 1
        assert "Skipping unreadable branch manifest" in env.warnings[0]
        assert str(bad) in env.warnings[0]

    def test_valid_manifest_is_still_cleaned_without_warning(self, env):
        good = _write(
            env.index,
            "gone",
            json.dumps({"branch": "gone", "files": {"a.py": {"vector_ids": ["id1", "id2"]}}}),
        )
        env.mod._cleanup_stale_branches(set())
        assert not good.exists()
        assert env.warnings == []
        # ids batch first, then the label sweep for a non-main branch
        assert len(env.client.delete_calls) == 2
        assert list(env.client.delete_calls[0]["points_selector"].points) == ["id1", "id2"]

    def test_valid_manifest_with_int_ids_is_cleaned(self, env):
        good = _write(
            env.index,
            "gone",
            json.dumps({"branch": "gone", "files": {"a.py": {"vector_ids": [7, 8]}}}),
        )
        env.mod._cleanup_stale_branches(set())
        assert not good.exists()
        assert env.warnings == []
        assert list(env.client.delete_calls[0]["points_selector"].points) == [7, 8]

    def test_corrupted_manifest_does_not_block_the_valid_one(self, env):
        bad = _write(env.index, "a_bad", json.dumps({"branch": 5, "files": {}}))
        good = _write(
            env.index,
            "z_good",
            json.dumps({"branch": "gone", "files": {"a.py": {"vector_ids": ["x"]}}}),
        )
        env.mod._cleanup_stale_branches(set())
        assert bad.exists()
        assert not good.exists()
        assert len(env.warnings) == 1
        assert str(bad) in env.warnings[0] and '"branch" is int' in env.warnings[0]

    def test_configured_overlay_with_corrupted_manifest_warns_and_is_kept(self, env):
        kept = _write(env.index, "kept", json.dumps({"branch": "feature/keep", "files": None}))
        env.mod._cleanup_stale_branches({("repo", "feature/keep")})
        assert kept.exists()  # active overlay: the indexing path rebuilds it
        assert len(env.warnings) == 1
        assert str(kept) in env.warnings[0] and '"files" is NoneType' in env.warnings[0]
        assert "still configured" in env.warnings[0]
        assert env.client.delete_calls == []

    def test_configured_overlay_with_bool_kind_warns_and_is_kept(self, env):
        kept = _write(
            env.index, "keep", json.dumps({"branch": "feature/keep", "kind": False, "files": {}})
        )
        env.mod._cleanup_stale_branches({("repo", "feature/keep")})
        assert kept.exists()
        assert len(env.warnings) == 1
        assert str(kept) in env.warnings[0] and '"kind" is bool' in env.warnings[0]
        assert "still configured" in env.warnings[0]
        assert env.client.delete_calls == []

    def test_stale_corrupt_manifest_is_purged_with_the_exact_label_filter(self, env, monkeypatch):
        monkeypatch.setattr(env.mod, "_main_branch_labels", lambda: {"master"})
        bad = _write(env.index, "bad", json.dumps({"branch": "stale-x", "files": None}))
        env.mod._cleanup_stale_branches(set())
        assert not bad.exists()
        assert len(env.client.delete_calls) == 1
        _assert_label_only_filter(env.client.delete_calls[0], "stale-x")
        values = [cond.match.value for cond in env.client.delete_calls[0]["points_selector"].must]
        assert "master" not in values  # not a main-branch label
        assert "release" not in values  # not another overlay's label
        # Warn once on the success path: path, reason, label, deleted + removed.
        assert len(env.warnings) == 1
        assert str(bad) in env.warnings[0]
        assert '"files" is NoneType' in env.warnings[0]
        assert "'stale-x'" in env.warnings[0]
        assert "skip" not in env.warnings[0].lower()

    def test_main_branch_label_refuses_the_delete_and_keeps_the_manifest(self, env, monkeypatch):
        monkeypatch.setattr(env.mod, "_main_branch_labels", lambda: {"master"})
        bad = _write(env.index, "bad", json.dumps({"branch": "master", "files": None}))
        env.mod._cleanup_stale_branches(set())
        assert bad.exists()
        assert env.client.delete_calls == []
        assert len(env.warnings) == 1
        assert str(bad) in env.warnings[0]
        assert "main-branch label" in env.warnings[0]
        assert "Nothing was deleted" in env.warnings[0]
        assert '"files" is NoneType' in env.warnings[0]

    def test_failed_delete_keeps_the_corrupt_manifest(self, env):
        bad = _write(env.index, "bad", json.dumps({"branch": "stale-x", "files": None}))
        before = bad.read_bytes()
        env.client._fail_delete_on_calls = {1}
        env.mod._cleanup_stale_branches(set())
        assert len(env.client.delete_calls) == 1  # the attempt is recorded
        assert bad.read_bytes() == before  # not unlinked, not rewritten as valid JSON
        data = json.loads(bad.read_text(encoding="utf-8"))
        assert overlay_manifest_problem(data) is not None  # still corrupt
        assert len(env.warnings) == 1
        assert "Failed to delete" in env.warnings[0]
        assert "retries" in env.warnings[0]
        assert "skip" not in env.warnings[0].lower()  # no duplicate "skipping" warning

    def test_corrupt_stale_manifest_does_not_block_a_later_valid_manifest(self, env):
        corrupt = _write(env.index, "a_corrupt", json.dumps({"branch": "stale-x", "files": None}))
        good = _write(
            env.index,
            "z_good",
            json.dumps({"branch": "gone", "files": {"a.py": {"vector_ids": ["x"]}}}),
        )
        env.mod._cleanup_stale_branches(set())
        assert not corrupt.exists() and not good.exists()
        assert len(env.warnings) == 1  # only the purged corrupt manifest warns
        assert str(corrupt) in env.warnings[0] and '"files" is NoneType' in env.warnings[0]
        # Corrupt manifest: label-filter purge. Valid manifest: ids batch + label sweep.
        assert len(env.client.delete_calls) == 3
        filters = [
            c for c in env.client.delete_calls if isinstance(c["points_selector"], models.Filter)
        ]
        ids = [
            c for c in env.client.delete_calls if not isinstance(c["points_selector"], models.Filter)
        ]
        assert len(ids) == 1 and list(ids[0]["points_selector"].points) == ["x"]
        purges = [
            c
            for c in filters
            if c["points_selector"].must[0].match.value == "stale-x"
        ]
        assert len(purges) == 1  # exactly one purge filter, for the corrupt label
        _assert_label_only_filter(purges[0], "stale-x")

    def test_warning_is_logged_to_the_output_stream(self, tmp_path, monkeypatch):
        # shared.log prints to a stream bound at import time, so pytest's
        # caplog/capfd/capsys cannot see it; redirect the stream to a buffer.
        from shared import log as hcr_log

        buf = io.StringIO()
        monkeypatch.setattr(hcr_log, "_stream", buf)
        cfg = make_fake_config(tmp_path)
        mod = load_index_rag(cfg)
        mod.get_qdrant_client = lambda c: FakeQdrantClient()
        mod._main_branch_labels = lambda: set()
        bad = _write(Path(cfg.get_index_path()), "bad", json.dumps({"branch": 5, "files": {}}))
        mod._cleanup_stale_branches(set())
        out = buf.getvalue()
        assert "[WARN]" in out
        assert "Skipping branch manifest" in out
        assert str(bad) in out
        assert '"branch" is int' in out


def _state_cfg(tmp_path: Path) -> types.SimpleNamespace:
    index = tmp_path / "index"
    index.mkdir(parents=True, exist_ok=True)
    return types.SimpleNamespace(
        get_index_path=lambda: str(index),
        COLLECTION_NAME="unit_test_collection",
    )


class TestStateReadersSkipCorruptedManifests:
    @pytest.fixture
    def warnings(self, monkeypatch) -> list[str]:
        captured: list[str] = []
        monkeypatch.setattr(index_state, "log_warn", lambda msg="": captured.append(str(msg)))
        return captured

    def test_load_overlay_manifests_returns_only_valid_ones(self, tmp_path, warnings):
        cfg = _state_cfg(tmp_path)
        index = Path(cfg.get_index_path())
        good = _write(
            index, "feature", json.dumps({"branch": "feature", "files": {"a.py": {}}})
        )
        bad_branch = _write(index, "bad", json.dumps({"branch": 5, "files": {}}))
        bad_ids = _write(
            index, "bad_ids", json.dumps({"branch": "bad_ids", "files": {"a.py": {"vector_ids": "x"}}})
        )
        broken = _write(index, "broken", "{not json")
        array = _write(index, "array", "[1, 2]")

        out = index_state.load_overlay_manifests(cfg)
        assert list(out) == ["feature"]
        assert out["feature"] == json.loads(good.read_text(encoding="utf-8"))
        assert len(warnings) == 4
        for path, reason in (
            (bad_branch, '"branch" is int'),
            (bad_ids, '"vector_ids"'),
            (broken, "Skipping unreadable"),
            (array, "expected a JSON object, got list"),
        ):
            assert any(str(path) in w and reason in w for w in warnings)

    def test_list_branch_overlays_returns_only_valid_ones(self, tmp_path, warnings):
        cfg = _state_cfg(tmp_path)
        index = Path(cfg.get_index_path())
        _write(
            index,
            "feature",
            json.dumps({"branch": "feature", "kind": "branch", "files": {"a.py": {"vector_ids": ["1"]}}}),
        )
        _write(index, "bad", json.dumps({"branch": True, "files": {}}))
        _write(index, "blank", json.dumps({"branch": "   ", "files": {}}))

        overlays = index_state.list_branch_overlays(cfg)
        assert [o["branch"] for o in overlays] == ["feature"]
        assert len(warnings) == 2
        assert any('"branch" is bool' in w for w in warnings)
        assert any('"branch" is empty' in w for w in warnings)

    def test_list_branch_overlays_skips_malformed_json_and_non_dict_root(
        self, tmp_path, warnings
    ):
        cfg = _state_cfg(tmp_path)
        index = Path(cfg.get_index_path())
        _write(
            index,
            "feature",
            json.dumps({"branch": "feature", "kind": "branch", "files": {"a.py": {"vector_ids": ["1"]}}}),
        )
        broken = _write(index, "broken", "{not json")
        array = _write(index, "array", "[]")
        null = _write(index, "null", "null")

        overlays = index_state.list_branch_overlays(cfg)
        assert [o["branch"] for o in overlays] == ["feature"]
        assert len(warnings) == 3
        assert any(
            str(broken) in w and "Skipping unreadable" in w for w in warnings
        )
        assert any(
            str(array) in w and "expected a JSON object" in w and "list" in w for w in warnings
        )
        assert any(
            str(null) in w and "expected a JSON object" in w and "NoneType" in w for w in warnings
        )

    def test_empty_index_dir_is_not_an_error(self, tmp_path, warnings):
        cfg = _state_cfg(tmp_path)
        assert index_state.load_overlay_manifests(cfg) == {}
        assert index_state.list_branch_overlays(cfg) == []
        assert warnings == []


class TestLoadBranchManifest:
    def _empty(self, branch: str = "bad") -> dict:
        return {
            "branch": branch,
            "files": {},
            "tombstones": [],
            "merge_base": None,
            "last_branch_commit": None,
        }

    def test_missing_file_returns_empty_structure_without_warning(self, env):
        assert env.mod._load_branch_manifest("missing") == self._empty("missing")
        assert env.warnings == []

    def test_malformed_json_is_skipped_with_a_warning(self, env):
        bad = _write(env.index, "bad", "{not json")
        result = env.mod._load_branch_manifest("bad")
        assert result == self._empty()
        assert len(env.warnings) == 1
        assert "Skipping unreadable branch manifest" in env.warnings[0]
        assert str(bad) in env.warnings[0]
        assert bad.exists()

    @pytest.mark.parametrize(("content", "type_name"), NON_OBJECT_ROOTS)
    def test_non_object_json_root_returns_empty_structure(self, env, content, type_name):
        bad = _write(env.index, "bad", content)
        result = env.mod._load_branch_manifest("bad")
        assert result == self._empty()
        assert len(env.warnings) == 1
        assert "expected a JSON object" in env.warnings[0]
        assert type_name in env.warnings[0]
        assert str(bad) in env.warnings[0]
        assert bad.exists()

    def test_null_files_field_is_skipped_with_a_warning(self, env):
        bad = _write(env.index, "bad", json.dumps({"branch": "bad", "files": None}))
        result = env.mod._load_branch_manifest("bad")
        assert result == self._empty()
        assert len(env.warnings) == 1
        assert str(bad) in env.warnings[0]
        assert '"files" is NoneType' in env.warnings[0]

    def test_bool_kind_is_skipped_with_a_warning(self, env):
        bad = _write(env.index, "bad", json.dumps({"branch": "bad", "kind": False, "files": {}}))
        result = env.mod._load_branch_manifest("bad")
        assert result == self._empty()
        assert len(env.warnings) == 1
        assert str(bad) in env.warnings[0]
        assert '"kind" is bool' in env.warnings[0]
        assert bad.exists()

    def test_int_kind_is_skipped_with_a_warning(self, env):
        bad = _write(env.index, "bad", json.dumps({"branch": "bad", "kind": 0, "files": {}}))
        result = env.mod._load_branch_manifest("bad")
        assert result == self._empty()
        assert len(env.warnings) == 1
        assert str(bad) in env.warnings[0]
        assert '"kind" is int' in env.warnings[0]
        assert bad.exists()

    def test_valid_manifest_is_returned_unchanged(self, env):
        good = {
            "branch": "bad",
            "files": {"a.py": {"vector_ids": ["id1"]}},
            "tombstones": ["gone.py"],
        }
        _write(env.index, "bad", json.dumps(good))
        assert env.mod._load_branch_manifest("bad") == good
        assert env.warnings == []


class TestGetBranchTombstones:
    """``shared.branch_dedup.get_branch_tombstones`` skips bad manifests."""

    def _setup(self, tmp_path, monkeypatch):
        """Clear the warn throttle, capture ``log_warn``, build a matching config."""
        import shared.branch_dedup
        from shared.overlay import overlay_manifest_filename

        shared.branch_dedup._WARNED_MANIFESTS.clear()
        warnings: list = []
        monkeypatch.setattr(shared.branch_dedup, "log_warn", warnings.append)
        cfg = types.SimpleNamespace(get_index_path=lambda: str(tmp_path))
        path = tmp_path / overlay_manifest_filename("bad")
        return shared.branch_dedup, warnings, cfg, path

    def test_missing_file_returns_empty_without_warning(self, tmp_path, monkeypatch):
        mod, warnings, cfg, _ = self._setup(tmp_path, monkeypatch)
        assert mod.get_branch_tombstones("bad", cfg) == []
        assert warnings == []

    def test_valid_tombstones_are_returned(self, tmp_path, monkeypatch):
        mod, warnings, cfg, path = self._setup(tmp_path, monkeypatch)
        path.write_text(
            json.dumps({"branch": "bad", "tombstones": ["src/gone.py", "src/old.py"]}),
            encoding="utf-8",
        )
        assert mod.get_branch_tombstones("bad", cfg) == ["src/gone.py", "src/old.py"]
        assert warnings == []

    def test_missing_tombstones_key_returns_empty_without_warning(self, tmp_path, monkeypatch):
        mod, warnings, cfg, path = self._setup(tmp_path, monkeypatch)
        path.write_text(json.dumps({"branch": "bad", "files": {}}), encoding="utf-8")
        assert mod.get_branch_tombstones("bad", cfg) == []
        assert warnings == []

    @pytest.mark.parametrize(
        "tombstones,reason",
        [
            ("gone.py", '"tombstones" is str'),
            ({"a": "gone.py"}, '"tombstones" is dict'),
            (["ok", 1], '"tombstones" contains int'),
            ([True], '"tombstones" contains bool'),
        ],
    )
    def test_bad_tombstones_return_empty_with_a_warning(
        self, tmp_path, monkeypatch, tombstones, reason
    ):
        mod, warnings, cfg, path = self._setup(tmp_path, monkeypatch)
        path.write_text(json.dumps({"branch": "bad", "tombstones": tombstones}), encoding="utf-8")
        assert mod.get_branch_tombstones("bad", cfg) == []
        assert len(warnings) == 1
        assert str(path) in warnings[0]
        assert reason in warnings[0]

    def test_malformed_json_returns_empty_with_a_warning(self, tmp_path, monkeypatch):
        mod, warnings, cfg, path = self._setup(tmp_path, monkeypatch)
        path.write_text("{not json", encoding="utf-8")
        assert mod.get_branch_tombstones("bad", cfg) == []
        assert len(warnings) == 1
        assert "Could not read branch tombstones" in warnings[0]
        assert str(path) in warnings[0]

    def test_non_dict_manifest_returns_empty_with_a_warning(self, tmp_path, monkeypatch):
        mod, warnings, cfg, path = self._setup(tmp_path, monkeypatch)
        path.write_text("[]", encoding="utf-8")
        assert mod.get_branch_tombstones("bad", cfg) == []
        assert len(warnings) == 1
        assert "expected a JSON object" in warnings[0]
        assert "list" in warnings[0]
        assert str(path) in warnings[0]

    def test_warns_once_per_manifest(self, tmp_path, monkeypatch):
        mod, warnings, cfg, path = self._setup(tmp_path, monkeypatch)
        path.write_text(json.dumps({"branch": "bad", "tombstones": "gone.py"}), encoding="utf-8")
        for _ in range(3):
            assert mod.get_branch_tombstones("bad", cfg) == []
        assert len(warnings) == 1

    def test_manifest_without_branch_returns_empty(self, tmp_path, monkeypatch):
        mod, warnings, cfg, path = self._setup(tmp_path, monkeypatch)
        path.write_text(json.dumps({"tombstones": ["src/extra.py"]}), encoding="utf-8")
        assert mod.get_branch_tombstones("bad", cfg) == []
        assert len(warnings) == 1
        assert '"branch" is NoneType' in warnings[0]


class TestCorruptOverlayRebuild:
    """``run_branch_overlay_indexing`` purges a corrupt overlay and rebuilds it.

    The manifest readers stay real: the corrupt file really sits on disk under
    the fake index path, so a second ``_load_branch_manifest`` or
    ``_overlay_unchanged_since_last_run`` call would warn again and the
    warning-count assertions would fail. ``_cleanup_stale_branches`` is
    mocked so its deletes do not mix into ``delete_calls``.
    """

    OVERLAY = "feature/x"
    MAIN = "master"
    CORRUPT = {"branch": OVERLAY, "files": None}

    @pytest.fixture
    def indexing_env(self, tmp_path, monkeypatch):
        # INDEX_STATE_PUBLISH off: publishing only touches the collection and
        # would add an unrelated warning on the fake client.
        cfg = make_fake_config(tmp_path, INDEX_STATE_PUBLISH=False)
        mod = load_index_rag(cfg)
        client = FakeQdrantClient()
        warnings: list[str] = []
        monkeypatch.setattr(mod, "get_qdrant_client", lambda c: client)
        monkeypatch.setattr(mod, "log_warn", lambda msg="": warnings.append(str(msg)))
        monkeypatch.setattr(mod, "log", lambda msg="": None)
        return types.SimpleNamespace(
            mod=mod,
            cfg=cfg,
            tmp=tmp_path,
            mp=monkeypatch,
            client=client,
            warnings=warnings,
        )

    def _setup(self, env, *, changes, overlays=None):
        """Mock git and Qdrant; keep the manifest readers and the save real."""
        import config_loader
        import shared.git_ops as git_ops
        import shared.overlay as overlay_mod

        mod, mp = env.mod, env.mp
        group = {
            "repo_path": str(env.tmp / "repo"),
            "main_branch": self.MAIN,
            "git_prefixes": [],
        }
        refresh_calls: list[dict] = []

        def _read_to_temp(repo, ref, paths):
            d = env.tmp / "blobs"
            d.mkdir(exist_ok=True)
            for p in paths:
                (d / p).write_text(f"# {p}\n", encoding="utf-8")
            return str(d)

        specs = overlays if overlays is not None else [{"name": self.OVERLAY, "kind": "branch"}]
        mp.setattr(config_loader, "get_repo_groups", lambda cfg: [group])
        mp.setattr(overlay_mod, "configured_overlays", lambda g: specs)
        mp.setattr(
            overlay_mod,
            "diff_overlay",
            lambda *a, **k: types.SimpleNamespace(
                changes=changes, merge_base="mb", resolved_commit="rc", read_at="rc"
            ),
        )
        mp.setattr(overlay_mod, "overlay_signature", lambda *a, **k: "sig-1")
        mp.setattr(overlay_mod, "skip_when_diff_empty", lambda kind: True)
        mp.setattr(git_ops, "read_files_to_temp_dir", _read_to_temp)
        mp.setattr(git_ops, "get_branch_head", lambda repo, name: "rc")
        mp.setattr(mod, "_collect_branch_extensions", lambda g: {".py"})
        mp.setattr(mod, "_map_git_path_to_file_key", lambda p, g: (p, {}))
        mp.setattr(mod, "_cleanup_stale_branches", lambda configured: None)
        mp.setattr(mod, "log_refresh_changes", lambda *a, **k: None)

        def _refresh(**kw):
            refresh_calls.append(kw)
            return True

        mp.setattr(mod, "perform_refresh_qdrant", _refresh)
        return refresh_calls

    def _write_corrupt(self, env, overlay=None):
        path = env.mod._get_branch_manifest_path(overlay or self.OVERLAY)
        path.write_text(json.dumps(self.CORRUPT), encoding="utf-8")
        return path

    def _assert_label_only_filter(self, env, call, label):
        """The selector is a single ``branch == label`` filter and nothing else."""
        assert call["collection_name"] == env.cfg.COLLECTION_NAME
        selector = call["points_selector"]
        assert isinstance(selector, models.Filter)  # not a PointIdsList
        assert len(selector.must) == 1
        assert selector.must[0].key == "branch"
        assert selector.must[0].match.value == label
        assert not selector.should
        assert not selector.must_not

    def test_corrupt_manifest_is_purged_and_rebuilt_from_the_full_diff(self, indexing_env):
        env = indexing_env
        path = self._write_corrupt(env)
        # Two diff files: a one-file incremental result would fail.
        refresh_calls = self._setup(env, changes=[("A", "a.py"), ("A", "b.py")])
        env.mod.run_branch_overlay_indexing()

        # Exactly one delete: the label-only filter for this overlay.
        assert len(env.client.delete_calls) == 1
        self._assert_label_only_filter(env, env.client.delete_calls[0], self.OVERLAY)

        # Full rebuild: every file of the current diff is an add.
        assert refresh_calls, "the overlay was not rebuilt"
        actions = refresh_calls[0]["actions"]
        assert sorted(actions["add"]) == ["a.py", "b.py"]
        assert actions["modify"] == []
        assert actions["delete"] == []

        # The corrupt file is replaced by a valid, stamped manifest.
        data = json.loads(path.read_text(encoding="utf-8"))
        assert overlay_manifest_problem(data) is None
        assert data["branch"] == self.OVERLAY
        assert data["overlay_signature"] == "sig-1"
        assert data["merge_base"] == "mb"

        # Exactly one warning, naming the file, the reason and the purge.
        assert len(env.warnings) == 1
        assert str(path) in env.warnings[0]
        assert '"files" is NoneType' in env.warnings[0]
        assert "full diff" in env.warnings[0]

    def test_purge_filter_is_only_this_overlay_label(self, indexing_env):
        env = indexing_env
        self._write_corrupt(env)
        overlays = [
            {"name": self.OVERLAY, "kind": "branch"},
            {"name": "release", "kind": "tag"},
        ]
        self._setup(env, changes=[("A", "a.py")], overlays=overlays)
        env.mod.run_branch_overlay_indexing()

        # The corrupt overlay is purged once; the healthy overlay is untouched.
        assert len(env.client.delete_calls) == 1
        self._assert_label_only_filter(env, env.client.delete_calls[0], self.OVERLAY)
        values = [
            cond.match.value for cond in env.client.delete_calls[0]["points_selector"].must
        ]
        assert self.MAIN not in values  # main-branch label
        assert "release" not in values  # another overlay's label

    def test_main_branch_label_refuses_the_delete(self, indexing_env):
        env = indexing_env
        path = env.mod._get_branch_manifest_path(self.MAIN)
        path.write_text(json.dumps({"branch": self.MAIN, "files": None}), encoding="utf-8")
        before = path.read_bytes()
        refresh_calls = self._setup(
            env, changes=[("A", "a.py")], overlays=[{"name": self.MAIN, "kind": "branch"}]
        )
        env.mod.run_branch_overlay_indexing()

        assert env.client.delete_calls == []
        assert refresh_calls == []
        assert path.read_bytes() == before  # corrupt file untouched
        assert overlay_manifest_problem(json.loads(before.decode("utf-8"))) is not None
        assert len(env.warnings) == 1
        assert str(path) in env.warnings[0]
        assert "main-branch label" in env.warnings[0]

    def test_failed_delete_keeps_the_corrupt_manifest(self, indexing_env):
        env = indexing_env
        path = self._write_corrupt(env)
        before = path.read_bytes()
        env.client._fail_delete_on_calls = {1}
        refresh_calls = self._setup(env, changes=[("A", "a.py")])
        env.mod.run_branch_overlay_indexing()

        assert len(env.client.delete_calls) == 1  # the attempt is recorded
        assert path.read_bytes() == before  # manifest bytes unchanged
        assert refresh_calls == []
        data = json.loads(path.read_text(encoding="utf-8"))
        assert overlay_manifest_problem(data) is not None
        assert "overlay_signature" not in data  # nothing stamped
        assert len(env.warnings) == 2
        assert "Failed to delete" in env.warnings[1]
        assert "retries" in env.warnings[1]
        assert str(path) in env.warnings[1]

    def test_corrupt_manifest_warns_once_per_indexing_pass(self, indexing_env):
        # The old code warned twice per pass: the unchanged check and the
        # later manifest load both logged the same file.
        env = indexing_env
        path = env.mod._get_branch_manifest_path(self.OVERLAY)
        path.write_text("{not json", encoding="utf-8")
        self._setup(env, changes=[("A", "a.py")])
        env.mod.run_branch_overlay_indexing()

        assert len(env.warnings) == 1
        assert str(path) in env.warnings[0]
        assert "unreadable JSON" in env.warnings[0]
        assert not any(w.startswith("Skipping branch manifest") for w in env.warnings)
        assert not any("Skipping unreadable branch manifest" in w for w in env.warnings)
        # The rebuild still happened after the purge.
        data = json.loads(path.read_text(encoding="utf-8"))
        assert overlay_manifest_problem(data) is None

    def test_valid_manifest_with_matching_signature_still_short_circuits(self, indexing_env):
        env = indexing_env
        path = env.mod._get_branch_manifest_path(self.OVERLAY)
        good = {
            "branch": self.OVERLAY,
            "kind": "branch",
            "files": {},
            "overlay_signature": "sig-1",
        }
        path.write_text(json.dumps(good), encoding="utf-8")
        before = path.read_bytes()
        refresh_calls = self._setup(env, changes=[("A", "a.py")])
        env.mod.run_branch_overlay_indexing()

        assert env.client.delete_calls == []
        assert refresh_calls == []  # no forced full rebuild
        assert path.read_bytes() == before
        assert env.warnings == []

    def test_empty_diff_after_a_successful_purge_replaces_the_manifest(self, indexing_env):
        # The empty-diff skip must not run after a purge: the corrupt file has
        # to be replaced even when the current diff is empty.
        env = indexing_env
        path = self._write_corrupt(env)
        refresh_calls = self._setup(env, changes=[])
        env.mod.run_branch_overlay_indexing()

        assert len(env.client.delete_calls) == 1
        self._assert_label_only_filter(env, env.client.delete_calls[0], self.OVERLAY)
        assert refresh_calls == []  # nothing to embed
        data = json.loads(path.read_text(encoding="utf-8"))
        assert overlay_manifest_problem(data) is None
        assert data["overlay_signature"] == "sig-1"
        assert len(env.warnings) == 1


class TestPurgeRefusesUnknownMainBranches:
    """``_purge_corrupt_overlay_manifest`` refuses every delete when
    ``_main_branch_labels`` returns ``None`` (main branches unknown)."""

    def test_unknown_main_branches_keep_the_manifest_and_skip_qdrant(
        self, env, monkeypatch
    ):
        import config_loader

        def boom(cfg):
            raise RuntimeError("broken config")

        monkeypatch.setattr(config_loader, "get_repo_groups", boom)
        monkeypatch.setattr(env.mod, "_main_branch_labels", env.real_main_branch_labels)
        # Would be purged when the labels were a known set without this branch.
        path = env.mod._get_branch_manifest_path("feature/x")
        path.write_text(json.dumps({"branch": "feature/x", "files": None}), encoding="utf-8")
        before = path.read_bytes()

        result = env.mod._purge_corrupt_overlay_manifest("feature/x", "[branch]", "corrupt")

        assert result is None  # the skip-the-overlay signal
        assert path.exists() and path.read_bytes() == before  # kept, untouched
        assert env.client.delete_calls == []
        # One warning from the label resolution, one refusing the delete.
        assert len(env.warnings) == 2
        assert "Could not resolve main branch labels" in env.warnings[0]
        assert str(path) in env.warnings[1]
        assert "'feature/x'" in env.warnings[1]
        assert "Delete refused" in env.warnings[1]
        assert "The manifest is kept" in env.warnings[1]

    @pytest.mark.parametrize("blank", ["", "  "])
    def test_blank_main_branch_keeps_the_manifest_and_skips_qdrant(
        self, env, monkeypatch, blank
    ):
        """A blank main_branch makes labels unknown: the purge refuses to delete."""
        import config_loader

        monkeypatch.setattr(
            config_loader,
            "get_repo_groups",
            lambda cfg: [{"repo_path": "repo", "main_branch": blank}],
        )
        monkeypatch.setattr(env.mod, "_main_branch_labels", env.real_main_branch_labels)
        # Would be purged when the labels were a known set without this branch.
        path = env.mod._get_branch_manifest_path("feature/x")
        path.write_text(json.dumps({"branch": "feature/x", "files": None}), encoding="utf-8")
        before = path.read_bytes()

        result = env.mod._purge_corrupt_overlay_manifest("feature/x", "[branch]", "corrupt")

        assert result is None  # the skip-the-overlay signal
        assert path.exists() and path.read_bytes() == before  # kept, untouched
        assert env.client.delete_calls == []
        # The label resolver stays silent; the purge logs the refusal once.
        assert len(env.warnings) == 1
        assert str(path) in env.warnings[0]
        assert "'feature/x'" in env.warnings[0]
        assert "Delete refused" in env.warnings[0]
        assert "The manifest is kept" in env.warnings[0]
