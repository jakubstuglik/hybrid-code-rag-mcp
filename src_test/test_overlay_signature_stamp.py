# Copyright 2025-2026 Jakub Stuglik
# SPDX-License-Identifier: Apache-2.0

"""Overlay signature is stored only after a run whose Qdrant work all succeeded.

The signature lets the next run skip an overlay whose refs did not move. If
it were stored after a failed embed or delete (Qdrant restart, timeout), the
overlay would stay incomplete until the branch moved again. Unreadable or
unhashable files also block the success signature.
"""

from __future__ import annotations

import types
from pathlib import Path

import pytest

import shared.git_ops as git_ops
import shared.overlay as overlay
from src_test._index_rag_loader import FakeQdrantClient, load_index_rag, make_fake_config


@pytest.fixture
def env(tmp_path, monkeypatch):
    cfg = make_fake_config(tmp_path)
    mod = load_index_rag(cfg)
    return types.SimpleNamespace(mod=mod, cfg=cfg, tmp=tmp_path, mp=monkeypatch)


def _setup(env, *, changes, old_keys=(), refresh_result=True, client=None):
    import config_loader
    import shared.git_ops as git_ops
    import shared.overlay as overlay

    mod, mp = env.mod, env.mp
    group = {"repo_path": str(env.tmp / "repo"), "main_branch": "master", "git_prefixes": []}
    manifest = {"files": {k: {"hash": "old", "vector_ids": [f"{k}#0"]} for k in old_keys}}
    stamps: list[dict] = []
    refresh_calls: list[dict] = []

    def _read_to_temp(repo, ref, paths):
        d = env.tmp / "blobs"
        d.mkdir(exist_ok=True)
        for p in paths:
            (d / p).write_text(f"# {p}\n", encoding="utf-8")
        return str(d)

    mp.setattr(config_loader, "get_repo_groups", lambda cfg: [group])
    mp.setattr(overlay, "configured_overlays", lambda g: [{"name": "feature/x", "kind": "branch"}])
    mp.setattr(
        overlay,
        "diff_overlay",
        lambda *a, **k: types.SimpleNamespace(
            changes=changes, merge_base="mb", resolved_commit="rc", read_at="rc"
        ),
    )
    mp.setattr(overlay, "overlay_signature", lambda *a, **k: "sig-1")
    mp.setattr(overlay, "skip_when_diff_empty", lambda kind: True)
    mp.setattr(git_ops, "read_files_to_temp_dir", _read_to_temp)
    mp.setattr(mod, "_overlay_unchanged_since_last_run", lambda label, sig: False)
    mp.setattr(mod, "_collect_branch_extensions", lambda g: {".py"})
    mp.setattr(mod, "_map_git_path_to_file_key", lambda p, g: (p, {}))
    mp.setattr(mod, "_load_branch_manifest", lambda b: manifest)
    mp.setattr(mod, "_save_branch_manifest", lambda b, m: None)
    mp.setattr(mod, "_stamp_overlay_manifest", lambda m, **kw: stamps.append(kw))
    mp.setattr(mod, "_cleanup_stale_branches", lambda configured: None)
    mp.setattr(mod, "log_refresh_changes", lambda *a, **k: None)
    mp.setattr(mod, "get_qdrant_client", lambda cfg: client or FakeQdrantClient())

    def _refresh(**kw):
        refresh_calls.append(kw)
        return refresh_result

    mp.setattr(mod, "perform_refresh_qdrant", _refresh)
    return stamps, refresh_calls


def test_signature_stamped_after_successful_embed(env):
    stamps, calls = _setup(env, changes=[("A", "a.py")], refresh_result=True)
    env.mod.run_branch_overlay_indexing()
    assert calls and stamps[-1]["signature"] == "sig-1"


@pytest.mark.parametrize("result", [False, None])
def test_signature_not_stamped_after_failed_embed(env, result):
    stamps, calls = _setup(env, changes=[("A", "a.py")], refresh_result=result)
    env.mod.run_branch_overlay_indexing()
    assert calls
    assert stamps[-1]["signature"] is None
    # Progress fields are still recorded.
    assert stamps[-1]["merge_base"] == "mb"


def test_signature_not_stamped_after_failed_overlay_delete(env):
    client = FakeQdrantClient(fail_delete_on_calls={1})
    stamps, calls = _setup(
        env, changes=[("D", "gone.py")], old_keys=["stale.py"], client=client
    )
    env.mod.run_branch_overlay_indexing()
    assert not calls  # delete-only overlay
    assert stamps[-1]["signature"] is None


def test_signature_stamped_after_successful_overlay_delete(env):
    stamps, _ = _setup(env, changes=[("D", "gone.py")], old_keys=["stale.py"])
    env.mod.run_branch_overlay_indexing()
    assert stamps[-1]["signature"] == "sig-1"


def test_overlay_delete_is_journaled_before_qdrant(env):
    seen: list[bool] = []
    journal = env.mod._pending_journal_path("feature/x")

    class _Client(FakeQdrantClient):
        def delete(self, **kwargs):
            seen.append(journal.exists())
            raise RuntimeError("down")

    _setup(env, changes=[("D", "gone.py")], old_keys=["stale.py"], client=_Client())
    env.mod.run_branch_overlay_indexing()
    assert seen == [True]
    # The failed delete stays in the journal for the next run.
    assert journal.exists()


def _raise_hash(_path):
    raise RuntimeError("hash down")


def test_hash_failure_does_not_delete_manifest_file(env):
    client = FakeQdrantClient()
    stamps, _ = _setup(
        env, changes=[("M", "a.py")], old_keys=["a.py"], client=client
    )
    env.mp.setattr(env.mod, "compute_file_hash", _raise_hash)
    env.mod.run_branch_overlay_indexing()
    assert client.delete_calls == []
    assert stamps[-1]["signature"] is None


def test_hash_failure_of_new_file_does_not_store_success_signature(env):
    client = FakeQdrantClient()
    stamps, _ = _setup(env, changes=[("A", "b.py")], client=client)
    env.mp.setattr(env.mod, "compute_file_hash", _raise_hash)
    env.mod.run_branch_overlay_indexing()
    assert client.delete_calls == []
    assert stamps[-1]["signature"] is None


def test_unreadable_temp_file_does_not_delete_manifest_file(env):
    client = FakeQdrantClient()
    stamps, _ = _setup(env, changes=[("M", "a.py")], old_keys=["a.py"], client=client)

    def _read_empty_dir(_repo, _ref, _paths):
        d = env.tmp / "empty-blobs"
        d.mkdir(exist_ok=True)
        return str(d)

    env.mp.setattr(git_ops, "read_files_to_temp_dir", _read_empty_dir)
    env.mod.run_branch_overlay_indexing()
    assert client.delete_calls == []
    assert stamps[-1]["signature"] is None


def test_falsy_temp_dir_does_not_delete_manifest_file(env):
    client = FakeQdrantClient()
    stamps, _ = _setup(env, changes=[("M", "a.py")], old_keys=["a.py"], client=client)

    env.mp.setattr(git_ops, "read_files_to_temp_dir", lambda _repo, _ref, _paths: None)
    env.mod.run_branch_overlay_indexing()
    assert client.delete_calls == []
    assert stamps[-1]["signature"] is None


def test_git_read_failure_does_not_abort_the_run(env):
    client = FakeQdrantClient()
    stamps, _ = _setup(
        env, changes=[("M", "a.py")], old_keys=["a.py"], client=client
    )
    cleaned: list = []
    env.mp.setattr(
        env.mod, "_cleanup_stale_branches", lambda configured: cleaned.append(configured)
    )

    def _read_fail(_repo, _ref, _paths):
        raise OSError("temp dir unavailable")

    env.mp.setattr(git_ops, "read_files_to_temp_dir", _read_fail)
    assert env.mod.run_branch_overlay_indexing() == 1
    assert client.delete_calls == []
    assert stamps[-1]["signature"] is None
    assert cleaned  # cleanup ran: the function did not abort before it


def test_diff_failure_does_not_abort_the_run(env):
    client = FakeQdrantClient()
    stamps, _ = _setup(env, changes=[("A", "a.py")], client=client)
    cleaned: list = []
    env.mp.setattr(
        env.mod, "_cleanup_stale_branches", lambda configured: cleaned.append(configured)
    )

    def _diff_fail(*_args, **_kwargs):
        raise git_ops.GitError("diff down")

    env.mp.setattr(overlay, "diff_overlay", _diff_fail)
    assert env.mod.run_branch_overlay_indexing() == 1
    assert stamps == []  # no stamp at all: the overlay was skipped before indexing
    assert client.delete_calls == []
    assert cleaned


def test_missing_temp_file_among_readable_does_not_delete_manifest_file(env):
    client = FakeQdrantClient()
    stamps, _ = _setup(
        env,
        changes=[("M", "a.py"), ("M", "b.py")],
        old_keys=["a.py", "b.py"],
        client=client,
    )

    def _read_only_a(_repo, _ref, _paths):
        d = env.tmp / "partial-blobs"
        d.mkdir(exist_ok=True)
        (d / "a.py").write_text("# a\n", encoding="utf-8")
        return str(d)

    env.mp.setattr(git_ops, "read_files_to_temp_dir", _read_only_a)
    env.mod.run_branch_overlay_indexing()
    assert client.delete_calls == []
    assert stamps[-1]["signature"] is None


def test_unreadable_new_file_does_not_store_success_signature(env):
    client = FakeQdrantClient()
    stamps, _ = _setup(env, changes=[("A", "b.py")], client=client)

    def _read_empty_dir(_repo, _ref, _paths):
        d = env.tmp / "empty-blobs"
        d.mkdir(exist_ok=True)
        return str(d)

    env.mp.setattr(git_ops, "read_files_to_temp_dir", _read_empty_dir)
    env.mod.run_branch_overlay_indexing()
    assert client.delete_calls == []
    assert stamps[-1]["signature"] is None


def test_count_failure_forces_full_reindex(env):
    warnings: list[str] = []
    env.mp.setattr(env.mod, "log_warn", lambda msg: warnings.append(msg))

    class _CountFailClient(FakeQdrantClient):
        def count(self, **kwargs):
            raise RuntimeError("count down")

    stamps, refresh_calls = _setup(
        env,
        changes=[("M", "a.py")],
        old_keys=["a.py"],
        client=_CountFailClient(),
    )
    env.mp.setattr(env.mod, "compute_file_hash", lambda _path: "same")
    load = env.mod._load_branch_manifest

    def _manifest_with_matching_hash(branch):
        manifest = load(branch)
        for entry in manifest.get("files", {}).values():
            entry["hash"] = "same"
        return manifest

    env.mp.setattr(env.mod, "_load_branch_manifest", _manifest_with_matching_hash)
    env.mod.run_branch_overlay_indexing()
    assert refresh_calls  # the unknown-count block forced a full re-index
    assert any("Could not count" in msg for msg in warnings)
    assert not any("Assuming up to date" in msg for msg in warnings)
    # The count failed, it did not return 0, so the cleared-collection claim must not appear.
    assert not any("0 branch vectors" in msg for msg in warnings)
    assert not any("likely cleared" in msg for msg in warnings)


def test_unchanged_check_is_false_while_journal_exists(env, monkeypatch):
    mod = env.mod
    monkeypatch.setattr(
        mod, "_load_branch_manifest", lambda b: {"overlay_signature": "s", "files": {}}
    )
    assert mod._overlay_unchanged_since_last_run("feature/x", "s") is True
    path: Path = mod._pending_journal_path("feature/x")
    path.write_text('{"k":"a.py","h":null}\n', encoding="utf-8")
    assert mod._overlay_unchanged_since_last_run("feature/x", "s") is False
