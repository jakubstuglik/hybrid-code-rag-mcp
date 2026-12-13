"""Overlay manifest validation: one shared guard used by every reader.

``shared.overlay.overlay_manifest_problem`` is the validation helper behind
the corrupted-manifest guard. These readers skip a manifest it flags, with a
warning that names the file and the reason:

- ``_cleanup_stale_branches`` and ``_load_branch_manifest`` in ``index_rag.py``
- ``list_branch_overlays`` and ``load_overlay_manifests`` in ``shared.index_state``
- ``get_branch_tombstones`` in ``shared.branch_dedup``

A corrupted manifest is not deleted and does not crash the caller.
``_load_branch_manifest`` returns the empty structure.
``get_branch_tombstones`` returns an empty list. A corrupted manifest for a
configured branch is kept and still logs that warning. ``kind`` values
``false`` and ``0`` are rejected, so they are not treated as a missing kind
and cannot cause a stale overlay to be deleted. ``tombstones``, when present,
must be a list of strings.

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


class TestCleanupSkipsCorruptedManifests:
    @pytest.mark.parametrize(("data", "reason"), CORRUPTED_OBJECTS)
    def test_corrupted_manifest_is_kept_and_never_reaches_qdrant(self, env, data, reason):
        bad = _write(env.index, "bad", json.dumps(data))
        env.mod._cleanup_stale_branches(set())
        assert bad.exists()
        assert env.client.delete_calls == []
        assert len(env.warnings) == 1
        assert env.warnings[0].startswith(f"Skipping branch manifest {bad}: ")
        assert reason in env.warnings[0]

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
        assert kept.exists()
        assert len(env.warnings) == 1
        assert str(kept) in env.warnings[0] and '"files" is NoneType' in env.warnings[0]
        assert env.client.delete_calls == []

    def test_configured_overlay_with_bool_kind_warns_and_is_kept(self, env):
        kept = _write(
            env.index, "keep", json.dumps({"branch": "feature/keep", "kind": False, "files": {}})
        )
        env.mod._cleanup_stale_branches({("repo", "feature/keep")})
        assert kept.exists()
        assert len(env.warnings) == 1
        assert str(kept) in env.warnings[0] and '"kind" is bool' in env.warnings[0]
        assert env.client.delete_calls == []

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
