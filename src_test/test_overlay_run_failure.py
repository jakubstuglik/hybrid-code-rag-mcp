# Copyright 2025-2026 Jakub Stuglik
# SPDX-License-Identifier: Apache-2.0

"""A failed branch/tag overlay is counted, so the index run can report it.

Automation reads the indexer's exit code. An overlay whose diff or file read
failed leaves no success signature and is retried on the next run, so the run
must not report success. A missing ref, an up-to-date overlay or an empty diff
is not a failure.
"""

from __future__ import annotations

import types

import pytest

import shared.git_ops as git_ops
import shared.overlay as overlay
from src_test._index_rag_loader import FakeQdrantClient, load_index_rag, make_fake_config


@pytest.fixture
def env(tmp_path, monkeypatch):
    cfg = make_fake_config(tmp_path)
    mod = load_index_rag(cfg)
    return types.SimpleNamespace(mod=mod, cfg=cfg, tmp=tmp_path, mp=monkeypatch)


def _diff(name, changes):
    return types.SimpleNamespace(
        name=name,
        changes=changes,
        merge_base="mb",
        resolved_commit="rc",
        read_at="rc",
    )


def _setup(env, *, specs, diff_for, read_for=None, refresh_result=True, client=None):
    """Wire the indexer to fakes; ``diff_for(name)`` and ``read_for(name)`` drive it."""
    import config_loader

    mod, mp = env.mod, env.mp
    group = {"repo_path": str(env.tmp / "repo"), "main_branch": "master", "git_prefixes": []}
    stamps: list[dict] = []
    refresh_calls: list[dict] = []
    errors: list[str] = []
    warnings: list[str] = []
    blob_dirs = 0

    def _read_to_temp(_repo, _ref, paths):
        nonlocal blob_dirs
        blob_dirs += 1
        d = env.tmp / f"blobs-{blob_dirs}"
        d.mkdir(parents=True, exist_ok=True)
        for p in paths:
            (d / p).write_text(f"# {p}\n", encoding="utf-8")
        return str(d)

    mp.setattr(config_loader, "get_repo_groups", lambda cfg: [group])
    mp.setattr(overlay, "configured_overlays", lambda g: specs)
    mp.setattr(
        overlay,
        "diff_overlay",
        lambda _repo, _main, spec, **_kw: diff_for(spec["name"]),
    )
    mp.setattr(overlay, "overlay_signature", lambda _repo, _main, d, _group: f"sig-{d.name}")
    mp.setattr(overlay, "skip_when_diff_empty", lambda kind: True)
    mp.setattr(
        git_ops,
        "read_files_to_temp_dir",
        read_for if read_for is not None else _read_to_temp,
    )
    mp.setattr(mod, "_overlay_unchanged_since_last_run", lambda label, sig: False)
    mp.setattr(mod, "_collect_branch_extensions", lambda g: {".py"})
    mp.setattr(mod, "_map_git_path_to_file_key", lambda p, g: (p, {}))
    mp.setattr(mod, "_load_branch_manifest", lambda b: {"files": {}})
    mp.setattr(mod, "_save_branch_manifest", lambda b, m: None)
    mp.setattr(mod, "_stamp_overlay_manifest", lambda m, **kw: stamps.append(kw))
    mp.setattr(mod, "_cleanup_stale_branches", lambda configured: None)
    mp.setattr(mod, "log_refresh_changes", lambda *a, **k: None)
    mp.setattr(mod, "get_qdrant_client", lambda cfg: client or FakeQdrantClient())
    mp.setattr(mod, "log_error", lambda msg: errors.append(msg))
    mp.setattr(mod, "log_warn", lambda msg: warnings.append(msg))

    def _refresh(**kw):
        refresh_calls.append(kw)
        return refresh_result

    mp.setattr(mod, "perform_refresh_qdrant", _refresh)
    return types.SimpleNamespace(
        stamps=stamps, refresh_calls=refresh_calls, errors=errors, warnings=warnings
    )


BRANCH = {"name": "feature/x", "kind": "branch"}
OTHER = {"name": "feature/y", "kind": "branch"}


def test_diff_git_error_counts_one_failure_and_other_overlay_still_runs(env):
    def _diff_one(name):
        if name == "feature/x":
            raise git_ops.GitError("git command failed")
        return _diff(name, [("A", "y.py")])

    seen = _setup(env, specs=[BRANCH, OTHER], diff_for=_diff_one)
    assert env.mod.run_branch_overlay_indexing() == 1

    # The good overlay was indexed; the failed one never reached the manifest.
    assert [c["branch_label"] for c in seen.refresh_calls] == ["feature/y"]
    assert [s["name"] for s in seen.stamps] == ["feature/y"]
    assert any("Cannot diff" in msg for msg in seen.errors)
    assert not any("Cannot diff" in msg for msg in seen.warnings)


def test_diff_os_error_counts_one_failure_and_other_overlay_still_runs(env):
    def _diff_one(name):
        if name == "feature/x":
            raise FileNotFoundError("git is not installed")
        return _diff(name, [("A", "y.py")])

    seen = _setup(env, specs=[BRANCH, OTHER], diff_for=_diff_one)
    assert env.mod.run_branch_overlay_indexing() == 1
    assert [c["branch_label"] for c in seen.refresh_calls] == ["feature/y"]
    assert any("Cannot diff" in msg for msg in seen.errors)


def test_diff_unicode_decode_error_counts_one_failure_and_other_overlay_still_runs(env):
    def _diff_one(name):
        if name == "feature/x":
            raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")
        return _diff(name, [("A", "y.py")])

    seen = _setup(env, specs=[BRANCH, OTHER], diff_for=_diff_one)
    assert env.mod.run_branch_overlay_indexing() == 1
    assert [c["branch_label"] for c in seen.refresh_calls] == ["feature/y"]
    assert [s["name"] for s in seen.stamps] == ["feature/y"]
    assert any("Cannot diff" in msg for msg in seen.errors)
    assert not any("Cannot diff" in msg for msg in seen.warnings)


def test_diff_runtime_error_propagates(env):
    def _diff_one(name):
        if name == "feature/x":
            raise RuntimeError("bad config")
        return _diff(name, [("A", "y.py")])

    seen = _setup(env, specs=[BRANCH, OTHER], diff_for=_diff_one)
    with pytest.raises(RuntimeError, match="bad config"):
        env.mod.run_branch_overlay_indexing()
    assert seen.refresh_calls == []  # the run stopped before the next overlay


def test_exit_code_is_zero_and_silent_when_no_overlay_failed(env):
    errors: list[str] = []
    env.mp.setattr(env.mod, "log_error", lambda msg: errors.append(msg))
    assert env.mod.exit_code_for_overlay_failures(0) == 0
    assert errors == []


def test_exit_code_is_one_when_overlays_failed(env):
    errors: list[str] = []
    env.mp.setattr(env.mod, "log_error", lambda msg: errors.append(msg))
    assert env.mod.exit_code_for_overlay_failures(2) == 1
    assert any("incomplete" in msg for msg in errors)


def test_read_os_error_counts_one_failure_and_stores_no_signature(env):
    def _read_fail(_repo, _ref, _paths):
        raise OSError("temp dir unavailable")

    seen = _setup(
        env,
        specs=[BRANCH],
        diff_for=lambda name: _diff(name, [("A", "a.py")]),
        read_for=_read_fail,
    )
    assert env.mod.run_branch_overlay_indexing() == 1
    assert seen.refresh_calls == []
    assert seen.stamps[-1]["signature"] is None
    assert any("Cannot read files" in msg for msg in seen.errors)


def test_read_runtime_error_propagates(env):
    def _read_fail(_repo, _ref, _paths):
        raise RuntimeError("git read down")

    _setup(
        env,
        specs=[BRANCH],
        diff_for=lambda name: _diff(name, [("A", "a.py")]),
        read_for=_read_fail,
    )
    with pytest.raises(RuntimeError, match="git read down"):
        env.mod.run_branch_overlay_indexing()


def test_missing_ref_is_not_a_failure(env):
    seen = _setup(env, specs=[BRANCH], diff_for=lambda name: None)
    assert env.mod.run_branch_overlay_indexing() == 0
    assert not any("Cannot diff" in msg for msg in seen.errors)
    assert any("not found" in msg for msg in seen.warnings)


def test_refresh_failure_counts_one_failure_and_stores_no_signature(env):
    seen = _setup(
        env,
        specs=[BRANCH],
        diff_for=lambda name: _diff(name, [("A", "a.py")]),
        refresh_result=False,
    )
    assert env.mod.run_branch_overlay_indexing() == 1
    assert seen.refresh_calls
    assert seen.stamps[-1]["signature"] is None


def test_fully_successful_overlay_returns_zero(env):
    seen = _setup(env, specs=[BRANCH], diff_for=lambda name: _diff(name, [("A", "a.py")]))
    assert env.mod.run_branch_overlay_indexing() == 0
    assert seen.refresh_calls
    assert seen.stamps[-1]["signature"] == "sig-feature/x"
    assert seen.errors == []