# Copyright 2025-2026 Jakub Stuglik
# SPDX-License-Identifier: Apache-2.0
"""Hardware, Docker and repository detection for the setup wizard."""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, List, Optional

_LOG = logging.getLogger(__name__)

# Extensions with a dedicated reader or useful as text (see shared/readers).
DEFAULT_EXTENSIONS = [
    ".py", ".pyi", ".java", ".kt", ".kts", ".groovy", ".js", ".jsx", ".ts", ".tsx", ".mjs",
    ".cjs", ".cs", ".go", ".php", ".rs", ".c", ".h", ".cpp", ".hpp", ".cc", ".cxx", ".hh",
    ".sql", ".pas", ".dpr", ".dfm", ".md", ".txt", ".yml", ".yaml", ".sh", ".ps1", ".bat",
    ".gradle", ".properties", ".xml", ".html", ".css", ".scss",
]

DEFAULT_EXCLUDE = [
    ".git", "node_modules", ".venv", "venv", "__pycache__", "dist", "build", "target", "out",
    ".idea", ".vscode", ".next", ".nuxt", "vendor", "bin", "obj", "coverage", ".gradle",
    ".mypy_cache", ".pytest_cache", ".ruff_cache", ".tox",
]

LANG_NAMES = {
    ".py": "Python", ".java": "Java", ".kt": "Kotlin", ".groovy": "Groovy", ".js": "JavaScript",
    ".jsx": "JavaScript", ".ts": "TypeScript", ".tsx": "TypeScript", ".cs": "C#", ".go": "Go",
    ".php": "PHP", ".rs": "Rust", ".c": "C", ".cpp": "C++", ".h": "C/C++", ".sql": "SQL",
    ".pas": "Delphi", ".md": "Markdown",
}


def _run(args: List[str], timeout: float = 10.0) -> Optional[str]:
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=timeout, check=False)
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return None
    if r.returncode != 0:
        return None
    return r.stdout


@dataclass
class Gpu:
    index: int
    name: str
    memory_mb: int
    driver: str
    compute_cap: str


@dataclass
class Hardware:
    cpu_threads: int
    ram_gb: float
    gpus: List[Gpu] = field(default_factory=list)
    docker: Optional[str] = None  # server version, None when not usable
    docker_gpu: bool = False


def nvidia_gpus() -> List[Gpu]:
    out = _run([
        "nvidia-smi",
        "--query-gpu=index,name,memory.total,driver_version,compute_cap",
        "--format=csv,noheader,nounits",
    ])
    gpus: List[Gpu] = []
    for line in (out or "").splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 5:
            continue
        try:
            gpus.append(Gpu(int(parts[0]), parts[1], int(float(parts[2])), parts[3], parts[4]))
        except ValueError:
            continue
    return gpus


def docker_version() -> Optional[str]:
    if not shutil.which("docker"):
        return None
    out = _run(["docker", "info", "--format", "{{.ServerVersion}}"], timeout=20)
    v = (out or "").strip()
    return v or None


def docker_has_gpu_runtime() -> bool:
    out = _run(["docker", "info", "--format", "{{json .Runtimes}}"], timeout=20) or ""
    return "nvidia" in out or os.name == "nt"  # Docker Desktop (WSL2) passes GPUs via --gpus


def ram_gb() -> float:
    try:
        import psutil

        return round(psutil.virtual_memory().total / 2**30, 1)
    except Exception:  # noqa: BLE001  # best-effort: could not read total RAM through psutil
        _LOG.debug("could not read total RAM through psutil", exc_info=True)
        return 0.0


def hardware(check_docker: bool = True) -> Hardware:
    hw = Hardware(cpu_threads=os.cpu_count() or 1, ram_gb=ram_gb(), gpus=nvidia_gpus())
    if check_docker:
        hw.docker = docker_version()
        hw.docker_gpu = bool(hw.docker and hw.gpus and docker_has_gpu_runtime())
    return hw


# ── Repositories ──────────────────────────────────────────────────────────


@dataclass
class RepoInfo:
    path: Path
    is_git: bool
    branch: str
    files: int
    languages: List[str]


def git_branch(path: Path) -> str:
    out = _run(["git", "-C", str(path), "rev-parse", "--abbrev-ref", "HEAD"])
    return (out or "").strip()


def git_root(path: Path) -> Optional[Path]:
    out = _run(["git", "-C", str(path), "rev-parse", "--show-toplevel"])
    return Path(out.strip()).resolve() if out and out.strip() else None


def _excluded(parts: Iterable[str], exclude: List[str]) -> bool:
    ex = set(exclude)
    return any(p in ex for p in parts)


def count_files(path: Path, extensions: List[str], exclude: List[str], limit: int = 200_000):
    exts = {e.lower() for e in extensions}
    total = 0
    per_lang: dict = {}
    for root, dirs, files in os.walk(path):
        dirs[:] = [d for d in dirs if d not in exclude]
        rel = Path(root).relative_to(path).parts
        if _excluded(rel, exclude):
            continue
        for f in files:
            ext = os.path.splitext(f)[1].lower()
            if ext in exts:
                total += 1
                lang = LANG_NAMES.get(ext)
                if lang:
                    per_lang[lang] = per_lang.get(lang, 0) + 1
                if total >= limit:
                    return total, per_lang
    return total, per_lang


def inspect_repo(path: Path, extensions: Optional[List[str]] = None,
                 exclude: Optional[List[str]] = None) -> RepoInfo:
    path = Path(path).expanduser().resolve()
    if not path.is_dir():
        raise FileNotFoundError(f"not a folder: {path}")
    root = git_root(path)
    is_git = root is not None and root == path
    branch = git_branch(path) if is_git else ""
    n, langs = count_files(path, extensions or DEFAULT_EXTENSIONS, exclude or DEFAULT_EXCLUDE)
    top = [k for k, _ in sorted(langs.items(), key=lambda kv: -kv[1])[:5]]
    return RepoInfo(path=path, is_git=is_git, branch=branch, files=n, languages=top)


def tei_gpu_image(compute_cap: str) -> str:
    """TEI image tag for an NVIDIA compute capability (same table as docker_utils)."""
    table = {"7.5": "turing-1.8", "8.0": "1.8", "8.6": "86-1.8", "8.9": "89-1.8", "9.0": "hopper-1.8"}
    tag = table.get(compute_cap.strip(), "cuda-1.8")
    return f"ghcr.io/huggingface/text-embeddings-inference:{tag}"


TEI_CPU_IMAGE = "ghcr.io/huggingface/text-embeddings-inference:cpu-1.8"
