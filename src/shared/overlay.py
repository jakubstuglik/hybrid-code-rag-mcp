"""Git overlay selection shared by the indexer and tests.

A branch overlay keeps the three-dot diff (commits on the branch since it
left main). A tag overlay compares the tag's tree to the main tip. Both
store points under the overlay name. Point ids and manifest file names stay
on the existing branch-overlay scheme.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from shared import git_ops
from shared.git_ops import (
    GitError,
    branch_exists,
    diff_against_main_tip,
    diff_branches,
    get_branch_head,
    get_merge_base,
    resolve_to_commit,
)
from shared.manifest import is_excluded, normalize_file_key
from shared.sql_dialect import sql_dialect_changed

DIFF_MERGE_BASE = "merge_base"
DIFF_AGAINST_MAIN_TIP = "against_main_tip"


def make_overlay_point_id(label: str, file_key: str, index: int) -> str:
    """Deterministic point id for one overlay label.

    The ``{label}::`` prefix is the same string ``make_branch_point_id``
    has always used, so existing branch points keep their ids.
    """
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"{label}::{file_key}:{index}"))


def overlay_manifest_filename(label: str) -> str:
    """Manifest file name for an overlay label.

    Branch and tag overlays share this pattern:
    ``index_manifest_branch_<sanitized name>.json``.
    """
    # Look up through the module so callers that patch
    # shared.git_ops.sanitize_branch_name still apply.
    return f"index_manifest_branch_{git_ops.sanitize_branch_name(label)}.json"


def configured_overlays(group: dict) -> list[dict]:
    """Overlay specs for a repo group.

    Groups built before overlays existed only have ``branches``. Those names
    are kind ``branch`` with the merge-base diff.
    """
    overlays = group.get("overlays")
    if overlays is None:
        return [
            {"name": name, "kind": "branch", "diff": DIFF_MERGE_BASE}
            for name in (group.get("branches") or [])
        ]
    return list(overlays)


def skip_when_diff_empty(kind: str) -> bool:
    """Whether an empty diff should leave stored overlay points in place.

    Branch indexing has always skipped the run when the three-dot diff is
    empty. A tag overlay's empty diff means the tag tree matches main, so
    every path still in the manifest is a delete.
    """
    return kind != "tag"


@dataclass
class OverlayDiff:
    """Result of resolving one overlay ref and diffing it against main."""

    changes: list[tuple[str, str]]
    read_at: str
    resolved_commit: str
    merge_base: Optional[str]
    kind: str


def diff_overlay(
    repo_path: str,
    main_branch: str,
    spec: dict,
    paths: Optional[list[str]] = None,
) -> Optional[OverlayDiff]:
    """Diff one overlay. Returns None when the name is not a branch or tag.

    ``read_at`` is what ``read_files_to_temp_dir`` should pass to ``git show``.
    Branches pass the branch name. Tags pass the peeled commit so an annotated
    tag and a lightweight tag read the same tree, and the read does not follow
    the working copy.
    """
    name = spec["name"]
    kind = spec["kind"]
    if not branch_exists(repo_path, name):
        return None

    if kind == "branch":
        merge_base = get_merge_base(repo_path, main_branch, name)
        changes = diff_branches(repo_path, main_branch, name, paths=paths)
        resolved = get_branch_head(repo_path, name)
        return OverlayDiff(
            changes=changes,
            read_at=name,
            resolved_commit=resolved,
            merge_base=merge_base,
            kind=kind,
        )

    if kind == "tag":
        if spec.get("diff") not in (None, DIFF_AGAINST_MAIN_TIP):
            raise GitError(
                f"Tag overlay '{name}' requires diff {DIFF_AGAINST_MAIN_TIP!r}"
            )
        resolved = resolve_to_commit(repo_path, name)
        changes = diff_against_main_tip(repo_path, main_branch, name, paths=paths)
        return OverlayDiff(
            changes=changes,
            read_at=resolved,
            resolved_commit=resolved,
            merge_base=None,
            kind=kind,
        )

    raise GitError(f"Unknown overlay kind {kind!r} for '{name}'")


def manifest_progress_fields(
    *,
    kind: str,
    merge_base: Optional[str],
    branch_head: Optional[str],
    resolved_commit: Optional[str],
) -> dict:
    """Manifest keys written after an overlay run.

    Branch overlays keep ``merge_base`` and ``last_branch_commit`` and do not
    gain ``last_resolved_commit``. Tag overlays record the peeled commit in
    ``last_resolved_commit``.
    """
    if kind == "branch":
        fields: dict = {"merge_base": merge_base}
        if branch_head is not None:
            fields["last_branch_commit"] = branch_head
        return fields
    return {"last_resolved_commit": resolved_commit}


def reconcile_overlay_actions(old_files: dict, new_states: dict) -> dict:
    """Hash-compare an overlay manifest to the files still in the diff.

    Paths present in ``old_files`` and absent from ``new_states`` are deletes.
    That is how a tag move drops points whose content now matches main.
    SQL dialect changes still count as modifications, matching main-branch
    change detection when the file hash is unchanged.
    """
    actions: dict[str, list] = {"add": [], "modify": [], "delete": []}
    for path_key, current in new_states.items():
        if path_key not in old_files:
            actions["add"].append(path_key)
            continue
        old_entry = old_files[path_key]
        hash_changed = current.get("hash") != old_entry.get("hash", "")
        if hash_changed or sql_dialect_changed(old_entry, current):
            actions["modify"].append(path_key)
    for path_key in old_files:
        if path_key not in new_states:
            actions["delete"].append(path_key)
    return actions


def collect_vector_ids(old_files: dict, keys: list) -> list[str]:
    """Point ids stored on manifest entries for ``keys``, in key order."""
    ids: list[str] = []
    for key in keys:
        entry = old_files.get(key) or {}
        ids.extend(entry.get("vector_ids") or [])
    return ids


def delete_point_ids(client, collection_name: str, point_ids: list) -> None:
    """Delete overlay points by id. An empty list is a no-op."""
    if not point_ids:
        return
    from qdrant_client import models

    client.delete(
        collection_name=collection_name,
        points_selector=models.PointIdsList(points=list(point_ids)),
    )


def map_git_path_to_file_key(git_path: str, group: dict) -> tuple[str, dict] | None:
    """Map a git-relative path to ``(file_key, resolved_entry)``.

    Returns None when the path is outside the group's sources, the extension
    is not configured, or an exclude pattern matches.
    """
    git_normalized = git_path.replace("\\", "/")

    for entry in group["resolved_entries"]:
        git_prefix = entry["_git_prefix"]
        if not git_prefix or git_prefix == ".":
            relative_posix = git_normalized
        else:
            prefix = git_prefix.replace("\\", "/").rstrip("/") + "/"
            if not git_normalized.startswith(prefix):
                continue
            relative_posix = git_normalized[len(prefix) :]

        ext = "." + git_normalized.rsplit(".", 1)[-1] if "." in git_normalized else ""
        configured_exts = {item.lower() for item in entry.get("extensions", [])}
        if ext.lower() not in configured_exts:
            continue

        full_disk_path = Path(entry["path"]) / relative_posix
        exclude_patterns = entry.get("exclude", [])
        if is_excluded(full_disk_path, exclude_patterns):
            continue

        file_key = normalize_file_key(entry["path"], relative_posix, source_dir=entry)
        return file_key, entry

    return None


_SIGNATURE_IGNORED_KEYS = ("overlays", "branches", "_overlays", "_branches")


def _canonical(value):
    """JSON-safe form with a stable order for sets and dict keys."""
    if isinstance(value, dict):
        return {
            str(k): _canonical(v)
            for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))
            if k not in _SIGNATURE_IGNORED_KEYS
        }
    if isinstance(value, (set, frozenset)):
        return sorted((_canonical(v) for v in value), key=repr)
    if isinstance(value, (list, tuple)):
        return [_canonical(v) for v in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def overlay_signature(
    repo_path: str, main_branch: str, diff: "OverlayDiff", group: dict
) -> Optional[str]:
    """Fingerprint of everything that decides an overlay's file set.

    Branch: branch head + merge-base. Tag: peeled tag commit + main tip.
    Both include the repo group's source settings (overlay lists excluded at
    every level),
    so a config change forces a full hash compare. When the signature matches
    the one stored after the last completed run, the diff, the blobs read and
    the hashes would all be the same, so the run can skip reading files.
    Returns None when a ref cannot be resolved; callers then do the full run.
    """
    import hashlib
    import json

    if diff.kind == "tag":
        try:
            base = get_branch_head(repo_path, main_branch)
        except GitError:
            return None
    else:
        base = diff.merge_base
    if not diff.resolved_commit or not base:
        return None
    settings = dict(group)
    payload = json.dumps(
        {
            "kind": diff.kind,
            "commit": diff.resolved_commit,
            "base": base,
            "settings": _canonical(settings),
        },
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def overlay_kind_from_manifest(manifest: dict) -> str:
    """Overlay kind recorded in a manifest.

    Manifests written before ``kind`` was stored are tags when they carry
    ``last_resolved_commit`` and branches otherwise.
    """
    kind = manifest.get("kind")
    if kind:
        return kind
    return "tag" if "last_resolved_commit" in manifest else "branch"


def overlay_manifest_problem(data: dict) -> str | None:
    """Why an overlay manifest cannot be processed, or ``None`` when it can.

    Overlay manifests are written by the indexer with ``branch`` (the overlay
    label, a non-empty string), ``kind``, ``files`` and, per file entry,
    ``vector_ids`` — the Qdrant point ids of that file, stored as strings
    (Qdrant also accepts integer ids). A manifest that deviates from that
    shape is corrupted: most readers skip it with a warning instead of
    crashing or acting on untrustworthy data. ``_cleanup_stale_branches`` and
    the overlay indexing path may delete Qdrant points for it, but only via
    an unambiguous ``branch`` label filter, never by trusting ``files`` or
    ``vector_ids``. Missing optional fields keep
    the defaults readers already use (``files`` empty, no ``vector_ids``);
    ``tombstones``, when present, must be a list of strings.

    Returns a short reason naming the offending field, or ``None``.
    """
    branch = data.get("branch")
    if not isinstance(branch, str):
        return f'"branch" is {type(branch).__name__}, expected a string'
    if not branch.strip():
        return '"branch" is empty or whitespace-only, expected a branch label'

    kind = data.get("kind")
    # Missing and JSON null stay valid; every other non-string is corrupted.
    # bool is an int subclass, so type(kind).__name__ reports it correctly.
    if kind is not None and not isinstance(kind, str):
        return f'"kind" is {type(kind).__name__}, expected a string'

    files = data.get("files", {})
    if not isinstance(files, dict):
        return f'"files" is {type(files).__name__}, expected an object'

    for file_key, file_entry in files.items():
        if not isinstance(file_entry, dict):
            return (
                f'file entry {file_key!r} in "files" is '
                f"{type(file_entry).__name__}, expected an object"
            )
        if "vector_ids" not in file_entry:
            continue
        vector_ids = file_entry["vector_ids"]
        if not isinstance(vector_ids, list):
            return (
                f'"vector_ids" of file entry {file_key!r} is '
                f"{type(vector_ids).__name__}, expected a list"
            )
        for point_id in vector_ids:
            # bool is an int subclass; it is not a valid point id.
            if isinstance(point_id, bool) or not isinstance(point_id, (str, int)):
                return (
                    f'"vector_ids" of file entry {file_key!r} contains '
                    f"{type(point_id).__name__}, expected a string or int point id"
                )

    # tombstones is optional; when present it must be a list of strings.
    if "tombstones" in data:
        tombstones = data["tombstones"]
        if not isinstance(tombstones, list):
            return (
                f'"tombstones" is {type(tombstones).__name__}, '
                f"expected a list of strings"
            )
        for item in tombstones:
            if not isinstance(item, str):
                return (
                    f'"tombstones" contains {type(item).__name__}, '
                    f"expected a string"
                )
    return None


def overlay_histogram_path(manifest_path):
    """Chunk histogram written next to an overlay manifest by the same run."""
    from pathlib import Path

    manifest_path = Path(manifest_path)
    return manifest_path.with_name(
        manifest_path.name.replace("index_manifest_branch_", "chunk_histogram_branch_", 1)
    )
