# Install with uv (`uvx hybrid-code-rag-mcp`)

## Step 0: install uv

uv downloads its own Python, so you do not need a separate Python install.

Windows (PowerShell):

```powershell
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
```

Linux and macOS:

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
```

Then open a **new terminal** and check that it worked:

```text
uvx --version
```

### If `uvx` is missing

The installer adds `uv` and `uvx` to your user path, but the terminal that
ran the installer often does not see them yet. Open a new terminal and run
`uvx --version` again.

Typical errors and the fix (complete Step 0, then open a new terminal):

- PowerShell: `uvx : The term 'uvx' is not recognized as the name of a cmdlet, function, script file, or operable program.`
- CMD: `'uvx' is not recognized as an internal or external command, operable program or batch file.`
- bash / zsh: `uvx: command not found`

### Alternatives: pipx and pip

If you already have Python 3.11–3.13 and prefer not to use uv:

```text
pipx install hybrid-code-rag-mcp
# or
pip install hybrid-code-rag-mcp
```

Those installs put the `hybrid-code-rag-mcp` command on your `PATH`. The
commands are the same as with uvx, without the `uvx` prefix:

```text
hybrid-code-rag-mcp setup
hybrid-code-rag-mcp add <path>
hybrid-code-rag-mcp index
hybrid-code-rag-mcp serve my-app
```

`python -m hybrid_code_rag_mcp setup` also works after `pip install`.

`hybrid-code-rag-mcp` indexes a code repository into a local Qdrant
(dense embeddings + BM25) and serves it to AI agents over MCP. This page
covers the packaged install: no git clone, no Python config files.

> **Status:** the package is not on PyPI yet. Until it is, build the wheel
> from a clone (see [From a clone](#from-a-clone-before-the-pypi-release))
> and pass it with `--from`.

The classic clone workflow (`python src/index_rag.py --config ...`,
`project-configs/`, `scripts/*.bat|*.sh`) is unchanged and fully supported;
see the [README](../README.md).

## Requirements

- [uv](https://docs.astral.sh/uv/) (it brings its own Python 3.11–3.13).
- Windows 10/11 x64 or Linux x86_64. macOS is not tested yet.
- Optional: Docker (for TEI, the fastest embedding server) and an NVIDIA GPU.

## Quick start

The same commands work in PowerShell, CMD and bash.

```text
uvx hybrid-code-rag-mcp setup
```

`setup` asks a few questions:

1. **Where is your repository?** A git repository root (the current branch
   becomes the indexed main branch) or a plain folder.
2. **Hardware.** NVIDIA GPUs (via `nvidia-smi`), CPU threads, RAM and
   Docker are detected and shown.
3. **Embedding engine.**
   - Docker found: TEI in Docker is proposed (GPU image when an NVIDIA GPU
     is usable, otherwise the CPU image capped at 4 GB RAM).
   - No Docker: ONNX Runtime in-process is used, with a warning about speed
     and memory (numbers below). TEI stays available if you install Docker
     and run `setup` again.
4. **GPU.** Proposed when an NVIDIA GPU is present.
5. **Qdrant.** A pinned native Qdrant binary is downloaded (SHA-256
   verified), bound to `127.0.0.1` only, and run as one background process.
   With Docker you can pick a Qdrant container instead.

Then it indexes the repository with progress bars and prints an MCP client
snippet, for example:

```json
{
  "mcpServers": {
    "hcr-my-app": {
      "command": "C:\\Users\\you\\.local\\bin\\uvx.exe",
      "args": ["hybrid-code-rag-mcp", "serve", "my-app"]
    }
  }
}
```

The command is an absolute path because MCP clients often start servers
without your shell's `PATH`.

Non-interactive: `uvx hybrid-code-rag-mcp setup --repo <path> --yes`
(add `--embedder onnx|tei-docker`, `--device cpu|cuda`,
`--qdrant binary|docker|external`, `--no-index` as needed).

## Commands

| Command | What it does |
|---|---|
| `setup` | Wizard: repository, hardware, engine, Qdrant, first index, client snippet. |
| `add <path>` | Register and index another repository with the same engine. |
| `list` | Registered repositories. |
| `index [name] [--all] [--clear]` | Refresh (only changed files are re-embedded) or rebuild. |
| `serve [name]` | Run the MCP server over stdio (what MCP clients launch). `--transport streamable-http` for HTTP. |
| `client-config [name] --client claude-desktop\|cursor\|vscode\|claude-code\|codex` | Print a client snippet. |
| `qdrant start\|stop\|status` | Manage the local Qdrant. |
| `doctor` | Detected hardware, settings, service health. |

## Where things live

`HCR_HOME` (default `%LOCALAPPDATA%\hybrid-code-rag-mcp` on Windows,
`~/.local/share/hybrid-code-rag-mcp` on Linux):

```text
settings.toml            engine, device, Qdrant mode, ports
repos/<name>/repo.toml   path, branch, extensions, excludes (editable)
repos/<name>/config.py   generated classic config (do not edit)
repos/<name>/overrides.py  optional: your own settings, loaded last
repos/<name>/index/      manifests and index state
qdrant-storage/          Qdrant data (binary mode)
bin/qdrant-<version>/    the Qdrant binary
models/                  ONNX / TEI model cache
logs/                    index logs, qdrant.log
```

The generated `config.py` is an ordinary project config, so
`python src/index_rag.py --config <HCR_HOME>/repos/<name>/config.py` from a
clone works too. Any setting from [configuration](configuration.md) can go
in `overrides.py`.

Default ports: Qdrant `16333` (HTTP) / `16334` (gRPC), TEI `18080`, all on
`127.0.0.1`. Change them in `settings.toml`.

## Engines: ONNX vs TEI

Both run the same model, `jinaai/jina-embeddings-v2-base-code` (768-d).

- **ONNX (in-process)**: `EMBED_BACKEND = "onnx"`, ONNX Runtime through
  fastembed. No Docker and no PyTorch. On CPU it uses half the logical cores
  and one chunk per call (faster than padded batches on CPU).
- **TEI (Docker)**: Hugging Face Text Embeddings Inference. The GPU images are
  the fastest option for large repositories.

### Measurements (CPU)

Measured on 2026-12-05 on one laptop (24-core / 32-thread Intel CPU, no GPU
used), embedding all 1 513 chunks of this repository's `src/` and `docs/`
(95 files, ~1 200 characters per chunk on average):

| | ONNX in-process (CPU) | TEI CPU in Docker |
|---|---|---|
| Throughput, inputs cut at 1 024 tokens (ONNX CPU default) | 2.6 chunks/s | 3.7 chunks/s (indexer run) |
| Throughput, inputs cut at 4 096 tokens | 2.3 chunks/s (256-chunk sample) | not measured |
| CPU threads busy | ~16 of 32 | ~32 of 32 |
| Memory | 1.7 GB peak RSS (1 024 cap); 4 096 cap: 3.1 GB on the sample, ~5 GB seen on a repo with long files | 1.2 GB with `--memory 4g --max-batch-tokens 1024`; ~13 GB after warm-up with TEI defaults and no cap (with defaults and a 4 GB cap it was OOM-killed at warm-up) |
| Single query, p50 / p95 | 21 / 25 ms | 31 / 56 ms (HTTP included) |
| Vector parity | cosine ≥ 0.999999 on all 1 513 chunks and 20 queries when both cut inputs at 1 024 tokens (TEI's CPU image runs the same `onnx/model.onnx`) | |

On CPU, `setup` writes `ONNX_MAX_LENGTH = 1024` to keep memory bounded
(set `onnx_max_length` in `settings.toml` to change it, then run
`hybrid-code-rag-mcp index --clear`). With CUDA the engine default
(`EMBED_MAX_SEQ_LENGTH`, 4 096) applies.

So on CPU, ONNX is about 30% slower than TEI but uses half the cores and
needs no Docker; both are slow for big repositories (50 000 chunks take
about 5 hours with ONNX). The setup wizard quotes these numbers.

Method: ONNX through `shared.onnx_embedding.OnnxEmbedding` (16 threads, one
chunk per call, which was about 2x faster than padded batches of 4–16 and
faster than 8 or 24 threads or the ONNX Runtime default); TEI throughput from a full
`src/index_rag.py --clear` run (pipeline depth 6, 16 concurrent requests);
memory from `psutil` RSS sampling (ONNX) and `docker stats` (TEI).

GPU numbers are not measured yet.

The collection provenance records the backend family (`onnx`, `tei`,
`pytorch` or `openai`) and an embedding fingerprint. Mixing backends on
an existing collection is blocked (for example ONNX then TEI, or the
reverse). A non-empty collection with no recorded backend is treated as
non-ONNX (ONNX did not exist when those indexes were built); TEI,
PyTorch and OpenAI keep working as before. Reindex with `index --clear`,
or switch the config back to the original backend.

### NVIDIA GPU without Docker (ONNX on CUDA)

ONNX on CUDA needs `onnxruntime-gpu` instead of the CPU `onnxruntime`.
This path is **not verified yet**. `setup` falls back to CPU when the
CUDA provider is missing, and a CUDA request that loads only the CPU
provider is an error, not a silent fallback.

## From a clone (before the PyPI release)

```text
git clone https://github.com/jakubstuglik/hybrid-code-rag-mcp.git
cd hybrid-code-rag-mcp
uv build --wheel
uvx --from dist/hybrid_code_rag_mcp-<version>-py3-none-any.whl hybrid-code-rag-mcp setup
```

Set `HCR_UVX_FROM=<absolute path to the wheel>` so the printed client
snippets use the same `--from` argument.

uv caches the tool environment by version. After rebuilding a wheel with the
same version, run `uvx --refresh-package hybrid-code-rag-mcp --from <wheel> hybrid-code-rag-mcp --version`
once so `uvx` picks up the new build.

## Indexer lock and exit codes

A write run (`index`, or `python src/index_rag.py` without `--dry-run`)
takes an exclusive lock at `{index path}/index.lock`. If another writer
already holds it, the process exits **75** (`EX_TEMPFAIL`) with
"already being indexed". That is distinct from exit 1 (Qdrant or TEI
unavailable) and exit 3 (a pending journal that needs a retry after a
Qdrant problem). `--dry-run`, `--help` and `--version` take no lock.
`--calculate-histogram` and `--log-to-file` write under the index path,
so they run after the lock is acquired.

The sole owner of the lock is the `index_rag.py` process that writes.
The installable CLI does not hold the lock: it starts that process and
maps exit 75 to "already being indexed". If the CLI process is killed,
the lock stays with the still-running indexer until that writer exits.
`index --all` returns the first non-75 error, or 75 if every failure was
a busy lock, or 0 if every repository succeeded.

`src/refresh_guard.py` (cron) starts the indexer and returns its exit
code, including 75. Exit 75 is a temporary failure: the guard does not
treat it as a stuck run and does not change its skip-counter state.

## Troubleshooting

- **`uvx` is not recognized / `command not found`**: uv is not installed,
  or this terminal was opened before the install. See [Step 0](#step-0-install-uv).
- **`Security Violation [pathsec.open]: refusing multiply-linked file`**:
  uv installs packages as hard links to its cache, and NLTK 3.10 refuses
  hard-linked data files. The CLI copies llama-index's bundled NLTK data to
  `HCR_HOME/nltk_cache` and points `NLTK_DATA` at it. In a manual
  environment, install with `uv pip install --link-mode copy ...`.
- **`already being indexed` (exit 75)**: another `index` or
  `python src/index_rag.py` is writing this collection. Wait for it to
  finish and retry. This is a temporary failure, not a Qdrant/TEI error.
- **Qdrant port busy**: another process uses `16333`; set `qdrant_port` in
  `settings.toml`.
- **Windows SmartScreen / antivirus** may block the downloaded Qdrant
  binary; choose the Docker Qdrant in `setup` or allow the file.
