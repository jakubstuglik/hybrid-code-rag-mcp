# Copyright 2025-2026 Jakub Stuglik
# SPDX-License-Identifier: Apache-2.0
"""Global settings and the repo registry, stored as small TOML files."""

from __future__ import annotations

import logging
import tomllib
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any, Dict, List, Optional

from hybrid_code_rag_mcp import paths

_LOG = logging.getLogger(__name__)

EMBEDDERS = ("tei-docker", "onnx")
DEVICES = ("cpu", "cuda")
QDRANT_MODES = ("binary", "docker", "external")


@dataclass
class Settings:
    embedder: str = "onnx"  # tei-docker | onnx
    device: str = "cpu"  # cpu | cuda
    gpu_index: int = 0
    qdrant: str = "binary"  # binary | docker | external
    qdrant_host: str = "127.0.0.1"
    qdrant_port: int = 16333
    qdrant_grpc_port: int = 16334
    tei_port: int = 18080
    tei_image: str = ""
    tei_memory: str = ""  # docker --memory for the TEI container, e.g. "4g"
    model: str = "jinaai/jina-embeddings-v2-base-code"
    onnx_threads: int = 0
    # Token cap per chunk for ONNX; 0 = 1024 on CPU (bounded RAM), engine default on CUDA.
    onnx_max_length: int = 0

    def validate(self) -> None:
        if self.embedder not in EMBEDDERS:
            raise ValueError(f"embedder must be one of {EMBEDDERS}, got {self.embedder!r}")
        if self.device not in DEVICES:
            raise ValueError(f"device must be one of {DEVICES}, got {self.device!r}")
        if self.qdrant not in QDRANT_MODES:
            raise ValueError(f"qdrant must be one of {QDRANT_MODES}, got {self.qdrant!r}")


@dataclass
class Repo:
    name: str
    path: str
    main_branch: str = ""
    kind: str = "git_repo"  # git_repo | folder
    extensions: List[str] = field(default_factory=list)
    exclude: List[str] = field(default_factory=list)


# ── Minimal TOML writer (flat tables of str/int/bool/list[str]) ─────────


def _fmt(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_fmt(v) for v in value) + "]"
    s = str(value).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{s}"'


def dumps(data: Dict[str, Any]) -> str:
    lines = [f"{k} = {_fmt(v)}" for k, v in data.items() if v is not None]
    return "\n".join(lines) + "\n"


def _write(path: Path, data: Dict[str, Any], header: str = "") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text((header + "\n" if header else "") + dumps(data), encoding="utf-8")
    tmp.replace(path)


def _read(path: Path) -> Dict[str, Any]:
    with open(path, "rb") as fh:
        return tomllib.load(fh)


def _from_dict(cls, data: Dict[str, Any]):
    known = {f.name for f in fields(cls)}
    return cls(**{k: v for k, v in data.items() if k in known})


def load_settings() -> Optional[Settings]:
    p = paths.settings_file()
    if not p.exists():
        return None
    s = _from_dict(Settings, _read(p))
    s.validate()
    return s


def save_settings(s: Settings) -> Path:
    s.validate()
    p = paths.settings_file()
    _write(p, asdict(s), "# hybrid-code-rag-mcp settings (written by `setup`; safe to edit)")
    return p


def repo_file(name: str) -> Path:
    return paths.repo_dir(name) / "repo.toml"


def load_repo(name: str) -> Repo:
    p = repo_file(name)
    if not p.exists():
        raise KeyError(name)
    return _from_dict(Repo, _read(p))


def save_repo(repo: Repo) -> Path:
    p = repo_file(repo.name)
    _write(p, asdict(repo), "# repository registered with hybrid-code-rag-mcp (safe to edit)")
    return p


def list_repos() -> List[Repo]:
    d = paths.repos_dir()
    if not d.exists():
        return []
    out = []
    for f in sorted(d.glob("*/repo.toml")):
        try:
            out.append(_from_dict(Repo, _read(f)))
        except Exception as exc:  # noqa: BLE001  # a broken file should not hide the others
            _LOG.warning("Skipping unreadable repo settings file %s: %s", f, exc)
            continue
    return out
