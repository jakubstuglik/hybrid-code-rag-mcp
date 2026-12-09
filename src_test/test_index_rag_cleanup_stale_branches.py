# Copyright 2025-2026 Jakub Stuglik
# SPDX-License-Identifier: Apache-2.0

"""``_cleanup_stale_branches`` skips overlay manifests that are not JSON objects.

A manifest file that parses but is an array, ``null``, a number or a string
used to abort the whole cleanup with ``AttributeError`` on ``.get``. It is
now skipped with a warning, like an unreadable file, and the other overlay
manifests are still processed. The real function runs against a temporary
index folder; Qdrant is faked.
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

    def test_object_without_a_branch_is_still_ignored_silently(self, env):
        no_branch = _write(env.index, "nb", json.dumps({"files": {}}))
        env.mod._cleanup_stale_branches(set())
        assert no_branch.exists()
        assert env.warnings == []
        assert env.client.delete_calls == []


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
