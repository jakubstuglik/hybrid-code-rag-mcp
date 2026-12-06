"""Tests for the installable front end (hybrid_code_rag_mcp) and the ONNX backend."""

import json
import os
import socket
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest

pytest.importorskip("typer")
pytest.importorskip("questionary")

from typer.testing import CliRunner  # noqa: E402

from hybrid_code_rag_mcp import clients, configgen, engine, paths, qdrant_bin  # noqa: E402
from hybrid_code_rag_mcp.progress import IndexProgress  # noqa: E402
from hybrid_code_rag_mcp.settings import (  # noqa: E402
    Repo, Settings, dumps, list_repos, load_repo, load_settings, save_repo, save_settings,
)


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "hcr-home"
    monkeypatch.setenv("HCR_HOME", str(h))
    return h


@pytest.fixture
def git_repo(tmp_path):
    repo = tmp_path / "My App"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "main.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (repo / "node_modules").mkdir()
    (repo / "node_modules" / "x.js").write_text("x", encoding="utf-8")
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t",
                    "commit", "-qm", "init"], check=True)
    return repo


def test_settings_and_repo_round_trip(home):
    s = Settings(embedder="tei-docker", device="cuda", qdrant="docker", qdrant_port=17000)
    save_settings(s)
    assert load_settings() == s
    r = Repo(name="demo", path=r"C:\some path\demo", main_branch="main", extensions=[".py"], exclude=[".git"])
    save_repo(r)
    assert load_repo("demo") == r
    assert [x.name for x in list_repos()] == ["demo"]


def test_settings_validation_rejects_unknown_values(home):
    with pytest.raises(ValueError):
        save_settings(Settings(embedder="magic"))


def test_toml_writer_escapes_backslashes_and_quotes():
    import tomllib

    text = dumps({"p": 'C:\\a "b"', "n": 3, "f": False, "l": ["x", "y"]})
    assert tomllib.loads(text) == {"p": 'C:\\a "b"', "n": 3, "f": False, "l": ["x", "y"]}


def test_slug_and_collection_name():
    assert paths.slug("My App!") == "my-app"
    assert paths.collection_name("My App!") == "hcr_my_app"


def _load_generated(cfg_path):
    import config_loader

    return config_loader.get_config(config_path=str(cfg_path))


def test_generated_onnx_config_loads_with_the_classic_loader(home, git_repo):
    s = Settings(embedder="onnx", qdrant_port=16999)
    r = Repo(name="my-app", path=str(git_repo), main_branch="main", kind="git_repo",
             extensions=[".py"], exclude=["node_modules"])
    cfg = _load_generated(configgen.write_config(s, r))
    assert cfg.EMBED_BACKEND == "onnx" and cfg.USE_TEI is False
    assert cfg.QDRANT_MODE == "remote" and cfg.QDRANT_PORT == 16999 and cfg.QDRANT_HOST == "127.0.0.1"
    assert cfg.COLLECTION_NAME == "hcr_my_app"
    assert cfg.SOURCE_DIRS[0]["type"] == "git_repo" and cfg.SOURCE_DIRS[0]["main_branch"] == "main"
    assert Path(cfg.get_index_path()).is_absolute()
    assert cfg.MCP_TOOL_NAME == "search_my_app"
    assert cfg.ONNX_MAX_LENGTH == 1024  # bounded RAM on CPU

    from shared.embedding import get_embed_backend_family, uses_tei_container, validate_device_config

    assert get_embed_backend_family(cfg) == "onnx"
    assert not uses_tei_container(cfg)
    assert validate_device_config(cfg).ok


def test_onnx_max_length_on_cuda_and_explicit(home, git_repo):
    r = Repo(name="a", path=str(git_repo), main_branch="main", kind="git_repo",
             extensions=[".py"], exclude=[])
    cuda = _load_generated(configgen.write_config(Settings(embedder="onnx", device="cuda"), r))
    assert not hasattr(cuda, "ONNX_MAX_LENGTH") or cuda.ONNX_MAX_LENGTH is None
    explicit = _load_generated(configgen.write_config(Settings(embedder="onnx", onnx_max_length=2048), r))
    assert explicit.ONNX_MAX_LENGTH == 2048


def test_generated_tei_config_and_overrides(home, git_repo):
    s = Settings(embedder="tei-docker", tei_port=18555)
    r = Repo(name="my-app", path=str(git_repo), main_branch="main", extensions=[".py"])
    p = configgen.write_config(s, r)
    (p.parent / "overrides.py").write_text("TOP_K = 3\nMCP_PORT = 9999\n", encoding="utf-8")
    cfg = _load_generated(p)
    assert cfg.USE_TEI is True and cfg.TEI_MANAGE_DOCKER is False
    assert cfg.TEI_URL == "http://127.0.0.1:18555"
    assert cfg.MCP_PORT == 9999
    from shared.embedding import get_embed_backend_family

    assert get_embed_backend_family(cfg) == "tei"


def test_folder_repo_becomes_source_set(home, tmp_path):
    folder = tmp_path / "plain"
    folder.mkdir()
    s = Settings()
    r = Repo(name="plain", path=str(folder), kind="folder", extensions=[".md"])
    cfg = _load_generated(configgen.write_config(s, r))
    assert cfg.SOURCE_DIRS[0]["type"] == "source_set"


def test_existing_family_detection_unchanged():
    from shared.embedding import get_embed_backend_family

    assert get_embed_backend_family(types.SimpleNamespace(USE_TEI=True)) == "tei"
    assert get_embed_backend_family(types.SimpleNamespace(USE_TEI=False)) == "pytorch"
    assert get_embed_backend_family(types.SimpleNamespace(USE_TEI=True, EMBED_BACKEND="openai")) == "openai"


class _FakeSession:
    def __init__(self, providers):
        self._p = providers

    def get_providers(self):
        return list(self._p)


class _FakeModel:
    """Stands in for fastembed.TextEmbedding: vector = [len(text), 1, 0...]."""

    def __init__(self, model_name, providers, **kw):
        self.kw = kw
        active = [p for p in providers if p == "CPUExecutionProvider"]
        self.model = types.SimpleNamespace(model=_FakeSession(active), tokenizer=None)
        self.calls = []

    def embed(self, texts, batch_size=16):
        import numpy as np

        self.calls.append(list(texts))
        for t in texts:
            yield np.array([float(len(t)), 1.0, 0.0])


def test_onnx_embedding_normalizes_prefixes_and_keeps_order():
    from shared.onnx_embedding import OnnxEmbedding

    m = OnnxEmbedding(model_factory=_FakeModel, query_prefix="q: ", text_prefix="d: ", batch_size=2)
    q = m.get_query_embedding("abc")
    assert abs(sum(v * v for v in q) - 1.0) < 1e-9
    assert m._model.calls[-1] == ["q: abc"]
    texts = ["a" * 5, "b" * 50, "c" * 1, "d" * 20]
    out = m.embed_concurrent(texts)
    expect = [len("d: ") + len(t) for t in texts]
    got = [round(v[0] / v[1]) for v in out]
    assert got == expect
    assert m.served_model_name() == "jinaai/jina-embeddings-v2-base-code"


def test_onnx_cuda_request_without_cuda_provider_fails_loudly():
    from shared.onnx_embedding import OnnxEmbedding

    with pytest.raises(RuntimeError, match="CUDA"):
        OnnxEmbedding(model_factory=_FakeModel, device="cuda")


def test_get_embed_model_returns_onnx_backend(monkeypatch):
    import shared.onnx_embedding as oe
    from shared.embedding import get_embed_model

    monkeypatch.setattr(oe, "onnx_embedding_from_config", lambda cfg: ("onnx", cfg.MODEL_NAME))
    cfg = types.SimpleNamespace(EMBED_BACKEND="onnx", MODEL_NAME="m")
    assert get_embed_model(cfg=cfg) == ("onnx", "m")


def test_progress_parser_tracks_files_and_chunks():
    p = IndexProgress()
    for line in [
        "[2026-12-05 10:47:05.777] Found 95 new, 0 modified, 0 deleted",
        "[2026-12-05 10:47:06.000] Processing (10/95) src/a.py [master]...",
        "[2026-12-05 10:47:13.979] Flushing pool #1: 518 chunks from 24 files (pipelined)",
        "[x]   Pool embedded 100/518 nodes",
        "[2026-12-05 10:47:14.207] Flushing pool #2: 1,052 chunks from 28 files",
        "  Total points:             1,571",
    ]:
        p.feed(line)
    assert p.files_total == 95 and p.files_done == 10
    assert p.chunks_queued == 1570 and p.chunks_embedded == 1570
    assert p.total_points == 1571 and not p.up_to_date


def test_client_snippets_use_absolute_command(monkeypatch):
    monkeypatch.delenv("HCR_UVX_FROM", raising=False)
    for client in ("claude-desktop", "cursor", "vscode"):
        data = json.loads(clients.snippet(client, "demo"))
        entry = next(iter(next(iter(data.values())).values()))
        assert Path(entry["command"]).is_absolute()
        assert entry["args"][-2:] == ["serve", "demo"]
    assert "[mcp_servers.hcr-demo]" in clients.snippet("codex", "demo")
    assert clients.snippet("claude-code", "demo").startswith("claude mcp add hcr-demo -- ")


def test_qdrant_assets_cover_mvp_platforms_and_bad_checksum_is_rejected(home, monkeypatch, tmp_path):
    assert ("windows", "x86_64") in qdrant_bin.ASSETS and ("linux", "x86_64") in qdrant_bin.ASSETS
    monkeypatch.setattr(qdrant_bin, "platform_key", lambda: ("linux", "x86_64"))

    class _Resp:
        headers = {"Content-Length": "4"}

        def __init__(self):
            self._done = False

        def read(self, n):
            if self._done:
                return b""
            self._done = True
            return b"evil"

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(qdrant_bin.urllib.request, "urlopen", lambda *a, **k: _Resp())
    with pytest.raises(RuntimeError, match="checksum"):
        qdrant_bin.download()
    assert not any(qdrant_bin.exe_path().parent.glob("*.part"))


def test_qdrant_start_binds_loopback_only(home, monkeypatch):
    seen = {}
    monkeypatch.setattr(qdrant_bin, "healthy", lambda h, p, timeout=2.0: bool(seen))
    monkeypatch.setattr(qdrant_bin, "port_in_use", lambda h, p: False)
    monkeypatch.setattr(qdrant_bin, "_docker_published_http_port", lambda: None)
    monkeypatch.setattr(qdrant_bin, "download", lambda progress=None: Path("qdrant"))

    class _P:
        pid = 4242

        def poll(self):
            return None

    def fake_popen(args, **kw):
        seen.update(kw["env"])
        return _P()

    monkeypatch.setattr(qdrant_bin.subprocess, "Popen", fake_popen)
    assert qdrant_bin.start(16555, 16556, wait_s=5) == 4242
    assert seen["QDRANT__SERVICE__HOST"] == "127.0.0.1"
    assert seen["QDRANT__SERVICE__HTTP_PORT"] == "16555"
    assert seen["QDRANT__TELEMETRY_DISABLED"] == "true"


def test_engine_paths_and_env(home):
    root = engine.engine_root()
    assert (root / "src" / "index_rag.py").is_file()
    env = engine.child_env(home)
    assert str(root / "src") in env["PYTHONPATH"].split(__import__("os").pathsep)
    cmd = engine.indexer_cmd(Path("cfg.py"), "--clear")
    assert cmd[0] == sys.executable and cmd[-3:] == ["--config", "cfg.py", "--clear"]


def test_cli_setup_non_interactive_then_list_and_client_config(home, git_repo, monkeypatch):
    from hybrid_code_rag_mcp import cli, detect

    monkeypatch.setattr(detect, "hardware", lambda check_docker=True: detect.Hardware(cpu_threads=8, ram_gb=16.0))
    runner = CliRunner()
    res = runner.invoke(cli.app, ["setup", "--repo", str(git_repo), "--yes", "--no-index"])
    assert res.exit_code == 0, res.output
    s = load_settings()
    assert s.embedder == "onnx" and s.device == "cpu" and s.qdrant == "binary"
    assert (paths.repo_dir("my-app") / "config.py").is_file()
    res = runner.invoke(cli.app, ["list"])
    assert "my-app" in res.output
    res = runner.invoke(cli.app, ["client-config", "my-app", "--client", "vscode"])
    assert res.exit_code == 0 and '"serve"' in res.output
    res = runner.invoke(cli.app, ["--version"])
    assert res.exit_code == 0 and "hybrid-code-rag-mcp" in res.output


def test_cli_setup_with_docker_proposes_tei(home, git_repo, monkeypatch):
    from hybrid_code_rag_mcp import cli, detect

    hw = detect.Hardware(cpu_threads=8, ram_gb=16.0, docker="29.0")
    monkeypatch.setattr(detect, "hardware", lambda check_docker=True: hw)
    res = CliRunner().invoke(cli.app, ["setup", "--repo", str(git_repo), "--yes", "--no-index"])
    assert res.exit_code == 0, res.output
    s = load_settings()
    assert s.embedder == "tei-docker" and s.device == "cpu" and s.tei_memory == "4g"


def test_onnx_warning_quotes_measured_numbers():
    from hybrid_code_rag_mcp import cli, perf

    text = cli.onnx_warning(docker_present=False)
    assert f"{perf.ONNX_CPU_CHUNKS_PER_S:g}" in text and "install Docker" in text
    assert perf.ONNX_CPU_CHUNKS_PER_S > 0 and perf.TEI_CPU_CHUNKS_PER_S > 0

def test_combine_index_exit_codes_prefers_real_errors_over_75():
    from hybrid_code_rag_mcp.cli import combine_index_exit_codes

    assert combine_index_exit_codes([75, 1]) == 1
    assert combine_index_exit_codes([1, 75]) == 1
    assert combine_index_exit_codes([75, 75]) == 75
    assert combine_index_exit_codes([0, 75]) == 75
    assert combine_index_exit_codes([0, 0]) == 0
    assert combine_index_exit_codes([75, 2, 1]) == 2
    assert combine_index_exit_codes([]) == 0


def test_index_all_return_code_precedence(home, git_repo, monkeypatch, tmp_path):
    from hybrid_code_rag_mcp import cli, detect

    monkeypatch.setattr(detect, "hardware", lambda check_docker=True: detect.Hardware(cpu_threads=8, ram_gb=16.0))
    runner = CliRunner()
    res = runner.invoke(cli.app, ["setup", "--repo", str(git_repo), "--yes", "--no-index"])
    assert res.exit_code == 0, res.output
    other = tmp_path / "other-app"
    other.mkdir()
    (other / "f.py").write_text("x = 1\n", encoding="utf-8")
    res = runner.invoke(cli.app, ["add", str(other), "--yes", "--no-index"])
    assert res.exit_code == 0, res.output
    monkeypatch.setattr(cli, "ensure_services", lambda s: None)

    def run_case(codes, expected):
        queue = list(codes)
        monkeypatch.setattr(cli, "_index", lambda *a, **k: queue.pop(0))
        result = runner.invoke(cli.app, ["index", "--all"])
        assert result.exit_code == expected, (codes, result.output)

    run_case([75, 1], 1)
    run_case([1, 75], 1)
    run_case([75, 75], 75)
    run_case([0, 75], 75)
    run_case([0, 0], 0)


def test_cli_index_exits_75_when_another_writer_holds_the_lock(home, git_repo, monkeypatch):
    """CLI vs a manual/foreign holder: the child index_rag exits 75, CLI maps it."""
    from hybrid_code_rag_mcp import cli, detect
    from hybrid_code_rag_mcp.index_lock import EXIT_LOCKED, guard_lock_class, lock_path_for_repo

    monkeypatch.setattr(detect, "hardware", lambda check_docker=True: detect.Hardware(cpu_threads=8, ram_gb=16.0))
    runner = CliRunner()
    res = runner.invoke(cli.app, ["setup", "--repo", str(git_repo), "--yes", "--no-index",
                                  "--qdrant-port", "16999"])
    assert res.exit_code == 0, res.output
    monkeypatch.setattr(cli, "ensure_services", lambda s: None)
    s = load_settings()
    r = load_repo("my-app")
    holder = guard_lock_class()(lock_path_for_repo(s, r))
    assert holder.acquire(timeout_s=0)
    try:
        res = runner.invoke(cli.app, ["index", "my-app"])
    finally:
        holder.release()
    text = (res.output or "") + (res.stderr or "")
    assert res.exit_code == EXIT_LOCKED, text
    assert "already being indexed" in text
    assert "index.lock" in text


def test_cli_index_does_not_self_block(home, git_repo, monkeypatch):
    """The CLI does not pre-acquire the lock, so its own child is not rejected with 75."""
    from hybrid_code_rag_mcp import cli, detect
    from hybrid_code_rag_mcp.index_lock import EXIT_LOCKED

    monkeypatch.setattr(detect, "hardware", lambda check_docker=True: detect.Hardware(cpu_threads=8, ram_gb=16.0))
    runner = CliRunner()
    res = runner.invoke(cli.app, ["setup", "--repo", str(git_repo), "--yes", "--no-index",
                                  "--qdrant-port", "16999"])
    assert res.exit_code == 0, res.output
    monkeypatch.setattr(cli, "ensure_services", lambda s: None)
    res = runner.invoke(cli.app, ["index", "my-app"])
    text = (res.output or "") + (res.stderr or "")
    assert res.exit_code != EXIT_LOCKED, text
    assert "already being indexed" not in text
    # Nothing is listening on the test Qdrant port; the child must get past the lock.
    assert res.exit_code != 0


def test_cli_and_manual_locks_are_the_same_file(home, git_repo, monkeypatch):
    from hybrid_code_rag_mcp import detect
    from hybrid_code_rag_mcp.index_lock import lock_path_for_repo

    monkeypatch.setattr(detect, "hardware", lambda check_docker=True: detect.Hardware(cpu_threads=8, ram_gb=16.0))
    res = CliRunner().invoke(__import__("hybrid_code_rag_mcp.cli", fromlist=["app"]).app,
                             ["setup", "--repo", str(git_repo), "--yes", "--no-index"])
    assert res.exit_code == 0, res.output
    s = load_settings()
    r = load_repo("my-app")
    values = configgen.config_values(s, r)
    expected = Path(values["BASE_PATH"]) / values["MODEL_PATH"] / "index.lock"
    assert lock_path_for_repo(s, r) == expected
    assert expected.name == "index.lock"


def test_qdrant_port_and_storage_never_claim_a_foreign_instance(home):
    assert qdrant_bin.DEFAULT_HTTP_PORT == 16333
    assert qdrant_bin.DEFAULT_GRPC_PORT == 16334
    assert qdrant_bin.LISTEN_HOST == "127.0.0.1"
    assert qdrant_bin.claimed_storage() == home / "qdrant-storage"
    claim = qdrant_bin.validate_endpoints(16333, 16334)
    assert claim.listen_host == "127.0.0.1" and claim.storage == paths.qdrant_storage() and not claim.reuse
    with pytest.raises(qdrant_bin.ForeignInstanceError, match="storage"):
        qdrant_bin.validate_endpoints(16333, 16334, home.parent / "someone-elses-qdrant")
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        port = sock.getsockname()[1]
        with pytest.raises(qdrant_bin.ForeignInstanceError, match="already in use"):
            qdrant_bin.validate_endpoints(port, port + 1)


def test_qdrant_reuses_only_our_daemon(home, monkeypatch):
    monkeypatch.setattr(qdrant_bin, "port_in_use", lambda h, p: p == 16333)
    monkeypatch.setattr(qdrant_bin, "managed_http_port", lambda: 16333)
    claim = qdrant_bin.validate_endpoints(16333, 16334)
    assert claim.reuse is True
    monkeypatch.setattr(qdrant_bin, "managed_http_port", lambda: None)
    with pytest.raises(qdrant_bin.ForeignInstanceError, match="already in use"):
        qdrant_bin.validate_endpoints(16333, 16334)


def test_docker_qdrant_args_bind_loopback_and_our_storage(home, monkeypatch):
    from hybrid_code_rag_mcp import docker_svc

    monkeypatch.setattr(qdrant_bin, "port_in_use", lambda h, p: False)
    args = docker_svc.qdrant_run_args(16333, 16334)
    joined = " ".join(args)
    assert docker_svc.QDRANT_CONTAINER in args
    assert "127.0.0.1:16333:6333" in joined
    assert "127.0.0.1:16334:6334" in joined
    assert f"{paths.qdrant_storage()}:/qdrant/storage" in joined
