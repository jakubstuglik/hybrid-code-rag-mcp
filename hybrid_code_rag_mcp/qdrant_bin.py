# Copyright 2025-2026 Jakub Stuglik
# SPDX-License-Identifier: Apache-2.0
"""Managed native Qdrant: download a pinned release, verify sha256, run one
loopback-only daemon per data directory."""

from __future__ import annotations

import logging
import hashlib
import json
import os
import platform
import shutil
import socket
import subprocess
import sys
import tarfile
import time
import urllib.request
import zipfile
from pathlib import Path
from dataclasses import dataclass
from typing import Callable, Optional

from hybrid_code_rag_mcp import paths

_LOG = logging.getLogger(__name__)

QDRANT_VERSION = "1.17.0"  # same pin as the Docker image in shared/docker_utils.py
LISTEN_HOST = "127.0.0.1"
DEFAULT_HTTP_PORT = 16333
DEFAULT_GRPC_PORT = 16334
_BASE = f"https://github.com/qdrant/qdrant/releases/download/v{QDRANT_VERSION}/"
# sha256 digests published by GitHub for the v1.17.0 release assets.
ASSETS = {
    ("windows", "x86_64"): ("qdrant-x86_64-pc-windows-msvc.zip",
                            "6f528bb995ab868fc8530f99618a483d02a88e0eb2f7a7ee58fb5991e772e408"),
    ("linux", "x86_64"): ("qdrant-x86_64-unknown-linux-musl.tar.gz",
                          "964b863f8abb570b8916b3fe1b0d427fdaacae9f10625f9037cc747122873c9c"),
    ("linux", "aarch64"): ("qdrant-aarch64-unknown-linux-musl.tar.gz",
                           "42d26ebf478bbf9e4023a4359dec2dbf93880d970c9d0dc76a78f4645a14c100"),
    ("darwin", "x86_64"): ("qdrant-x86_64-apple-darwin.tar.gz",
                           "1e826b058c4b5a83cc937ffc02135405beffd96161bd4fcda9f97a59b659d712"),
    ("darwin", "aarch64"): ("qdrant-aarch64-apple-darwin.tar.gz",
                            "43feed023b4737a509f81dbe695afbb355346a4884482fe1026d23f4d68ab183"),
}


def platform_key() -> tuple:
    system = sys.platform
    system = "windows" if system == "win32" else ("darwin" if system == "darwin" else "linux")
    machine = platform.machine().lower()
    machine = {"amd64": "x86_64", "x64": "x86_64", "arm64": "aarch64"}.get(machine, machine)
    return system, machine


def exe_path() -> Path:
    name = "qdrant.exe" if sys.platform == "win32" else "qdrant"
    return paths.bin_dir() / f"qdrant-{QDRANT_VERSION}" / name


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def download(progress: Optional[Callable[[int, int], None]] = None) -> Path:
    """Download + verify + unpack the pinned binary (no-op when present)."""
    exe = exe_path()
    if exe.is_file():
        return exe
    key = platform_key()
    if key not in ASSETS:
        raise RuntimeError(f"no prebuilt Qdrant for {key}; use Docker or an external Qdrant")
    asset, digest = ASSETS[key]
    exe.parent.mkdir(parents=True, exist_ok=True)
    archive = exe.parent / (asset + ".part")
    with urllib.request.urlopen(_BASE + asset, timeout=60) as resp, open(archive, "wb") as out:
        total = int(resp.headers.get("Content-Length") or 0)
        done = 0
        while True:
            block = resp.read(1 << 16)
            if not block:
                break
            out.write(block)
            done += len(block)
            if progress:
                progress(done, total)
    got = sha256_file(archive)
    if got != digest:
        archive.unlink(missing_ok=True)
        raise RuntimeError(f"Qdrant download checksum mismatch: expected {digest}, got {got}")
    if asset.endswith(".zip"):
        with zipfile.ZipFile(archive) as zf:
            member = next(n for n in zf.namelist() if n.endswith("qdrant.exe"))
            with zf.open(member) as src, open(exe, "wb") as dst:
                shutil.copyfileobj(src, dst)
    else:
        with tarfile.open(archive, "r:gz") as tf:
            member = next(m for m in tf.getmembers() if m.name.rsplit("/", 1)[-1] == "qdrant")
            src = tf.extractfile(member)
            assert src is not None
            with src, open(exe, "wb") as dst:
                shutil.copyfileobj(src, dst)
        exe.chmod(0o755)
    archive.unlink(missing_ok=True)
    return exe


def healthy(host: str, port: int, timeout: float = 2.0) -> bool:
    try:
        with urllib.request.urlopen(f"http://{host}:{port}/healthz", timeout=timeout) as r:
            return r.status == 200
    except Exception:  # noqa: BLE001  # best-effort: Qdrant /healthz probe failed
        _LOG.debug("Qdrant /healthz probe failed", exc_info=True)
        return False


def port_in_use(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex((host, port)) == 0


def _pid_file() -> Path:
    return paths.home() / "qdrant.pid.json"


def _pid_alive(pid: int) -> bool:
    try:
        import psutil

        return psutil.pid_exists(pid)
    except Exception:  # noqa: BLE001  # best-effort: pid_exists probe failed
        _LOG.debug("pid_exists probe failed", exc_info=True)
        return False


def status(port: int) -> dict:
    info = {"version": QDRANT_VERSION, "exe": str(exe_path()), "installed": exe_path().is_file(),
            "port": port, "healthy": healthy("127.0.0.1", port), "pid": None}
    pf = _pid_file()
    if pf.exists():
        try:
            info["pid"] = json.loads(pf.read_text(encoding="utf-8")).get("pid")
        except Exception:  # noqa: BLE001  # best-effort: could not read the pid from the pid file
            _LOG.debug("could not read the pid from the pid file", exc_info=True)
    return info



@dataclass
class EndpointClaim:
    """A port and storage pair that is safe for the managed Qdrant."""

    listen_host: str
    http_port: int
    grpc_port: int
    storage: Path
    reuse: bool = False


class ForeignInstanceError(RuntimeError):
    """The requested port or storage already belongs to another Qdrant."""


def claimed_storage() -> Path:
    """Storage used by the managed daemon: always ``HCR_HOME/qdrant-storage``."""
    return paths.qdrant_storage()


def daemon_lock_path() -> Path:
    return paths.home() / "qdrant.daemon.lock"


def _pid_record() -> dict:
    pf = _pid_file()
    if not pf.exists():
        return {}
    try:
        data = json.loads(pf.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001  # best-effort: could not read the Qdrant pid file
        _LOG.debug("could not read the Qdrant pid file", exc_info=True)
        return {}


def _is_qdrant_pid(pid: int) -> bool:
    try:
        import psutil

        return "qdrant" in psutil.Process(pid).name().lower()
    except Exception:  # noqa: BLE001  # best-effort: could not inspect the process name
        _LOG.debug("could not inspect the process name", exc_info=True)
        return False


def our_daemon_pid() -> Optional[int]:
    """PID of the managed Qdrant if it is still alive, else None."""
    pid = _pid_record().get("pid")
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return None
    if not _pid_alive(pid) or not _is_qdrant_pid(pid):
        return None
    return pid


def our_daemon_port() -> Optional[int]:
    if our_daemon_pid() is None:
        return None
    try:
        return int(_pid_record().get("port"))
    except (TypeError, ValueError):
        return None


def _docker_published_http_port() -> Optional[int]:
    """HTTP host port of the managed Qdrant container, if it is running."""
    try:
        from hybrid_code_rag_mcp import docker_svc
    except Exception:  # noqa: BLE001  # best-effort: docker_svc is not importable
        _LOG.debug("docker_svc is not importable", exc_info=True)
        return None
    if docker_svc.state(docker_svc.QDRANT_CONTAINER) != "running":
        return None
    r = docker_svc._docker(
        ["inspect", "--format",
         '{{(index (index .NetworkSettings.Ports "6333/tcp") 0).HostPort}}',
         docker_svc.QDRANT_CONTAINER],
        timeout=20,
    )
    if r.returncode != 0:
        return None
    try:
        return int((r.stdout or "").strip())
    except ValueError:
        return None


def managed_http_port() -> Optional[int]:
    """Port of the managed binary or Docker Qdrant, if one is already running."""
    return our_daemon_port() or _docker_published_http_port()


def validate_endpoints(http_port: int, grpc_port: int,
                       storage: Optional[Path] = None) -> EndpointClaim:
    """Accept a port/storage pair only when it cannot steal an existing instance.

    Storage is always ``HCR_HOME/qdrant-storage`` (a path outside that
    directory is rejected). A port that is already in use is accepted only
    when the process is the managed daemon recorded in our pidfile.
    """
    wanted = (storage or claimed_storage()).resolve()
    ours = claimed_storage().resolve()
    if wanted != ours:
        raise ForeignInstanceError(
            f"refusing storage {wanted}; the managed Qdrant only uses {ours}"
        )
    host = LISTEN_HOST
    running_port = managed_http_port()
    http_busy = port_in_use(host, int(http_port))
    grpc_busy = port_in_use(host, int(grpc_port))
    if running_port is not None and running_port != int(http_port):
        raise ForeignInstanceError(
            f"a managed Qdrant is already running on {host}:{running_port} "
            f"with storage {ours}; stop it first or use that port"
        )
    if http_busy or grpc_busy:
        # Reuse only the managed binary or the managed Docker container.
        if running_port == int(http_port):
            return EndpointClaim(host, int(http_port), int(grpc_port), ours, reuse=True)
        which = f"HTTP {http_port}" if http_busy else f"gRPC {grpc_port}"
        raise ForeignInstanceError(
            f"{which} on {host} is already in use by another process; "
            f"set qdrant_port to a free port (default {DEFAULT_HTTP_PORT})"
        )
    return EndpointClaim(host, int(http_port), int(grpc_port), ours, reuse=False)


def _hold_daemon_lock():
    from hybrid_code_rag_mcp.index_lock import guard_lock_class

    lock = guard_lock_class()(daemon_lock_path())
    if not lock.acquire(timeout_s=30.0):
        raise RuntimeError(
            f"could not lock {daemon_lock_path()} (another process is starting Qdrant)"
        )
    return lock


def start(port: int, grpc_port: int, wait_s: float = 60.0) -> int:
    """Start the daemon (127.0.0.1 only) unless our managed one is already healthy.

    Returns its pid. Never attaches to a Qdrant we did not start, and never
    starts a second daemon against the same storage.
    """
    lock = _hold_daemon_lock()
    try:
        claim = validate_endpoints(port, grpc_port)
        if claim.reuse:
            return int(our_daemon_pid() or 0)
        exe = download()
        storage = claim.storage
        storage.mkdir(parents=True, exist_ok=True)
        (storage / "snapshots").mkdir(exist_ok=True)
        logs = paths.logs_dir()
        logs.mkdir(parents=True, exist_ok=True)
        env = dict(os.environ)
        env.update({
            "QDRANT__SERVICE__HOST": claim.listen_host,
            "QDRANT__SERVICE__HTTP_PORT": str(claim.http_port),
            "QDRANT__SERVICE__GRPC_PORT": str(claim.grpc_port),
            "QDRANT__STORAGE__STORAGE_PATH": str(storage),
            "QDRANT__STORAGE__SNAPSHOTS_PATH": str(storage / "snapshots"),
            "QDRANT__TELEMETRY_DISABLED": "true",
            "QDRANT__LOG_LEVEL": "WARN",
        })
        log = open(logs / "qdrant.log", "ab")
        kwargs: dict = {"stdout": log, "stderr": subprocess.STDOUT, "stdin": subprocess.DEVNULL,
                        "cwd": str(storage.parent), "env": env}
        if sys.platform == "win32":
            kwargs["creationflags"] = 0x00000008 | 0x00000200 | 0x08000000  # DETACHED | NEW_GROUP | NO_WINDOW
        else:
            kwargs["start_new_session"] = True
        proc = subprocess.Popen([str(exe)], **kwargs)
        _pid_file().write_text(json.dumps({"pid": proc.pid, "port": claim.http_port,
                                           "storage": str(storage)}), encoding="utf-8")
        deadline = time.time() + wait_s
        while time.time() < deadline:
            if healthy(claim.listen_host, claim.http_port):
                return proc.pid
            if proc.poll() is not None:
                raise RuntimeError(f"Qdrant exited with code {proc.returncode}; see {logs / 'qdrant.log'}")
            time.sleep(0.5)
        raise RuntimeError(f"Qdrant did not become healthy on port {port} within {wait_s:.0f}s")
    finally:
        lock.release()


def stop() -> bool:
    pf = _pid_file()
    if not pf.exists():
        return False
    try:
        pid = int(json.loads(pf.read_text(encoding="utf-8")).get("pid"))
    except Exception:  # noqa: BLE001  # best-effort: Qdrant pid file is unreadable; removing it
        _LOG.debug("Qdrant pid file is unreadable; removing it", exc_info=True)
        pf.unlink(missing_ok=True)
        return False
    stopped = False
    try:
        import psutil

        p = psutil.Process(pid)
        if "qdrant" in p.name().lower():
            p.terminate()
            p.wait(15)
            stopped = True
    except Exception:  # noqa: BLE001  # already gone
        _LOG.debug("Qdrant process already gone or not inspectable", exc_info=True)
    pf.unlink(missing_ok=True)
    return stopped
