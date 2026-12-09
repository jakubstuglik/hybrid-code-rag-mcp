# Copyright 2025-2026 Jakub Stuglik
# SPDX-License-Identifier: Apache-2.0
"""``hybrid-code-rag-mcp`` command line: setup, add, index, serve, client-config."""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path
from typing import List, Optional

import typer
from rich.console import Console
from rich.panel import Panel

from hybrid_code_rag_mcp import __version__, clients, configgen, detect, engine, paths, perf, qdrant_bin
from hybrid_code_rag_mcp.settings import (
    Repo, Settings, list_repos, load_repo, load_settings, save_repo, save_settings,
)
from hybrid_code_rag_mcp._log import log_debug, log_warn

app = typer.Typer(add_completion=False, no_args_is_help=False, rich_markup_mode="rich",
                  help="Local hybrid code search for AI agents (MCP server). Start with: setup")
qdrant_app = typer.Typer(help="Manage the local Qdrant used by this tool.")
app.add_typer(qdrant_app, name="qdrant")

# All human-facing output goes to stderr: `serve --stdio` owns stdout.
console = Console(stderr=True, highlight=False)


def _ask():
    import questionary

    return questionary


def _interactive(yes: bool) -> bool:
    return not yes and sys.stdin.isatty()


# ── Warning texts (measured numbers, see perf.py) ───────────────────────


def onnx_warning(docker_present: bool) -> str:
    lines = [
        "ONNX runs the embedding model inside this process: no Docker needed.",
        f"Measured on a 24-core laptop CPU: ONNX ~{perf.ONNX_CPU_CHUNKS_PER_S:g} chunks/s, "
        f"peak RAM ~{perf.ONNX_CPU_PEAK_RAM_GB:g} GB, about half the CPU threads busy.",
        f"TEI CPU in Docker: ~{perf.TEI_CPU_CHUNKS_PER_S:g} chunks/s with all threads busy and "
        f"~{perf.TEI_CPU_RAM_GB_CAPPED:g} GB RAM when capped (it took "
        f"~{perf.TEI_CPU_RAM_GB_UNCAPPED:g} GB with default settings).",
        "On CPU a repository with 50 000 chunks takes roughly "
        f"{_hours(50_000 / max(perf.ONNX_CPU_CHUNKS_PER_S, 0.1))}. Use a GPU for big repositories.",
    ]
    if not docker_present:
        lines.append("Faster option: install Docker and re-run setup to use TEI in Docker (GPU or CPU).")
    return "\n".join(lines)


def _hours(seconds: float) -> str:
    if seconds < 3600:
        return f"{seconds / 60:.0f} min"
    return f"{seconds / 3600:.1f} h"


# ── Services ────────────────────────────────────────────────────────────


def ensure_services(s: Settings) -> None:
    if s.qdrant == "binary":
        with console.status(f"Starting Qdrant {qdrant_bin.QDRANT_VERSION} on 127.0.0.1:{s.qdrant_port}"):
            if not qdrant_bin.exe_path().is_file():
                _download_qdrant()
            qdrant_bin.start(s.qdrant_port, s.qdrant_grpc_port)
        console.print(f"  [green]✔[/] Qdrant ready (127.0.0.1:{s.qdrant_port})")
    elif s.qdrant == "docker":
        from hybrid_code_rag_mcp import docker_svc

        with console.status("Starting Qdrant container"):
            docker_svc.ensure_qdrant(s.qdrant_port, s.qdrant_grpc_port)
        console.print(f"  [green]✔[/] Qdrant container ready (127.0.0.1:{s.qdrant_port})")
    else:
        if not qdrant_bin.healthy(s.qdrant_host, s.qdrant_port):
            raise typer.Exit(_fail(f"external Qdrant at {s.qdrant_host}:{s.qdrant_port} is not reachable"))
    if s.embedder == "tei-docker":
        from hybrid_code_rag_mcp import docker_svc

        gpu = s.gpu_index if s.device == "cuda" else None
        with console.status("Starting TEI container (first start downloads the image and model)"):
            docker_svc.ensure_tei(s.tei_image, s.tei_port, s.model, gpu, s.tei_memory)
        console.print(f"  [green]✔[/] TEI ready (127.0.0.1:{s.tei_port}, {'GPU ' + str(gpu) if gpu is not None else 'CPU'})")


def _download_qdrant() -> None:
    from rich.progress import BarColumn, DownloadColumn, Progress, TextColumn, TransferSpeedColumn

    with Progress(TextColumn("  Downloading Qdrant (sha256 verified)"), BarColumn(), DownloadColumn(),
                  TransferSpeedColumn(), console=console) as p:
        t = p.add_task("dl", total=None)
        qdrant_bin.download(lambda done, total: p.update(t, completed=done, total=total or None))


def _fail(msg: str) -> int:
    console.print(f"[red]✖ {msg}[/]")
    return 1


def _require_settings() -> Settings:
    s = load_settings()
    if s is None:
        console.print("[yellow]No settings yet. Run:[/] hybrid-code-rag-mcp setup")
        raise typer.Exit(2)
    return s


def _require_repo(name: Optional[str]) -> Repo:
    repos = list_repos()
    if name is None:
        if len(repos) == 1:
            return repos[0]
        raise typer.Exit(_fail("several repositories registered; pass a name (see: list)"))
    try:
        return load_repo(paths.slug(name))
    except KeyError:
        raise typer.Exit(_fail(f"unknown repository {name!r} (see: list)"))


# ── Repo registration ───────────────────────────────────────────────────


def register_repo(path: Path, name: Optional[str], interactive: bool) -> Repo:
    path = Path(path).expanduser().resolve()
    info = detect.inspect_repo(path)
    kind = "git repo" if info.is_git else "folder (not a git repo root)"
    langs = ", ".join(info.languages) or "no known languages"
    console.print(f"  [green]✔[/] {kind}" + (f', branch "{info.branch}"' if info.branch else "")
                  + f", {info.files:,} files indexable ({langs})")
    if info.files == 0:
        console.print("  [yellow]! nothing to index with the default extensions[/]")
    repo_name = paths.slug(name or path.name)
    existing = {r.name for r in list_repos()}
    if repo_name in existing and Path(load_repo(repo_name).path) != path:
        repo_name = f"{repo_name}-{len(existing) + 1}"
    if interactive:
        repo_name = paths.slug(_ask().text("Name for this index:", default=repo_name).unsafe_ask())
    repo = Repo(
        name=repo_name, path=str(path),
        main_branch=info.branch if info.is_git and info.branch != "HEAD" else "",
        kind="git_repo" if info.is_git and info.branch and info.branch != "HEAD" else "folder",
        extensions=list(detect.DEFAULT_EXTENSIONS), exclude=list(detect.DEFAULT_EXCLUDE),
    )
    save_repo(repo)
    return repo


# ── Commands ────────────────────────────────────────────────────────────


@app.callback(invoke_without_command=True)
def _root(ctx: typer.Context,
          version: bool = typer.Option(False, "--version", help="Show the version and exit.")):
    if version:
        typer.echo(f"hybrid-code-rag-mcp {__version__}")
        raise typer.Exit()
    if ctx.invoked_subcommand is None:
        console.print(ctx.get_help())


@app.command()
def setup(
    repo: Optional[Path] = typer.Option(None, "--repo", help="Repository folder (asked when omitted)."),
    name: Optional[str] = typer.Option(None, help="Index name (default: folder name)."),
    embedder: Optional[str] = typer.Option(None, help="tei-docker | onnx (default: detected)."),
    device: Optional[str] = typer.Option(None, help="cpu | cuda (default: detected)."),
    qdrant: Optional[str] = typer.Option(None, help="binary | docker | external."),
    qdrant_port: Optional[int] = typer.Option(None, help="Qdrant HTTP port (default 16333)."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Accept the defaults, ask nothing."),
    no_index: bool = typer.Option(False, "--no-index", help="Configure only; index later."),
):
    """Short wizard: pick a repo, detect GPU/Docker, choose the engine, index, print the MCP config."""
    interactive = _interactive(yes)
    console.print(Panel.fit(f"[bold]hybrid-code-rag-mcp {__version__}[/]  ·  local code search for AI agents  "
                            "(no telemetry)", border_style="cyan"))
    # 1. Repository
    if repo is None:
        default = str(Path.cwd())
        if interactive:
            repo = Path(_ask().path("Where is your repository? (git repo or folder)", default=default,
                                    only_directories=True).unsafe_ask())
        else:
            repo = Path(default)
    r = register_repo(repo, name, interactive)

    # 2. Hardware
    console.print("\n[bold]Hardware[/]")
    hw = detect.hardware()
    for g in hw.gpus:
        console.print(f"  [green]✔[/] NVIDIA {g.name}, {g.memory_mb // 1024} GB, driver {g.driver}")
    if not hw.gpus:
        console.print("  [yellow]·[/] no NVIDIA GPU found")
    console.print(f"  [green]✔[/] CPU: {hw.cpu_threads} threads, {hw.ram_gb:g} GB RAM")
    console.print(f"  {'[green]✔[/] Docker ' + hw.docker if hw.docker else '[yellow]·[/] Docker not available'}")

    s = load_settings() or Settings()
    if qdrant_port:
        s.qdrant_port, s.qdrant_grpc_port = qdrant_port, qdrant_port + 1

    # 3. Embedding engine
    if embedder is None:
        embedder = "tei-docker" if hw.docker else "onnx"
        if interactive:
            choices = []
            if hw.docker:
                choices.append(_ask().Choice(
                    f"TEI in Docker{' on GPU' if hw.docker_gpu else ' (CPU)'} (recommended)", "tei-docker"))
            choices.append(_ask().Choice("ONNX in-process (no Docker)", "onnx"))
            if not hw.docker:
                console.print("  [dim]TEI in Docker is also supported if you install Docker.[/]")
            embedder = _ask().select("Embedding engine:", choices=choices, default=choices[0]).unsafe_ask()
    if embedder == "onnx":
        console.print(Panel(onnx_warning(bool(hw.docker)), title="ONNX vs TEI", border_style="yellow"))
    if device is None:
        device = "cuda" if hw.gpus and (embedder == "onnx" or hw.docker_gpu) else "cpu"
        if hw.gpus and interactive:
            device = "cuda" if _ask().confirm("Use the GPU for embeddings?", default=True).unsafe_ask() else "cpu"
    if embedder == "onnx" and device == "cuda" and not _onnx_cuda_available():
        console.print("  [yellow]! ONNX on GPU needs onnxruntime-gpu in this environment:[/]\n"
                      "    uvx --with \"onnxruntime-gpu[cuda,cudnn]==1.24.4\" hybrid-code-rag-mcp setup\n"
                      "  Falling back to CPU for now.")
        device = "cpu"
    s.embedder, s.device = embedder, device
    if embedder == "tei-docker":
        s.tei_image = detect.tei_gpu_image(hw.gpus[0].compute_cap) if device == "cuda" and hw.gpus else detect.TEI_CPU_IMAGE
        if device == "cpu" and not s.tei_memory:
            s.tei_memory = "4g"

    # 4. Qdrant
    if qdrant is None:
        qdrant = s.qdrant if load_settings() else "binary"
        if hw.docker and interactive:
            qdrant = _ask().select("Qdrant (vector database):", choices=[
                _ask().Choice(f"Native binary {qdrant_bin.QDRANT_VERSION}, managed by this tool (recommended)", "binary"),
                _ask().Choice("Docker container", "docker")], default=None).unsafe_ask()
    s.qdrant = qdrant
    path = save_settings(s)
    console.print(f"\n  [green]✔[/] settings saved: {path}")
    configgen.write_config(s, r)

    if no_index:
        console.print(f"\nIndex later with: [bold]hybrid-code-rag-mcp index {r.name}[/]")
    else:
        ensure_services(s)
        rc = _index(s, r, clear=False)
        if rc:
            raise typer.Exit(rc)
    _print_clients(r.name)


def _onnx_cuda_available() -> bool:
    try:
        import onnxruntime as ort

        return "CUDAExecutionProvider" in ort.get_available_providers()
    except Exception as exc:  # noqa: BLE001  # best-effort: onnxruntime CUDA provider probe failed
        log_warn(f"onnxruntime CUDA provider probe failed ({exc}); using CPU")
        return False


@app.command()
def add(path: Path = typer.Argument(..., help="Repository folder."),
        name: Optional[str] = typer.Option(None, help="Index name (default: folder name)."),
        no_index: bool = typer.Option(False, "--no-index", help="Register only."),
        yes: bool = typer.Option(False, "--yes", "-y")):
    """Add another repository (uses the engine chosen in setup)."""
    s = _require_settings()
    r = register_repo(path, name, _interactive(yes))
    configgen.write_config(s, r)
    if not no_index:
        ensure_services(s)
        rc = _index(s, r, clear=False)
        if rc:
            raise typer.Exit(rc)
    _print_clients(r.name)


@app.command("list")
def list_cmd():
    """Show registered repositories."""
    repos = list_repos()
    if not repos:
        console.print("No repositories yet. Run: hybrid-code-rag-mcp setup")
        return
    for r in repos:
        typer.echo(f"{r.name}\t{r.path}\t{r.main_branch or '-'}")


@app.command()
def index(name: Optional[str] = typer.Argument(None, help="Repository name (default: the only one)."),
          all_repos: bool = typer.Option(False, "--all", help="Refresh every repository."),
          clear: bool = typer.Option(False, "--clear", help="Rebuild from scratch.")):
    """Index or refresh (only changed files are re-embedded)."""
    s = _require_settings()
    repos = list_repos() if all_repos else [_require_repo(name)]
    ensure_services(s)
    codes = [_index(s, r, clear) for r in repos]
    raise typer.Exit(combine_index_exit_codes(codes))


def combine_index_exit_codes(codes) -> int:
    """Combine per-repo indexer exit codes for ``index --all``.

    The first non-75 error wins. If every failure was a busy lock (75),
    return 75. If every run succeeded, return 0.
    """
    from hybrid_code_rag_mcp.index_lock import EXIT_LOCKED

    for code in codes:
        if int(code) not in (0, EXIT_LOCKED):
            return int(code)
    if any(int(code) == EXIT_LOCKED for code in codes):
        return EXIT_LOCKED
    return 0


def _index(s: Settings, r: Repo, clear: bool) -> int:
    from hybrid_code_rag_mcp.index_lock import EXIT_LOCKED, lock_path_for_repo
    from hybrid_code_rag_mcp.progress import run_index

    cfg = configgen.write_config(s, r)
    flags = ["--verbose"] + (["--clear", "--yes"] if clear else [])
    log = paths.logs_dir() / f"index-{r.name}-{time.strftime('%Y%m%d-%H%M%S')}.log"
    console.print(f"\n[bold]Indexing {r.name}[/]  [dim]({r.path})[/]")
    t0 = time.time()
    rc, prog = run_index(engine.indexer_cmd(cfg, *flags), engine.child_env(paths.home()),
                         str(engine.engine_root()), log, console)
    if rc == EXIT_LOCKED:
        console.print(
            f"[red]✖ already being indexed[/]  "
            f"[dim](exit {EXIT_LOCKED}, lock {lock_path_for_repo(s, r)})[/]"
        )
        return EXIT_LOCKED
    if rc != 0:
        console.print(f"[red]✖ indexing failed (exit {rc}). Log: {log}[/]")
        for line in prog.errors[-5:]:
            console.print(f"  [red]{line[:200]}[/]")
        return rc
    took = time.time() - t0
    pts = f", {prog.total_points:,} chunks in the index" if prog.total_points is not None else ""
    console.print(f"  [green]✔[/] {r.name} indexed in {took:.0f}s{pts}.  Log: {log}")
    return 0


@app.command()
def serve(name: Optional[str] = typer.Argument(None, help="Repository name."),
          transport: str = typer.Option("stdio", help="stdio | streamable-http"),
          lazy: bool = typer.Option(True, "--lazy/--no-lazy", help="Load the model on the first request.")):
    """Run the MCP server for one repository (what MCP clients launch)."""
    s = _require_settings()
    r = _require_repo(name)
    ensure_services(s)
    cfg = configgen.write_config(s, r)
    # HTTP port/host and the Host/Origin check: set MCP_PORT / MCP_HOST /
    # MCP_ALLOWED_HOSTS / MCP_ALLOWED_ORIGINS in overrides.py next to the generated config.
    rc = engine.run_passthrough(engine.server_cmd(cfg, transport, lazy), engine.child_env(paths.home()))
    raise typer.Exit(rc)


@app.command("client-config")
def client_config(name: Optional[str] = typer.Argument(None),
                  client: str = typer.Option("claude-desktop", help=" | ".join(clients.CLIENTS))):
    """Print the MCP client snippet for a repository."""
    r = _require_repo(name)
    typer.echo(clients.snippet(client, r.name))


def _print_clients(name: str) -> None:
    console.print(f"\n[bold green]✔ Ready.[/] Add this to your MCP client "
                  f"([dim]{clients.config_location('claude-desktop')}[/]):")
    typer.echo(clients.snippet("claude-desktop", name), err=True)
    console.print(f"Other clients: hybrid-code-rag-mcp client-config {name} --client "
                  "cursor|vscode|claude-code|codex")
    console.print("Add another repo later:  hybrid-code-rag-mcp add <path>")


@app.command()
def doctor():
    """Show detected hardware, settings and service health."""
    hw = detect.hardware()
    typer.echo(f"version: {__version__}")
    typer.echo(f"home: {paths.home()}")
    typer.echo(f"engine: {engine.engine_root()}")
    typer.echo(f"cpu threads: {hw.cpu_threads}, ram: {hw.ram_gb} GB")
    typer.echo("gpus: " + (", ".join(f"{g.index}:{g.name} cc{g.compute_cap}" for g in hw.gpus) or "none"))
    typer.echo(f"docker: {hw.docker or 'not available'}")
    typer.echo(f"onnxruntime CUDA provider: {_onnx_cuda_available()}")
    s = load_settings()
    typer.echo(f"settings: {s if s else 'none (run setup)'}")
    if s:
        typer.echo(f"qdrant healthy: {qdrant_bin.healthy(s.qdrant_host, s.qdrant_port)}")
    for r in list_repos():
        typer.echo(f"repo: {r.name} -> {r.path}")


@qdrant_app.command("start")
def qdrant_start():
    s = _require_settings()
    ensure_services(Settings(**{**s.__dict__, "embedder": "onnx"}))


@qdrant_app.command("stop")
def qdrant_stop():
    s = _require_settings()
    if s.qdrant == "docker":
        from hybrid_code_rag_mcp import docker_svc

        ok = docker_svc.stop(docker_svc.QDRANT_CONTAINER)
    else:
        ok = qdrant_bin.stop()
    typer.echo("stopped" if ok else "not running")


@qdrant_app.command("status")
def qdrant_status():
    s = _require_settings()
    typer.echo(str(qdrant_bin.status(s.qdrant_port)))


def main(argv: Optional[List[str]] = None) -> None:
    if sys.platform == "win32":
        os.environ.setdefault("PYTHONIOENCODING", "utf-8")
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
            except (AttributeError, OSError, ValueError):
                log_debug("could not switch the stream to UTF-8", exc_info=True)
    app(args=argv, prog_name="hybrid-code-rag-mcp")
