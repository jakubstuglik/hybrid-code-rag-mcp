# Copyright 2025-2026 Jakub Stuglik
# SPDX-License-Identifier: Apache-2.0

"""``_cleanup_stale_branches`` skips overlay manifests of the wrong shape.

A manifest file that parses but is an array, ``null``, a number or a string
used to abort the whole cleanup with ``AttributeError`` on ``.get``. A JSON
object can be malformed one level down as well: ``"files": null``,
``"files": []``, a file entry that is ``null``, ``"vector_ids": null`` or a
``branch`` that is an array (unhashable). Every such manifest is now skipped
with a warning that names the file and the reason, like an unreadable file,
and the other overlay manifests are still processed, whatever order ``glob``
returns them in. The real function runs against a temporary index folder;
Qdrant is faked.
"""

from __future__ import annotations

import json
import types
from pathlib import Path

import pytest

from src_test._index_rag_loader import FakeQdrantClient, load_index_rag, make_fake_config

PREFIX = "index_manifest_branch_"


@pytest.fixture
def env(tmp_path, monkeypatch):
    cfg = make_fake_config(tmp_path)
    mod = load_index_rag(cfg)
    client = FakeQdrantClient()
    warnings: list[str] = []
    monkeypatch.setattr(mod, "get_qdrant_client", lambda c: client)
    monkeypatch.setattr(mod, "_main_branch_labels", lambda: set())
    monkeypatch.setattr(mod, "log_warn", lambda msg="": warnings.append(str(msg)))
    monkeypatch.setattr(mod, "log", lambda msg="": None)
    return types.SimpleNamespace(
        mod=mod, index=Path(cfg.get_index_path()), client=client, warnings=warnings
    )


def _write(index: Path, name: str, content: str) -> Path:
    path = index / f"{PREFIX}{name}.json"
    path.write_text(content, encoding="utf-8")
    return path


def _overlay(branch: str, ids: list[str]) -> str:
    return json.dumps({"branch": branch, "files": {"a.py": {"vector_ids": ids}}})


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
    @pytest.mark.parametrize(("data", "reason"), MALFORMED_OBJECTS)
    def test_malformed_object_is_skipped_with_a_warning(self, env, data, reason):
        bad = _write(env.index, "bad", json.dumps(data))
        env.mod._cleanup_stale_branches(set())
        assert bad.exists()  # kept: nothing was deleted from disk or Qdrant
        assert env.client.delete_calls == []
        assert len(env.warnings) == 1
        assert env.warnings[0].startswith(f"Skipping branch manifest {bad}: ")
        assert reason in env.warnings[0]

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
        assert bad.exists()
        assert len(env.warnings) == 1
        assert str(bad) in env.warnings[0] and reason in env.warnings[0]
        # ids first, then the label sweep for a non-main branch
        assert len(env.client.delete_calls) == 2
        assert list(env.client.delete_calls[0]["points_selector"].points) == ["id1", "id2"]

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
        assert all(b.exists() for b in bad)
        assert len(env.warnings) == len(bad)
        assert all(any(str(b) in w for w in env.warnings) for b in bad)

    def test_non_object_and_malformed_object_are_both_skipped(self, env, monkeypatch):
        array = _write(env.index, "a_array", "[1, 2]")
        files_null = _write(env.index, "b_files_null", json.dumps({"branch": "bad", "files": None}))
        good = _write(env.index, "c_good", _overlay("gone", ["x"]))
        _in_glob_order(env, monkeypatch, [array, files_null, good])
        env.mod._cleanup_stale_branches(set())
        assert array.exists() and files_null.exists() and not good.exists()
        assert len(env.warnings) == 2
        assert "expected a JSON object, got list" in env.warnings[0]
        assert '"files" is NoneType' in env.warnings[1]

    def test_configured_overlay_with_malformed_files_warns_and_is_kept(self, env):
        kept = _write(env.index, "kept", json.dumps({"branch": "feature/keep", "files": None}))
        env.mod._cleanup_stale_branches({("repo", "feature/keep")})
        assert kept.exists()
        assert len(env.warnings) == 1
        assert str(kept) in env.warnings[0] and '"files" is NoneType' in env.warnings[0]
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
    @pytest.mark.parametrize(("data", "reason"), OTHER_BAD_FIELDS)
    def test_other_crashing_shapes_are_skipped_too(self, env, monkeypatch, data, reason):
        bad = _write(env.index, "a_bad", json.dumps(data))
        good = _write(env.index, "b_good", _overlay("gone", ["x"]))
        _in_glob_order(env, monkeypatch, [bad, good])
        env.mod._cleanup_stale_branches(set())
        assert bad.exists() and not good.exists()
        assert len(env.warnings) == 1
        assert str(bad) in env.warnings[0] and reason in env.warnings[0]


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
