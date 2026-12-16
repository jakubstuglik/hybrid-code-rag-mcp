# SPDX-License-Identifier: Apache-2.0
"""``asearch`` sends symbol-lookup candidates through branch dedup."""

import asyncio
import types

from llama_index.core.schema import NodeWithScore, TextNode

import shared.search as search_mod


def _cfg():
    return types.SimpleNamespace(
        HYBRID_ALPHA=0.5,
        HYBRID_ALPHA_MODE="fixed",
        RERANK_CROSS_ENCODER_MODEL=None,
        SYMBOL_LOOKUP_SCORE="bar",
        SOURCE_DIRS=[
            {
                "type": "git_repo",
                "path": "repo",
                "main_branch": "main",
                "sources": [{"path": "src", "extensions": [".py"]}],
            }
        ],
    )


def _node(node_id, score, file_path, branch=None):
    metadata = {"file_path": file_path, "node_type": "method_declaration"}
    if branch is not None:
        metadata["branch"] = branch
    inner = TextNode(id_=node_id, text="return 1\n", metadata=metadata)
    return NodeWithScore(node=inner, score=score)


class _Index:
    def __init__(self):
        self.kwargs = None

    def as_retriever(self, **kwargs):
        self.kwargs = kwargs
        return object()


def _pools():
    """Main retrieval plus a symbol leg that mixes good and stale hits.

    ``src/f001.py`` has its overlay copy only on the symbol leg.
    ``src/kept.py`` has its overlay copy only on the main leg.
    ``src/gone.py`` is tombstoned and appears only on the symbol leg.
    """
    nodes = [
        _node("main-f001", 0.9, "src/f001.py", "main"),
        _node("keep", 0.4, "src/keep.py", "main"),
        _node("overlay-kept", 0.7, "src/kept.py", "feat"),
        _node("low", 0.2, "src/low.py", "main"),
        _node("notes-main", 0.3, "docs/notes.md"),
    ]
    extra = [
        _node("sym-gone", None, "src/gone.py", "main"),
        _node("sym-stale-kept", None, "src/kept.py", "main"),
        _node("sym-overlay-f001", None, "src/f001.py", "feat"),
        _node("sym-notes", None, "docs/extra.md"),
    ]
    return nodes, extra


def _install(monkeypatch, nodes, extra):
    async def fake_retrieve(*_args, **_kwargs):
        return nodes, extra

    monkeypatch.setattr(
        "shared.retrieval.aretrieve_with_symbol_lookup", fake_retrieve
    )


def _ids(result):
    return [n.node.node_id for n in result]


def test_asearch_symbol_candidates_follow_branch_dedup(monkeypatch):
    """Overlay search must not return a tombstone or a shadowed main copy."""
    nodes, extra = _pools()
    _install(monkeypatch, nodes, extra)
    lines = []

    result = asyncio.run(
        search_mod.asearch(
            _Index(),
            "storage layout",
            cfg=_cfg(),
            top_k=8,
            hybrid=False,
            profiles=[],
            branch="feat",
            tombstones_for=lambda _name: ["src/gone.py"],
            timeout=None,
            log=lines.append,
        )
    )
    ids = _ids(result)

    assert "sym-gone" not in ids, ids
    assert "sym-stale-kept" not in ids, ids
    assert "main-f001" not in ids, ids
    assert "sym-overlay-f001" in ids
    assert "overlay-kept" in ids
    assert "keep" in ids
    assert "low" in ids
    assert "notes-main" in ids
    assert "sym-notes" in ids
    by_id = {n.node.node_id: n for n in result}
    assert by_id["sym-overlay-f001"].score == 0.2
    assert by_id["sym-notes"].score == 0.2
    assert by_id["overlay-kept"].score == 0.7
    assert any(
        "branch dedup: 5 -> 4 (tombstones=1, symbol_dropped=2)" in line
        for line in lines
    )


def test_asearch_without_branch_merges_symbol_candidates(monkeypatch):
    """No overlay: every symbol hit is appended with the pool's score bar."""
    nodes, extra = _pools()
    _install(monkeypatch, nodes, extra)
    lines = []

    result = asyncio.run(
        search_mod.asearch(
            _Index(),
            "storage layout",
            cfg=_cfg(),
            top_k=9,
            hybrid=False,
            profiles=[],
            branch="",
            timeout=None,
            log=lines.append,
        )
    )

    assert _ids(result) == [
        "main-f001",
        "keep",
        "overlay-kept",
        "low",
        "notes-main",
        "sym-gone",
        "sym-stale-kept",
        "sym-overlay-f001",
        "sym-notes",
    ]
    assert [n.score for n in result] == [
        0.9, 0.4, 0.7, 0.2, 0.3, 0.2, 0.2, 0.2, 0.2,
    ]
    assert not any("branch dedup:" in line for line in lines)


def test_main_branch_strip_consistent_across_paths():
    """REGRESSION: indexer and search filter must strip main_branch identically.

    A config with main_branch " master " must yield the same stripped label
    in the indexer path (config_loader.get_repo_groups), the search filter path
    (shared.branch_dedup.get_main_branch_name) and the search tool label
    (shared.search._resolve_main_branch).
    """
    from config_loader import get_repo_groups
    from shared.branch_dedup import get_main_branch_name

    cfg = types.SimpleNamespace(
        SOURCE_DIRS=[
            {
                "type": "git_repo",
                "path": "repo",
                "main_branch": " master ",
                "sources": [{"path": "src", "extensions": [".py"]}],
            }
        ],
    )

    # Search filter path
    search_label = get_main_branch_name(cfg)
    assert search_label == "master", f"search path: expected 'master', got {search_label!r}"

    # Indexer path
    groups = get_repo_groups(cfg)
    assert len(groups) == 1
    indexer_label = groups[0]["main_branch"]
    assert indexer_label == "master", f"indexer path: expected 'master', got {indexer_label!r}"

    # Both must match
    assert search_label == indexer_label, "search and indexer paths must strip identically"

    # Search tool label: a git_repo source short-circuits to get_main_branch_name,
    # so the index and state provider are never touched.
    tool_label = asyncio.run(search_mod._resolve_main_branch(None, cfg, None))
    assert tool_label == indexer_label, f"search tool label: expected 'master', got {tool_label!r}"
    assert tool_label == search_label, "search tool label and search filter must strip identically"


def _two_repo_cfg(main_a, main_b):
    return types.SimpleNamespace(
        SOURCE_DIRS=[
            {
                "type": "git_repo",
                "path": "repo-a",
                "main_branch": main_a,
                "sources": [{"path": "src", "extensions": [".py"]}],
            },
            {
                "type": "git_repo",
                "path": "repo-b",
                "main_branch": main_b,
                "sources": [{"path": "src", "extensions": [".py"]}],
            },
        ],
    )


def test_two_repo_main_branch_labels_match_across_paths():
    """REGRESSION: indexer, get_main_branch_names and the filter agree per repo."""
    from config_loader import get_repo_groups
    from shared.branch_dedup import (
        build_branch_filter,
        get_main_branch_name,
        get_main_branch_names,
    )

    cfg = _two_repo_cfg("master", "develop")
    groups = get_repo_groups(cfg)
    indexer_labels = {g["main_branch"] for g in groups}
    names = get_main_branch_names(cfg)
    # The list asearch puts in the filter, not a direct call beside it.
    labels = asyncio.run(search_mod._resolve_main_branch_labels(None, cfg, None))
    qfilter = build_branch_filter(labels)
    filter_labels = set(qfilter.should[0].match.any)

    assert indexer_labels == {"master", "develop"}, indexer_labels
    assert names == ["master", "develop"], names
    assert labels == ["master", "develop"], labels
    assert filter_labels == {"master", "develop"}, filter_labels
    assert set(indexer_labels) == set(names) == set(labels) == filter_labels

    # get_main_branch_name stays first-repo-only.
    assert get_main_branch_name(cfg) == "master"


def test_two_repo_padded_labels_filter_uses_stripped_values():
    """Padded main_branch values reach the filter stripped and de-duplicated."""
    from shared.branch_dedup import (
        build_branch_filter,
        get_main_branch_name,
        get_main_branch_names,
    )

    from config_loader import get_repo_groups

    cfg = _two_repo_cfg(" master ", " develop ")
    indexer_labels = {g["main_branch"] for g in get_repo_groups(cfg)}
    names = get_main_branch_names(cfg)
    labels = asyncio.run(search_mod._resolve_main_branch_labels(None, cfg, None))
    qfilter = build_branch_filter(labels)
    assert names == ["master", "develop"], names
    assert labels == names
    assert indexer_labels == set(names)
    assert qfilter.should[0].match.any == ["master", "develop"]
    # First repo only, stripped by the old helper.
    assert get_main_branch_name(cfg) == "master"


def test_serving_only_labels_come_from_state_doc():
    """No git_repo: one label from the published state, stripped."""
    cfg = types.SimpleNamespace(
        SOURCE_DIRS=[{"type": "source_set", "path": "docs"}]
    )
    doc = {"repo_commits": {"a": {"main_branch": " release "}}}
    labels = asyncio.run(
        search_mod._resolve_main_branch_labels(None, cfg, lambda: doc)
    )
    assert labels == ["release"], labels


def test_serving_only_blank_state_falls_back_to_single_label():
    """A state doc without a usable label falls back to get_main_branch_name."""
    cfg = types.SimpleNamespace(
        SOURCE_DIRS=[{"type": "source_set", "path": "docs"}]
    )
    doc = {"repo_commits": {"a": {"main_branch": "   "}}}
    labels = asyncio.run(
        search_mod._resolve_main_branch_labels(None, cfg, lambda: doc)
    )
    assert labels == ["master"], labels
