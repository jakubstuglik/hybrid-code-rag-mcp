# Copyright 2025-2026 Jakub Stuglik
# SPDX-License-Identifier: Apache-2.0

"""``_cleanup_stale_branches`` and corrupted overlay manifests.

A manifest file that parses but is an array, ``null``, a number or a string
used to abort the whole cleanup with ``AttributeError`` on ``.get``. A JSON
object can be malformed one level down as well: ``"files": null``,
``"files": []``, a file entry that is ``null``, ``"vector_ids": null`` or a
``branch`` that is an array (unhashable). A corrupted manifest whose ``branch``
label is ambiguous (unreadable JSON, non-object root, missing, non-string or
empty ``branch``) is kept with one warning and zero Qdrant calls; a corrupted
manifest of a still-configured overlay or of a main-branch label is kept the
same way. A corrupted manifest of a stale overlay whose ``branch`` label is
unambiguous is purged: its points are deleted with the label-only
``branch ==`` filter (the manifest's own ``files``/``vector_ids`` are never
read) and the file is removed only after the delete succeeds; a failed delete
keeps the file untouched. The other overlay manifests are still processed,
whatever order ``glob`` returns them in. The real function runs against a
temporary index folder; Qdrant is faked.

The ``--clear`` body (``clear_collection_and_local_files``) is fail-closed
too: when ``delete_collection`` fails with a real error the exception
propagates and the manifest, branch manifests, journals and the SQLite file
all stay put; a successful delete removes every one of them.  A "collection
missing" error only counts as missing after ``collection_exists`` returns
exactly ``False``. ``True`` or any other value re-raises the original delete
error, and a failing exists check propagates that error. Local files stay.
"""

from __future__ import annotations

import json
import types
from pathlib import Path

import grpc
import pytest
from qdrant_client import models
from qdrant_client.http.exceptions import UnexpectedResponse

from shared.pending_points import JOURNAL_SUFFIX
from src_test._index_rag_loader import FakeQdrantClient, load_index_rag, make_fake_config



class _GrpcNotFound(grpc.RpcError):
    """gRPC ``NOT_FOUND`` with fixed ``details()``; no server needed."""

    def __init__(self, details: str) -> None:
        self._details = details

    def code(self) -> grpc.StatusCode:
        return grpc.StatusCode.NOT_FOUND

    def details(self) -> str:
        return self._details

    def __str__(self) -> str:
        return self._details


PREFIX = "index_manifest_branch_"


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


def _overlay(branch: str, ids: list[str]) -> str:
    return json.dumps({"branch": branch, "files": {"a.py": {"vector_ids": ids}}})


def _ambiguous(data: dict) -> bool:
    """True when the manifest's ``branch`` is not an unambiguous label.

    Unambiguous means a non-empty string, exactly what cleanup uses for the
    Qdrant filter; everything else (missing, null, bool, int, list, dict,
    empty or whitespace-only) is ambiguous and must never drive a delete.
    """
    branch = data.get("branch")
    return not (isinstance(branch, str) and branch.strip())


def _assert_label_only_filter(call: dict, label: str) -> None:
    """The selector is a single ``branch == label`` filter and nothing else."""
    selector = call["points_selector"]
    assert isinstance(selector, models.Filter)  # not a PointIdsList
    assert len(selector.must) == 1
    assert selector.must[0].key == "branch"
    assert selector.must[0].match.value == label
    assert not selector.should
    assert not selector.must_not


WRONG_SHAPES = [
    pytest.param("[]", "list", id="empty-array"),
    pytest.param('[{"branch": "old"}]', "list", id="array-of-objects"),
    pytest.param("null", "NoneType", id="null"),
    pytest.param("42", "int", id="number"),
    pytest.param('"old"', "str", id="string"),
    pytest.param("true", "bool", id="boolean"),
]


class TestNonObjectManifest:
    @pytest.mark.parametrize(("content", "type_name"), WRONG_SHAPES)
    def test_wrong_shape_is_skipped_with_a_warning(self, env, content, type_name):
        bad = _write(env.index, "bad", content)
        env.mod._cleanup_stale_branches(set())
        assert bad.exists()  # kept: nothing was deleted from disk or Qdrant
        assert env.client.delete_calls == []
        assert len(env.warnings) == 1
        assert str(bad) in env.warnings[0]
        assert "expected a JSON object" in env.warnings[0]
        assert type_name in env.warnings[0]

    @pytest.mark.parametrize("content", [p.values[0] for p in WRONG_SHAPES])
    def test_other_manifests_are_still_cleaned_up(self, env, content):
        # Names sort before and after the valid one, so either order is covered.
        before = _write(env.index, "a_bad", content)
        valid = _write(env.index, "m_old", _overlay("old-feature", ["id1", "id2"]))
        after = _write(env.index, "z_bad", content)
        env.mod._cleanup_stale_branches(set())
        assert not valid.exists()
        assert before.exists() and after.exists()
        assert len(env.warnings) == 2
        # ids first, then the label sweep for a non-main branch
        assert len(env.client.delete_calls) == 2
        assert list(env.client.delete_calls[0]["points_selector"].points) == ["id1", "id2"]

    def test_mixed_array_null_and_valid_manifests_do_not_raise(self, env):
        array = _write(env.index, "a_array", "[1, 2]")
        null = _write(env.index, "b_null", "null")
        valid = _write(env.index, "c_valid", _overlay("gone", ["x"]))
        env.mod._cleanup_stale_branches(set())
        assert array.exists() and null.exists() and not valid.exists()
        assert [("list" in w) or ("NoneType" in w) for w in env.warnings] == [True, True]

    def test_configured_valid_manifest_is_kept_next_to_a_bad_one(self, env):
        _write(env.index, "a_bad", "[]")
        kept = _write(env.index, "b_kept", _overlay("feature/keep", ["k1"]))
        env.mod._cleanup_stale_branches({("repo", "feature/keep")})
        assert kept.exists()
        assert env.client.delete_calls == []
        assert len(env.warnings) == 1

    def test_only_wrong_shapes_leave_qdrant_untouched(self, env):
        _write(env.index, "a", "[]")
        _write(env.index, "b", "null")
        env.mod._cleanup_stale_branches(set())
        assert env.client.delete_calls == []

    def test_object_without_a_branch_is_skipped_with_a_warning(self, env):
        # The writer always stores "branch", so a manifest without one is
        # corrupted: skipped with a warning, never deleted from disk or Qdrant.
        no_branch = _write(env.index, "nb", json.dumps({"files": {}}))
        env.mod._cleanup_stale_branches(set())
        assert no_branch.exists()
        assert env.client.delete_calls == []
        assert len(env.warnings) == 1
        assert str(no_branch) in env.warnings[0]
        assert '"branch" is NoneType' in env.warnings[0]


class TestUnreadableManifestUnchanged:
    def test_invalid_json_is_still_skipped_with_the_old_warning(self, env):
        bad = _write(env.index, "broken", "{not json")
        valid = _write(env.index, "ok", _overlay("old-feature", ["id1"]))
        env.mod._cleanup_stale_branches(set())
        assert bad.exists() and not valid.exists()
        assert len(env.warnings) == 1
        assert "Skipping unreadable branch manifest" in env.warnings[0]

    def test_empty_folder_does_nothing(self, env):
        env.mod._cleanup_stale_branches(set())
        assert env.warnings == []
        assert env.client.delete_calls == []


MALFORMED_OBJECTS = [
    pytest.param({"branch": "bad", "files": None}, '"files" is NoneType', id="files-null"),
    pytest.param({"branch": "bad", "files": []}, '"files" is list', id="files-array"),
    pytest.param(
        {"branch": "bad", "files": {"a.py": None}},
        "file entry 'a.py' in \"files\" is NoneType",
        id="file-entry-null",
    ),
    pytest.param(
        {"branch": "bad", "files": {"a.py": {"vector_ids": None}}},
        '"vector_ids" of file entry \'a.py\' is NoneType',
        id="vector-ids-null",
    ),
    pytest.param({"branch": ["bad"], "files": {}}, '"branch" is list', id="branch-array"),
]


def _in_glob_order(env, monkeypatch, paths: list[Path]) -> list[Path]:
    """Make the cleanup see *paths* in exactly this order, whatever the file system returns."""
    seen: list[Path] = []

    def fake_glob(self, pattern):
        assert pattern == f"{PREFIX}*.json"
        seen.extend(paths)
        return iter(paths)

    monkeypatch.setattr(type(env.index), "glob", fake_glob)
    return seen


class TestMalformedObjectFields:
    @pytest.mark.parametrize(
        ("data", "reason"), [p for p in MALFORMED_OBJECTS if _ambiguous(p.values[0])]
    )
    def test_malformed_object_with_ambiguous_branch_is_kept(self, env, data, reason):
        bad = _write(env.index, "bad", json.dumps(data))
        env.mod._cleanup_stale_branches(set())
        assert bad.exists()  # kept: ambiguous label, nothing deleted from disk or Qdrant
        assert env.client.delete_calls == []
        assert len(env.warnings) == 1
        assert env.warnings[0].startswith(f"Skipping branch manifest {bad}: ")
        assert reason in env.warnings[0]
        assert "ambiguous label" in env.warnings[0]

    @pytest.mark.parametrize(
        ("data", "reason"), [p for p in MALFORMED_OBJECTS if not _ambiguous(p.values[0])]
    )
    def test_malformed_object_with_stale_label_is_purged_and_removed(self, env, data, reason):
        bad = _write(env.index, "bad", json.dumps(data))
        env.mod._cleanup_stale_branches(set())
        assert not bad.exists()
        # Exactly one delete: the label-only filter for this manifest's label;
        # the corrupt files/vector_ids were never read into a point-id batch.
        assert len(env.client.delete_calls) == 1
        _assert_label_only_filter(env.client.delete_calls[0], "bad")
        assert len(env.warnings) == 1
        assert str(bad) in env.warnings[0]
        assert reason in env.warnings[0]
        assert "'bad'" in env.warnings[0]  # the label is named in quotes
        assert "skip" not in env.warnings[0].lower()  # not described as skipped

    @pytest.mark.parametrize(("data", "reason"), MALFORMED_OBJECTS)
    @pytest.mark.parametrize("bad_first", [True, False], ids=["bad-first", "good-first"])
    def test_good_manifest_is_cleaned_in_either_glob_order(self, env, monkeypatch, data, reason, bad_first):
        bad = _write(env.index, "bad", json.dumps(data))
        good = _write(env.index, "good", _overlay("old-feature", ["id1", "id2"]))
        order = [bad, good] if bad_first else [good, bad]
        seen = _in_glob_order(env, monkeypatch, order)
        env.mod._cleanup_stale_branches(set())
        assert seen == order
        assert not good.exists()
        # Ambiguous label: kept. Stale unambiguous label: purged and removed.
        assert bad.exists() == _ambiguous(data)
        # The good manifest always gets its point-id batch plus label sweep;
        # a purged corrupt manifest adds its own label-filter delete.
        expected = 2 if _ambiguous(data) else 3
        assert len(env.client.delete_calls) == expected
        id_batches = [
            c["points_selector"]
            for c in env.client.delete_calls
            if not isinstance(c["points_selector"], models.Filter)
        ]
        assert [list(sel.points) for sel in id_batches] == [["id1", "id2"]]
        assert len(env.warnings) == 1
        assert str(bad) in env.warnings[0] and reason in env.warnings[0]

    @pytest.mark.parametrize("bad_first", [True, False], ids=["bad-first", "good-first"])
    def test_all_malformed_shapes_mixed_with_two_good_manifests(self, env, monkeypatch, bad_first):
        bad = [
            _write(env.index, f"bad{i}", json.dumps(p.values[0]))
            for i, p in enumerate(MALFORMED_OBJECTS)
        ]
        good1 = _write(env.index, "good1", _overlay("gone-1", ["g1"]))
        good2 = _write(env.index, "good2", _overlay("gone-2", ["g2"]))
        order = bad + [good1, good2] if bad_first else [good1, good2] + bad
        _in_glob_order(env, monkeypatch, order)
        env.mod._cleanup_stale_branches(set())
        assert not good1.exists() and not good2.exists()
        # Ambiguous-label manifests are kept; stale unambiguous ones are purged.
        for path, param in zip(bad, MALFORMED_OBJECTS):
            assert path.exists() == _ambiguous(param.values[0])
        # One warning per corrupt manifest (skip or purge), none for the good ones.
        assert len(env.warnings) == len(bad)
        assert all(any(str(b) in w for w in env.warnings) for b in bad)
        # Two good manifests (ids batch + label sweep each) plus one purge
        # per corrupt manifest with an unambiguous label.
        expected = 4 + sum(1 for p in MALFORMED_OBJECTS if not _ambiguous(p.values[0]))
        assert len(env.client.delete_calls) == expected

    def test_non_object_root_is_kept_while_a_stale_malformed_object_is_purged(
        self, env, monkeypatch
    ):
        array = _write(env.index, "a_array", "[1, 2]")
        files_null = _write(env.index, "b_files_null", json.dumps({"branch": "bad", "files": None}))
        good = _write(env.index, "c_good", _overlay("gone", ["x"]))
        _in_glob_order(env, monkeypatch, [array, files_null, good])
        env.mod._cleanup_stale_branches(set())
        assert array.exists()  # ambiguous label: kept
        assert not files_null.exists()  # stale unambiguous label: purged and removed
        assert not good.exists()
        assert len(env.warnings) == 2
        assert "expected a JSON object, got list" in env.warnings[0]
        assert '"files" is NoneType' in env.warnings[1] and "'bad'" in env.warnings[1]
        # Purge filter first, then the good manifest's ids batch and label sweep.
        assert len(env.client.delete_calls) == 3
        _assert_label_only_filter(env.client.delete_calls[0], "bad")
        assert list(env.client.delete_calls[1]["points_selector"].points) == ["x"]

    def test_configured_overlay_with_malformed_files_warns_and_is_kept(self, env):
        kept = _write(env.index, "kept", json.dumps({"branch": "feature/keep", "files": None}))
        env.mod._cleanup_stale_branches({("repo", "feature/keep")})
        assert kept.exists()
        assert len(env.warnings) == 1
        assert str(kept) in env.warnings[0] and '"files" is NoneType' in env.warnings[0]
        assert "still configured" in env.warnings[0]
        assert env.client.delete_calls == []


OTHER_BAD_FIELDS = [
    pytest.param({"branch": {"name": "bad"}}, '"branch" is dict', id="branch-object"),
    pytest.param({"branch": "bad", "kind": ["tag"]}, '"kind" is list', id="kind-array"),
    pytest.param({"branch": "bad", "kind": False}, '"kind" is bool', id="kind-false"),
    pytest.param({"branch": "bad", "kind": 0}, '"kind" is int', id="kind-zero"),
    pytest.param({"branch": "bad", "files": "a.py"}, '"files" is str', id="files-string"),
    pytest.param({"branch": "bad", "files": {"a.py": "x"}}, "file entry 'a.py'", id="file-entry-string"),
    pytest.param(
        {"branch": "bad", "files": {"a.py": {"vector_ids": 5}}}, '"vector_ids"', id="vector-ids-number"
    ),
    pytest.param(
        {"branch": "bad", "files": {"a.py": {"vector_ids": "ab"}}},
        '"vector_ids"',
        id="vector-ids-string",
    ),
    pytest.param(
        {"branch": "bad", "files": {"a.py": {"vector_ids": {"0": 1}}}},
        '"vector_ids"',
        id="vector-ids-dict",
    ),
    pytest.param({"branch": 5}, '"branch" is int', id="branch-number"),
    pytest.param({"branch": True}, '"branch" is bool', id="branch-bool"),
    pytest.param({"branch": ""}, '"branch" is empty', id="branch-empty"),
    pytest.param({"branch": "   "}, '"branch" is empty', id="branch-whitespace"),
    pytest.param(
        {"branch": "bad", "files": {"a.py": {"vector_ids": [True]}}},
        "contains bool",
        id="vector-ids-bool-item",
    ),
    pytest.param({"branch": "bad", "tombstones": "gone.py"}, '"tombstones" is str', id="tombstones-string"),
    pytest.param({"branch": "bad", "tombstones": {"a": "gone.py"}}, '"tombstones" is dict', id="tombstones-dict"),
    pytest.param({"branch": "bad", "tombstones": [True]}, '"tombstones" contains bool', id="tombstones-bool-item"),
]


class TestOtherMalformedFields:
    @pytest.mark.parametrize(
        ("data", "reason"), [p for p in OTHER_BAD_FIELDS if _ambiguous(p.values[0])]
    )
    def test_ambiguous_shapes_are_kept_with_zero_qdrant_calls(self, env, monkeypatch, data, reason):
        bad = _write(env.index, "a_bad", json.dumps(data))
        good = _write(env.index, "b_good", _overlay("gone", ["x"]))
        _in_glob_order(env, monkeypatch, [bad, good])
        env.mod._cleanup_stale_branches(set())
        assert bad.exists() and not good.exists()
        # Only the good manifest reaches Qdrant: its ids batch and label sweep.
        assert len(env.client.delete_calls) == 2
        assert len(env.warnings) == 1
        assert str(bad) in env.warnings[0] and reason in env.warnings[0]

    @pytest.mark.parametrize(
        ("data", "reason"), [p for p in OTHER_BAD_FIELDS if not _ambiguous(p.values[0])]
    )
    def test_stale_shapes_are_purged_with_their_label_filter(self, env, data, reason):
        bad = _write(env.index, "a_bad", json.dumps(data))
        env.mod._cleanup_stale_branches(set())
        assert not bad.exists()
        # Exactly one delete: the label-only filter for this manifest's label.
        assert len(env.client.delete_calls) == 1
        _assert_label_only_filter(env.client.delete_calls[0], "bad")
        assert len(env.warnings) == 1
        assert str(bad) in env.warnings[0] and reason in env.warnings[0]
        assert "'bad'" in env.warnings[0]
        assert "skip" not in env.warnings[0].lower()  # not described as skipped


class TestCorruptedStaleManifestPurge:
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

    def test_purge_removes_the_manifest_journal_and_histogram(self, env):
        bad = _write(env.index, "bad", json.dumps({"branch": "stale-x", "files": None}))
        journal = bad.with_name(bad.name + ".pending.jsonl")
        journal.write_text("", encoding="utf-8")
        histogram = bad.with_name(bad.name.replace("index_manifest_branch_", "chunk_histogram_branch_", 1))
        histogram.write_text("{}", encoding="utf-8")
        env.mod._cleanup_stale_branches(set())
        assert not bad.exists() and not journal.exists() and not histogram.exists()
        assert len(env.client.delete_calls) == 1
        assert len(env.warnings) == 1

    def test_main_branch_label_refuses_the_delete(self, env, monkeypatch):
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
        assert bad.read_bytes() == before  # manifest bytes unchanged: not unlinked, not rewritten
        data = json.loads(bad.read_text(encoding="utf-8"))
        assert data["files"] is None  # still corrupt, not a valid replacement manifest
        assert "overlay_signature" not in data
        assert len(env.warnings) == 1
        assert "Failed to delete" in env.warnings[0]
        assert "retries" in env.warnings[0]
        assert str(bad) in env.warnings[0]
        assert "skip" not in env.warnings[0].lower()  # no duplicate "skipping" warning

    def test_failed_unlink_keeps_the_manifest_and_warns_once(self, env, monkeypatch):
        bad = _write(env.index, "bad", json.dumps({"branch": "stale-x", "files": None}))
        before = bad.read_bytes()
        real_unlink = Path.unlink

        def unlink(path, *args, **kwargs):
            if path == bad:
                raise OSError(1, "permission denied")
            return real_unlink(path, *args, **kwargs)

        monkeypatch.setattr(Path, "unlink", unlink)
        env.mod._cleanup_stale_branches(set())
        assert bad.exists() and bad.read_bytes() == before  # kept, unchanged
        assert len(env.client.delete_calls) == 1
        _assert_label_only_filter(env.client.delete_calls[0], "stale-x")
        assert len(env.warnings) == 1
        assert "removed the manifest" not in env.warnings[0]  # no false success claim
        assert "Deleted Qdrant points" in env.warnings[0]
        assert "could not be removed" in env.warnings[0]
        assert "permission denied" in env.warnings[0]  # the exception is included
        assert str(bad) in env.warnings[0]
        assert "skip" not in env.warnings[0].lower()

    def test_corrupt_stale_manifest_does_not_block_a_later_valid_manifest(self, env, monkeypatch):
        corrupt = _write(env.index, "a_corrupt", json.dumps({"branch": "stale-x", "files": None}))
        good = _write(env.index, "z_good", _overlay("gone", ["x"]))
        _in_glob_order(env, monkeypatch, [corrupt, good])
        env.mod._cleanup_stale_branches(set())
        assert not corrupt.exists() and not good.exists()
        assert len(env.warnings) == 1
        assert str(corrupt) in env.warnings[0] and '"files" is NoneType' in env.warnings[0]
        # Purge filter first, then the valid manifest's ids batch and label sweep.
        assert len(env.client.delete_calls) == 3
        _assert_label_only_filter(env.client.delete_calls[0], "stale-x")
        assert list(env.client.delete_calls[1]["points_selector"].points) == ["x"]


WELL_FORMED = [
    pytest.param({"branch": "gone"}, id="no-files"),
    pytest.param({"branch": "gone", "files": {}}, id="empty-files"),
    pytest.param({"branch": "gone", "files": {"a.py": {}}}, id="no-vector-ids"),
    pytest.param({"branch": "gone", "files": {"a.py": {"vector_ids": []}}}, id="empty-vector-ids"),
    pytest.param(
        {"branch": "gone", "files": {"a.py": {"vector_ids": ["uuid", 7]}}}, id="int-vector-ids"
    ),
    pytest.param({"branch": "gone", "kind": "tag"}, id="tag-kind"),
]


class TestWellFormedManifestsUnchanged:
    @pytest.mark.parametrize("data", WELL_FORMED)
    def test_well_formed_stale_manifest_is_still_cleaned_without_warning(self, env, data):
        stale = _write(env.index, "stale", json.dumps(data))
        env.mod._cleanup_stale_branches(set())
        assert not stale.exists()
        assert env.warnings == []
        assert env.client.delete_calls  # the label sweep (and ids, if any) ran


class TestMainBranchLabelsFailClosed:
    """``_main_branch_labels`` returns ``None`` when the main branches cannot
    be resolved, and every deletion path then refuses and keeps the manifests."""

    def _make_labels_unresolvable(self, env, monkeypatch):
        """Real ``_main_branch_labels`` + a ``get_repo_groups`` that raises."""
        import config_loader

        def boom(cfg):
            raise RuntimeError("broken config")

        monkeypatch.setattr(config_loader, "get_repo_groups", boom)
        monkeypatch.setattr(env.mod, "_main_branch_labels", env.real_main_branch_labels)

    def test_returns_none_when_repo_groups_raise(self, env, monkeypatch):
        self._make_labels_unresolvable(env, monkeypatch)
        assert env.mod._main_branch_labels() is None
        assert any("Could not resolve main branch labels" in w for w in env.warnings)

    def test_returns_the_label_set_on_success(self, env, monkeypatch):
        import config_loader

        groups = [
            {"main_branch": "master"},
            {"main_branch": "develop"},
        ]
        monkeypatch.setattr(config_loader, "get_repo_groups", lambda cfg: groups)
        monkeypatch.setattr(env.mod, "_main_branch_labels", env.real_main_branch_labels)
        assert env.mod._main_branch_labels() == {"master", "develop"}

    def test_padded_main_branch_labels_are_stripped(self, env, monkeypatch):
        """Padded names yield the stripped labels, not the padded strings."""
        import config_loader

        groups = [
            {"main_branch": " master "},
            {"main_branch": "\tdevelop\n"},
        ]
        monkeypatch.setattr(config_loader, "get_repo_groups", lambda cfg: groups)
        monkeypatch.setattr(env.mod, "_main_branch_labels", env.real_main_branch_labels)
        assert env.mod._main_branch_labels() == {"master", "develop"}

    @pytest.mark.parametrize(
        "group",
        [
            pytest.param({"main_branch": ""}, id="empty"),
            pytest.param({"main_branch": "  "}, id="whitespace"),
            pytest.param({"main_branch": None}, id="none"),
            pytest.param({}, id="missing"),
        ],
    )
    def test_blank_or_missing_main_branch_returns_none(self, env, monkeypatch, group):
        """A blank, whitespace-only, None or missing label is unknown (None)."""
        import config_loader

        monkeypatch.setattr(config_loader, "get_repo_groups", lambda cfg: [group])
        monkeypatch.setattr(env.mod, "_main_branch_labels", env.real_main_branch_labels)
        assert env.mod._main_branch_labels() is None

    def test_mix_of_valid_and_blank_groups_returns_none(self, env, monkeypatch):
        """One blank group poisons the whole set: None, never a partial set."""
        import config_loader

        groups = [
            {"main_branch": "master"},
            {"main_branch": "  "},
            {"main_branch": "develop"},
        ]
        monkeypatch.setattr(config_loader, "get_repo_groups", lambda cfg: groups)
        monkeypatch.setattr(env.mod, "_main_branch_labels", env.real_main_branch_labels)
        assert env.mod._main_branch_labels() is None

    @pytest.mark.parametrize("blank", ["", "  "])
    def test_blank_main_branch_refuses_every_delete_and_keeps_manifests(
        self, env, monkeypatch, blank
    ):
        """A blank main_branch makes labels unknown: cleanup refuses all deletes."""
        import config_loader

        monkeypatch.setattr(
            config_loader,
            "get_repo_groups",
            lambda cfg: [{"repo_path": "repo", "main_branch": blank}],
        )
        monkeypatch.setattr(env.mod, "_main_branch_labels", env.real_main_branch_labels)
        # Both manifests would be deleted when the labels were a known set
        # without this branch: the corrupt one by the label-only purge,
        # the well-formed one by the ids batch plus the label sweep.
        corrupt = _write(env.index, "bad", json.dumps({"branch": "stale-x", "files": None}))
        stale = _write(env.index, "gone", _overlay("old-feature", ["id1"]))
        env.mod._cleanup_stale_branches(set())
        assert corrupt.exists() and stale.exists()
        assert env.client.delete_calls == []
        # The label resolver stays silent; cleanup logs the refusal once.
        assert len(env.warnings) == 1
        assert "Main branch labels are unknown" in env.warnings[0]
        assert "deletion refused" in env.warnings[0]

    def test_unknown_main_branches_refuse_every_delete_and_keep_manifests(
        self, env, monkeypatch
    ):
        self._make_labels_unresolvable(env, monkeypatch)
        # Both manifests would be deleted when the labels were a known set
        # without their branches: the corrupt one by the label-only purge,
        # the well-formed one by the ids batch plus the label sweep.
        corrupt = _write(env.index, "bad", json.dumps({"branch": "stale-x", "files": None}))
        stale = _write(env.index, "gone", _overlay("old-feature", ["id1"]))
        env.mod._cleanup_stale_branches(set())
        assert corrupt.exists() and stale.exists()
        assert env.client.delete_calls == []
        # One warning from the label resolution, one refusing the deletion.
        assert len(env.warnings) == 2
        assert "Could not resolve main branch labels" in env.warnings[0]
        assert "Main branch labels are unknown" in env.warnings[1]
        assert "deletion refused" in env.warnings[1]


class _ClearClient:
    """Fake Qdrant client for the --clear body: records the delete and exists calls."""

    def __init__(
        self,
        fail: bool = False,
        result: bool | None = True,
        exc: Exception | None = None,
        exists: bool | None = False,
        exists_exc: Exception | None = None,
    ) -> None:
        self._fail = fail
        self._result = result
        self._exc = exc
        self._exists = exists
        self._exists_exc = exists_exc
        self.deleted: list[str] = []
        self.exists_calls: list[str] = []

    def collection_exists(self, collection_name: str) -> bool | None:
        self.exists_calls.append(collection_name)
        if self._exists_exc is not None:
            raise self._exists_exc
        return self._exists

    def delete_collection(self, collection_name: str) -> bool | None:
        if self._exc is not None:
            raise self._exc
        if self._fail:
            raise RuntimeError("simulated collection delete failure")
        self.deleted.append(collection_name)
        return self._result


def _make_local_files(env) -> tuple[Path, Path, Path, Path]:
    """Manifest, one branch manifest, one journal and the SQLite file."""
    manifest = env.index / "index_manifest.json"
    manifest.write_text(json.dumps({"files": {}}), encoding="utf-8")
    branch = _write(env.index, "old", _overlay("old-feature", ["id1"]))
    journal = env.index / ("index_manifest" + JOURNAL_SUFFIX)
    journal.write_text("", encoding="utf-8")
    sqlite_path = env.mod.get_sqlite_path(str(env.index))
    sqlite_path.write_bytes(b"")
    return manifest, branch, journal, sqlite_path


class TestClearCollectionAndLocalFiles:
    """The --clear body is fail-closed around the collection delete: a real
    error propagates and every local file stays; a "collection missing" error
    is success and local files are still removed only after ``collection_exists``
    returns exactly ``False``."""

    def test_failed_delete_raises_and_keeps_every_local_file(self, env):
        files = _make_local_files(env)
        client = _ClearClient(fail=True)
        with pytest.raises(RuntimeError):
            env.mod.clear_collection_and_local_files(client)
        for path in files:
            assert path.exists(), f"{path.name} must survive a failed delete"
        assert client.deleted == []
        assert client.exists_calls == []

    def test_successful_delete_removes_every_local_file(self, env, monkeypatch):
        files = _make_local_files(env)
        client = _ClearClient()
        lines: list[str] = []
        monkeypatch.setattr(env.mod, "log", lambda msg="": lines.append(str(msg)))
        env.mod.clear_collection_and_local_files(client)
        assert client.deleted == [env.mod.config.COLLECTION_NAME]
        assert client.exists_calls == []  # a real delete needs no exists check
        for path in files:
            assert not path.exists(), f"{path.name} must be removed on success"
        assert any(f"Deleted collection '{env.mod.config.COLLECTION_NAME}'" in line for line in lines)

    def test_successful_delete_without_manifest_does_not_raise(self, env):
        client = _ClearClient()
        env.mod.clear_collection_and_local_files(client)
        assert client.deleted == [env.mod.config.COLLECTION_NAME]

    def test_missing_collection_is_success_and_local_files_are_removed(self, env, monkeypatch):
        exc = UnexpectedResponse(
            status_code=404,
            reason_phrase="Not Found",
            content=b"Collection `x` doesn't exist",
            headers={},
        )
        files = _make_local_files(env)
        client = _ClearClient(exc=exc)
        lines: list[str] = []
        monkeypatch.setattr(env.mod, "log", lambda msg="": lines.append(str(msg)))
        env.mod.clear_collection_and_local_files(client)  # no raise
        assert client.exists_calls == [env.mod.config.COLLECTION_NAME]
        for path in files:
            assert not path.exists(), f"{path.name} must be removed when the collection is missing"
        assert client.deleted == []
        assert not any("Deleted collection" in line for line in lines)
        assert any("does not exist" in line for line in lines)

    @pytest.mark.parametrize(
        "exc",
        [
            pytest.param(
                UnexpectedResponse(
                    status_code=500,
                    reason_phrase="Internal Server Error",
                    content=b"Collection `x` is broken",
                    headers={},
                ),
                id="status-500",
            ),
            pytest.param(ConnectionError("connection refused"), id="connection-error"),
            pytest.param(AssertionError("Delete collection returned None"), id="assert-result-none"),
            pytest.param(
                UnexpectedResponse(status_code=404, reason_phrase="Not Found", content=b"404 Not Found", headers={}),
                id="bare-404",
            ),
        ],
    )
    def test_real_delete_error_raises_and_keeps_every_local_file(self, env, exc):
        files = _make_local_files(env)
        client = _ClearClient(exc=exc)
        with pytest.raises(type(exc)):
            env.mod.clear_collection_and_local_files(client)
        for path in files:
            assert path.exists(), f"{path.name} must survive a failed delete"
        assert client.deleted == []
        assert client.exists_calls == []  # a rejected "missing" error needs no exists check

    def test_falsy_delete_result_still_removes_local_files(self, env, monkeypatch):
        files = _make_local_files(env)
        client = _ClearClient(result=False)
        lines: list[str] = []
        monkeypatch.setattr(env.mod, "log", lambda msg="": lines.append(str(msg)))
        env.mod.clear_collection_and_local_files(client)
        for path in files:
            assert not path.exists(), f"{path.name} must be removed on a falsy delete result"
        assert client.deleted == [env.mod.config.COLLECTION_NAME]
        assert client.exists_calls == []  # a falsy result needs no exists check
        assert not any("Deleted collection" in line for line in lines)
        assert any("Nothing was deleted" in line for line in lines)

    def test_none_delete_result_is_unknown_and_keeps_every_local_file(self, env, monkeypatch):
        files = _make_local_files(env)
        client = _ClearClient(result=None)
        lines: list[str] = []
        monkeypatch.setattr(env.mod, "log", lambda msg="": lines.append(str(msg)))
        with pytest.raises(RuntimeError):
            env.mod.clear_collection_and_local_files(client)
        for path in files:
            assert path.exists(), f"{path.name} must survive an unknown delete result"
        assert client.exists_calls == []  # a None result needs no exists check
        assert any("unknown" in line for line in env.warnings)
        assert not any("Nothing was deleted" in line for line in lines)

    def test_gateway_404_with_exists_true_reraises_and_keeps_files(self, env, monkeypatch):
        exc = UnexpectedResponse(
            status_code=404,
            reason_phrase="Not Found",
            content=b"Collection `x` doesn't exist",
            headers={},
        )
        files = _make_local_files(env)
        client = _ClearClient(exc=exc, exists=True)
        lines: list[str] = []
        monkeypatch.setattr(env.mod, "log", lambda msg="": lines.append(str(msg)))
        with pytest.raises(UnexpectedResponse):
            env.mod.clear_collection_and_local_files(client)
        assert client.exists_calls == [env.mod.config.COLLECTION_NAME]
        for path in files:
            assert path.exists(), f"{path.name} must survive an unconfirmed 404"
        assert not any("does not exist" in line for line in lines)
        assert not any("Deleted collection" in line for line in lines)

    def test_gateway_404_with_exists_check_error_reraises_and_keeps_files(self, env):
        exc = UnexpectedResponse(
            status_code=404,
            reason_phrase="Not Found",
            content=b"Collection `x` doesn't exist",
            headers={},
        )
        files = _make_local_files(env)
        client = _ClearClient(exc=exc, exists_exc=RuntimeError("exists check failed"))
        with pytest.raises(RuntimeError, match="exists check failed"):
            env.mod.clear_collection_and_local_files(client)
        assert client.exists_calls == [env.mod.config.COLLECTION_NAME]
        for path in files:
            assert path.exists(), f"{path.name} must survive a failed exists check"

    def test_gateway_404_with_exists_none_reraises_and_keeps_files(self, env):
        exc = UnexpectedResponse(
            status_code=404,
            reason_phrase="Not Found",
            content=b"Collection `x` doesn't exist",
            headers={},
        )
        files = _make_local_files(env)
        client = _ClearClient(exc=exc, exists=None)
        with pytest.raises(UnexpectedResponse):
            env.mod.clear_collection_and_local_files(client)
        assert client.exists_calls == [env.mod.config.COLLECTION_NAME]
        for path in files:
            assert path.exists(), f"{path.name} must survive a non-False exists result"

    def test_grpc_not_found_collection_confirmed_missing_removes_files(self, env):
        exc = _GrpcNotFound("Collection `x` not found")
        files = _make_local_files(env)
        client = _ClearClient(exc=exc, exists=False)
        env.mod.clear_collection_and_local_files(client)  # no raise
        assert client.exists_calls == [env.mod.config.COLLECTION_NAME]
        for path in files:
            assert not path.exists(), f"{path.name} must be removed for a confirmed gRPC 404"

    def test_grpc_not_found_collection_confirmed_still_present_reraises(self, env):
        exc = _GrpcNotFound("Collection `x` not found")
        files = _make_local_files(env)
        client = _ClearClient(exc=exc, exists=True)
        with pytest.raises(grpc.RpcError):
            env.mod.clear_collection_and_local_files(client)
        assert client.exists_calls == [env.mod.config.COLLECTION_NAME]
        for path in files:
            assert path.exists(), f"{path.name} must survive an unconfirmed gRPC NOT_FOUND"

    def test_local_value_error_confirmed_missing_removes_files(self, env):
        exc = ValueError(f"Collection {env.mod.config.COLLECTION_NAME} not found")
        files = _make_local_files(env)
        client = _ClearClient(exc=exc, exists=False)
        env.mod.clear_collection_and_local_files(client)  # no raise
        assert client.exists_calls == [env.mod.config.COLLECTION_NAME]
        for path in files:
            assert not path.exists(), f"{path.name} must be removed for a confirmed local 404"

    def test_local_value_error_confirmed_still_present_reraises(self, env):
        exc = ValueError(f"Collection {env.mod.config.COLLECTION_NAME} not found")
        files = _make_local_files(env)
        client = _ClearClient(exc=exc, exists=True)
        with pytest.raises(ValueError):
            env.mod.clear_collection_and_local_files(client)
        assert client.exists_calls == [env.mod.config.COLLECTION_NAME]
        for path in files:
            assert path.exists(), f"{path.name} must survive an unconfirmed local ValueError"

    def test_point_not_found_value_error_reraises_without_exists_check(self, env):
        exc = ValueError("Point 42 not found")
        files = _make_local_files(env)
        client = _ClearClient(exc=exc)
        with pytest.raises(ValueError):
            env.mod.clear_collection_and_local_files(client)
        assert client.exists_calls == []
        for path in files:
            assert path.exists(), f"{path.name} must survive a point-level error"

    def test_grpc_not_found_point_reraises_without_exists_check(self, env):
        exc = _GrpcNotFound("Point 42 not found")
        files = _make_local_files(env)
        client = _ClearClient(exc=exc)
        with pytest.raises(grpc.RpcError):
            env.mod.clear_collection_and_local_files(client)
        assert client.exists_calls == []
        for path in files:
            assert path.exists(), f"{path.name} must survive a point-level gRPC error"
