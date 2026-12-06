# Copyright 2025-2026 Jakub Stuglik
# SPDX-License-Identifier: Apache-2.0
"""Containers owned by this tool (TEI, optional Qdrant). Loopback-only ports."""

from __future__ import annotations

import logging
import subprocess
import time
import urllib.request
from pathlib import Path
from typing import List, Optional

from hybrid_code_rag_mcp import paths
from hybrid_code_rag_mcp.detect import TEI_CPU_IMAGE

_LOG = logging.getLogger(__name__)

TEI_CONTAINER = "hybrid-code-rag-mcp-tei"
QDRANT_CONTAINER = "hybrid-code-rag-mcp-qdrant"
QDRANT_IMAGE = "docker.io/qdrant/qdrant:v1.17.0"


def _docker(args: List[str], timeout: float = 120) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout, check=False)


def state(name: str) -> Optional[str]:
    r = _docker(["inspect", "--format", "{{.State.Status}}", name], timeout=20)
    return r.stdout.strip() if r.returncode == 0 else None


def _wait(url: str, wait_s: float) -> bool:
    deadline = time.time() + wait_s
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=3) as r:
                if r.status == 200:
                    return True
        except Exception:  # noqa: BLE001  # best-effort: Qdrant health probe failed
            _LOG.debug("Qdrant health probe failed", exc_info=True)
        time.sleep(2)
    return False


def tei_run_args(image: str, port: int, model: str, gpu: Optional[int], memory: str = "") -> List[str]:
    args = ["run", "-d", "--name", TEI_CONTAINER, "-p", f"127.0.0.1:{port}:80",
            "-v", f"{paths.models_dir() / 'tei'}:/data"]
    if memory:
        args += ["--memory", memory, "--memory-swap", memory]
    if gpu is not None:
        args += ["--gpus", f"device={gpu}", "-e", f"CUDA_VISIBLE_DEVICES={gpu}"]
    args += [image, "--model-id", model, "--auto-truncate"]
    if gpu is None:
        # CPU: float32. With TEI defaults the CPU container grew to ~13 GB and a
        # 4 GB cap OOM-killed it at warm-up; 1024 batch tokens ran in ~1.2 GB
        # (inputs are then cut at 1024 tokens).
        args += ["--dtype", "float32", "--max-batch-tokens", "1024"]
    else:
        args += ["--dtype", "float16"]
    return args


def ensure_tei(image: str, port: int, model: str, gpu: Optional[int], memory: str = "",
               wait_s: float = 600) -> None:
    st = state(TEI_CONTAINER)
    if st is None:
        (paths.models_dir() / "tei").mkdir(parents=True, exist_ok=True)
        r = _docker(tei_run_args(image or TEI_CPU_IMAGE, port, model, gpu, memory), timeout=1800)
        if r.returncode != 0:
            raise RuntimeError(f"docker run failed: {r.stderr.strip()[:500]}")
    elif st != "running":
        _docker(["start", TEI_CONTAINER])
    if not _wait(f"http://127.0.0.1:{port}/health", wait_s):
        raise RuntimeError(f"TEI did not become healthy on port {port}; see: docker logs {TEI_CONTAINER}")


def qdrant_run_args(port: int, grpc_port: int, storage: Optional[str] = None) -> List[str]:
    """docker run arguments: loopback ports, our storage, one container name."""
    from hybrid_code_rag_mcp import qdrant_bin

    vol = Path(storage).resolve() if storage else qdrant_bin.claimed_storage()
    qdrant_bin.validate_endpoints(port, grpc_port, vol)
    return ["run", "-d", "--name", QDRANT_CONTAINER,
            "-p", f"{qdrant_bin.LISTEN_HOST}:{port}:6333",
            "-p", f"{qdrant_bin.LISTEN_HOST}:{grpc_port}:6334",
            "-v", f"{vol}:/qdrant/storage", "-e", "QDRANT__TELEMETRY_DISABLED=true",
            QDRANT_IMAGE]


def ensure_qdrant(port: int, grpc_port: int, wait_s: float = 60) -> None:
    from hybrid_code_rag_mcp import qdrant_bin

    lock = qdrant_bin._hold_daemon_lock()
    try:
        claim = qdrant_bin.validate_endpoints(port, grpc_port)
        if claim.reuse:
            return
        vol = claim.storage
        vol.mkdir(parents=True, exist_ok=True)
        st = state(QDRANT_CONTAINER)
        if st is None:
            r = _docker(qdrant_run_args(port, grpc_port, vol), timeout=900)
            if r.returncode != 0:
                raise RuntimeError(f"docker run failed: {r.stderr.strip()[:500]}")
        elif st != "running":
            _docker(["start", QDRANT_CONTAINER])
        if not _wait(f"http://{qdrant_bin.LISTEN_HOST}:{port}/healthz", wait_s):
            raise RuntimeError(f"Qdrant container not healthy on port {port}")
    finally:
        lock.release()


def stop(name: str) -> bool:
    return _docker(["stop", name], timeout=60).returncode == 0
