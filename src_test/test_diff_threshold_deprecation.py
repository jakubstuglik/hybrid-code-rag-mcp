"""The per-repo ``diff_full_reindex_threshold`` key is accepted but ignored.

Only the global ``DIFF_FULL_REINDEX_THRESHOLD`` is read by the indexer. Old configs
that still set the per-entry key keep loading and get a one-time warning.
"""

import types

import pytest

import config_loader


@pytest.fixture(autouse=True)
def _fresh_warning_state(monkeypatch):
    monkeypatch.setattr(config_loader, "_DEPRECATED_KEY_WARNED", set())


@pytest.fixture
def warnings_seen(monkeypatch):
    seen: list[str] = []
    monkeypatch.setattr(config_loader, "log_warn", seen.append)
    return seen


def _git_entry(path: str = "/repos/sample", **extra) -> dict:
    entry = {
        "type": "git_repo",
        "path": path,
        "main_branch": "main",
        "sources": [{"path": "src", "extensions": [".py"]}],
    }
    entry.update(extra)
    return entry


def _cfg(*entries) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        SOURCE_DIRS=list(entries), DIFF_FULL_REINDEX_THRESHOLD=0.5
    )


class TestIgnoredPerRepoThreshold:
    def test_old_config_still_resolves(self, warnings_seen):
        resolved = config_loader.resolve_source_entries(
            _cfg(_git_entry(diff_full_reindex_threshold=0.9))
        )
        assert len(resolved) == 1
        assert resolved[0]["path"] == "/repos/sample/src"
        assert resolved[0]["_main_branch"] == "main"

    def test_old_config_still_groups_repos(self, warnings_seen):
        groups = config_loader.get_repo_groups(
            _cfg(_git_entry(diff_full_reindex_threshold=0.9))
        )
        assert [g["repo_path"] for g in groups] == ["/repos/sample"]

    def test_value_is_not_carried_into_resolved_entries(self, warnings_seen):
        resolved = config_loader.resolve_source_entries(
            _cfg(_git_entry(diff_full_reindex_threshold=0.9))
        )
        assert "_diff_threshold" not in resolved[0]
        group = config_loader.get_repo_groups(
            _cfg(_git_entry(diff_full_reindex_threshold=0.9))
        )[0]
        assert "diff_threshold" not in group

    def test_warns_when_key_is_set(self, warnings_seen):
        config_loader.resolve_source_entries(
            _cfg(_git_entry(diff_full_reindex_threshold=0.9))
        )
        assert len(warnings_seen) == 1
        assert "diff_full_reindex_threshold" in warnings_seen[0]
        assert "deprecated" in warnings_seen[0]
        assert "SOURCE_DIRS[0]" in warnings_seen[0]

    def test_warns_only_once_per_entry(self, warnings_seen):
        cfg = _cfg(_git_entry(diff_full_reindex_threshold=0.9))
        for _ in range(3):
            config_loader.resolve_source_entries(cfg)
            config_loader.get_repo_groups(cfg)
        assert len(warnings_seen) == 1

    def test_each_offending_entry_warns_once(self, warnings_seen):
        cfg = _cfg(
            _git_entry("/repos/one", diff_full_reindex_threshold=0.1),
            _git_entry("/repos/two", diff_full_reindex_threshold=0.2),
            _git_entry("/repos/three"),
        )
        config_loader.resolve_source_entries(cfg)
        config_loader.resolve_source_entries(cfg)
        assert len(warnings_seen) == 2
        assert any("SOURCE_DIRS[0]" in w for w in warnings_seen)
        assert any("SOURCE_DIRS[1]" in w for w in warnings_seen)

    def test_no_warning_without_the_key(self, warnings_seen):
        config_loader.resolve_source_entries(_cfg(_git_entry()))
        assert warnings_seen == []

    def test_global_setting_does_not_warn(self, warnings_seen):
        cfg = _cfg(_git_entry())
        cfg.DIFF_FULL_REINDEX_THRESHOLD = 0.3
        config_loader.resolve_source_entries(cfg)
        assert warnings_seen == []

    def test_non_git_entries_are_unaffected(self, warnings_seen):
        resolved = config_loader.resolve_source_entries(
            _cfg({"path": "/plain", "extensions": [".py"]})
        )
        assert [r["path"] for r in resolved] == ["/plain"]
        assert warnings_seen == []
