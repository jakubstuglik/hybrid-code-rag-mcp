# Copyright 2025-2026 Jakub Stuglik
# SPDX-License-Identifier: Apache-2.0
"""Turn the indexer's log lines into rich progress bars."""

from __future__ import annotations

import re
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

_RE_FOUND = re.compile(r"Found (\d+) new, (\d+) modified, (\d+) deleted")
_RE_FOUND_FULL = re.compile(r"Found (\d+) files to index")
_RE_FILE = re.compile(r"Processing \((\d+)/(\d+)\)")
_RE_POOL = re.compile(r"Flushing pool #(\d+): ([\d,]+) chunks from (\d+) files")
_RE_EMBED = re.compile(r"Pool embedded (\d+)/(\d+) nodes")
_RE_TOTAL_POINTS = re.compile(r"Total points:\s+([\d,]+)")
_RE_UP_TO_DATE = re.compile(r"up to date|No changes|nothing to do", re.I)


@dataclass
class IndexProgress:
    files_total: Optional[int] = None
    files_done: int = 0
    chunks_queued: int = 0
    chunks_done: int = 0
    _pool_sizes: Dict[int, int] = field(default_factory=dict)
    _cur_pool: Optional[int] = None
    _cur_embedded: int = 0
    total_points: Optional[int] = None
    up_to_date: bool = False
    last: str = ""
    errors: List[str] = field(default_factory=list)

    def feed(self, line: str) -> None:
        text = line.rstrip()
        if not text:
            return
        if "[ERROR]" in text or text.startswith("Traceback"):
            self.errors.append(text)
        m = _RE_FOUND.search(text)
        if m:
            self.files_total = int(m.group(1)) + int(m.group(2))
            if self.files_total == 0 and int(m.group(3)) == 0:
                self.up_to_date = True
        m = _RE_FOUND_FULL.search(text)
        if m:
            self.files_total = int(m.group(1))
        m = _RE_FILE.search(text)
        if m:
            self.files_done = max(self.files_done, int(m.group(1)))
            self.files_total = max(self.files_total or 0, int(m.group(2)))
        m = _RE_POOL.search(text)
        if m:
            self._finish_pool()
            pool, size = int(m.group(1)), int(m.group(2).replace(",", ""))
            self._pool_sizes[pool] = size
            self.chunks_queued += size
            self._cur_pool, self._cur_embedded = pool, 0
        m = _RE_EMBED.search(text)
        if m and self._cur_pool is not None:
            self._cur_embedded = int(m.group(1))
        m = _RE_TOTAL_POINTS.search(text)
        if m:
            self._finish_pool()
            self.total_points = int(m.group(1).replace(",", ""))
        if _RE_UP_TO_DATE.search(text):
            self.up_to_date = True
        self.last = re.sub(r"^\[[0-9 :.\-]+\]\s*", "", text)[:110]

    def _finish_pool(self) -> None:
        if self._cur_pool is not None:
            self.chunks_done += self._pool_sizes.get(self._cur_pool, 0)
            self._cur_pool, self._cur_embedded = None, 0

    @property
    def chunks_embedded(self) -> int:
        return self.chunks_done + self._cur_embedded


def run_index(cmd: List[str], env: dict, cwd: str, log_path: Path, console=None) -> tuple:
    """Run the indexer, tee its output to *log_path*, draw progress. Returns (rc, IndexProgress)."""
    from rich.progress import BarColumn, MofNCompleteColumn, Progress, SpinnerColumn, TextColumn, TimeElapsedColumn

    prog = IndexProgress()
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "w", encoding="utf-8") as log, Progress(
        SpinnerColumn(), TextColumn("[bold]{task.description}"), BarColumn(), MofNCompleteColumn(),
        TextColumn("{task.fields[extra]}"), TimeElapsedColumn(), console=console, transient=False,
    ) as bars:
        t_files = bars.add_task("files ", total=None, extra="")
        t_chunks = bars.add_task("chunks", total=None, extra="")
        t_status = bars.add_task("", total=None, extra="starting (first run downloads the model)")
        proc = subprocess.Popen(cmd, env=env, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace")
        assert proc.stdin and proc.stdout
        # The indexer asks "Type 'YES' to confirm" before a first full index.
        try:
            proc.stdin.write("YES\n")
            proc.stdin.close()
        except OSError:
            pass
        t0 = time.time()
        for line in proc.stdout:
            log.write(line)
            prog.feed(line)
            rate = prog.chunks_embedded / max(time.time() - t0, 1e-6)
            bars.update(t_files, total=prog.files_total, completed=prog.files_done)
            bars.update(t_chunks, total=prog.chunks_queued or None, completed=prog.chunks_embedded,
                        extra=f"{rate:5.1f} ch/s" if prog.chunks_embedded else "")
            bars.update(t_status, extra=prog.last)
        rc = proc.wait()
        if rc == 0:
            if prog.files_total:
                bars.update(t_files, completed=prog.files_total)
            if prog.chunks_queued:
                bars.update(t_chunks, completed=prog.chunks_queued)
            bars.update(t_status, extra="done", total=1, completed=1)
    return rc, prog
