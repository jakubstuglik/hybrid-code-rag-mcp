# Changelog

All notable user-facing changes to this project are listed here, newest first.
The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and the project uses [Semantic Versioning](https://semver.org/) in its 0.x form.
Each release is tagged `vX.Y.Z` in git. The running version is printed by
`python src/index_rag.py --version`, logged when the indexer or the MCP server
starts, recorded in `index_manifest.json` and shown by `get_index_state`.

## Versioning rules

- **PATCH** (0.9.**1**): fixes that change neither search results nor config.
- **MINOR** (0.**10**.0): new features, new settings, changed defaults or
  behaviour that work on an existing index.
- **Reindex required or config incompatible:** a MINOR bump while the project
  is below 1.0, flagged with **Reindex required** or **Config change required**
  in the upgrade notes. From 1.0 on, such changes bump MAJOR.
- **Every release updates the link references** at the bottom of this file:
  add `[X.Y.Z]: .../compare/v<previous>...vX.Y.Z` and point `[Unreleased]`
  at `.../compare/vX.Y.Z...HEAD`. Without them GitHub shows the release as
  plain text and the unreleased diff starts at an old tag.

"Reindex" means a full rebuild with
`python src/index_rag.py --config <name> --clear --yes`. Query-time changes take
effect after restarting the MCP server. Detailed upgrade tables live in
[docs/indexing.md](docs/indexing.md#upgrading--migration-notes-indexing-pipeline).

## [Unreleased]

## [0.28.1] - 2026-12-31

### Fixed
- T-SQL force-split no longer recurses forever on a procedure body that is one long
  `INSERT` column list. Cutting at the `INSERT` line removed the context prefix and
  wrote the same prefix back, so the chunk stayed the same length until Python raised
  `RecursionError` and the refresh aborted. A split that does not make the oversized
  piece shorter is now rejected. The body is then split in half, and a single
  over-long line is cut by character. Each piece stays at or under 16,000 characters
  and keeps the procedure name. No `--clear`. A file is re-chunked when the next
  refresh already has it marked modified.
- C# reader: `///` documentation comments still attach to the declaration directly
  below them, a documentation comment separated by a blank line does not attach, and a
  standalone documentation comment is still its own comment chunk. This holds for
  tree-sitter-c-sharp 0.25, where those comments are `documentation_comment` nodes that
  include the trailing newline; the dependency is now capped at `tree-sitter-c-sharp<0.26`.
- A gRPC `NOT_FOUND` is treated as a missing collection only when its error text names a
  collection: the word `collection` plus wording such as `not found`. A missing point
  (`Point 42 not found`) is not a missing collection, and an empty detail is no proof
  either. The same rule applies when the `grpc` package is not installed. A missing
  collection in qdrant-client local mode (in-memory or on-disk) raises
  `ValueError("Collection <name> not found")`; that exact message now counts as a missing
  collection, so the failed read is logged at debug instead of warning. Any other
  `ValueError` still warns.
- `--clear` no longer deletes the local manifest, journals and SQLite file just because
  `delete_collection` raised an error that looks like "collection not found": a gateway
  404 can say that while the collection still exists. It asks `collection_exists`, and
  only a result of exactly `False` removes the local files. `True`, any other value and a
  failed exists check abort and keep the local files. A normal delete that returns
  `false`, and a `None` result, behave as before.
- When a git diff or a temp-directory read fails for one branch or tag overlay, the
  indexer logs an error, leaves that overlay's points and success signature untouched,
  carries on with the other overlays and exits with code 1. Any other exception still
  propagates. A missing branch or tag name is still a skip, not a failure.
- A git diff whose output cannot be decoded as text, for example a file name that is not
  valid in the text encoding, counts as one failed overlay. The error is logged, that
  overlay is skipped, and the other overlays still run. The overlay phase is not aborted.
- The main-branch label stored in an index-state document is stripped. A blank label is
  skipped and the next repository's label is used, and search matches the main branch of
  every configured git repository, not only the first one. A single repository behaves as
  before.
- `get_config(config_path="demo")` resolves a bare name through `{name}/config.py`, then
  `project-configs/{name}/config.py`, then `{name}.py`, even when the working directory
  holds a file named `demo`. A path that has a directory part, or a `.py` suffix, is still
  that file.
- Killing a process tree can be given the process start time. If the PID has been reused
  by another process, or the start time cannot be confirmed, the kill is skipped and the
  log says the process is already gone. The refresh guard and the git pull guard pass the
  start time they already recorded.

## [0.28.0] - 2026-12-14

### Changed
- The release workflow attaches only the wheel and the sdist to the GitHub Release, and a
  release is published only when the test suite passed, including the CLI tests.
- **Config change required:** an explicit `main_branch` on a `git_repo` entry in
  `SOURCE_DIRS` that is empty, blank or not a string is rejected when the config is
  loaded (`RuntimeError`). Previously a blank value was ignored. Omit the key to keep
  the default `master`.

### Fixed
- A branch overlay manifest (`index_manifest_branch_*.json`) that is not a JSON object, has no
  `branch` field or has a field of the wrong type is skipped with a warning that names the
  file and the reason, in the indexer, the stale-branch cleanup, `get_index_state` and the
  branch tombstone lookup. The other overlay manifests are still processed.
- When the manifest of a branch overlay is corrupted, the next overlay run deletes the
  points that carry that overlay's label, rebuilds every file of the current diff against
  the base and writes a new manifest only after the delete succeeded. Before, points of
  files that were no longer in the diff stayed in Qdrant. The stale-branch cleanup does
  the same label-only delete when the label is unambiguous, is not an active configured
  overlay and is not a main-branch name, and removes the manifest only after the delete
  succeeded.
- A `main_branch` value with surrounding whitespace is stripped before it is used as
  a label or for overlay comparisons. ` master ` becomes `master`, and a tab or
  newline around `develop` becomes `develop`. A value that is blank after stripping
  is still rejected.
- `get_config` raises `RuntimeError` when the requested project config file cannot be
  loaded (no import spec) or fails while executing. It does not fall back to the base
  `config.py`. A missing project config file was already an error.
- `--clear` aborts when deleting the vector collection fails for a real reason
  (connection error, HTTP 500, assertion failure, a bare HTTP 404 that does not say
  the collection is missing). The local manifest, branch manifests, journals and the
  SQLite file are left in place. A missing collection is success: the local files are
  still removed. When `delete_collection` returns a false value, the local files are
  still removed and the log does not say the collection was deleted.
- A branch overlay that includes a file which cannot be read or hashed does not store
  a success signature. That file's existing points are not deleted. The next run
  retries the overlay.
- The search filter strips `main_branch` from `SOURCE_DIRS` the same way the
  indexer does: surrounding whitespace no longer changes the branch label used
  to filter search results by branch.
- `--clear` aborts when `delete_collection` returns an unknown result (`None`):
  a warning is logged and `RuntimeError` is raised; the local manifest, branch
  manifests, journals and the SQLite file stay in place.
- A missing collection is recognised only from a Qdrant HTTP 404 whose body says
  the collection is missing, or from a gRPC `NOT_FOUND`. A plain exception whose
  text merely mentions a collection is no longer treated as a missing collection.
- A git read or diff error on one overlay no longer aborts the rest of the run:
  that overlay is skipped with a warning, its existing points are not deleted and
  no success signature is stored, so the next run retries it.

## [0.27.0] - 2026-12-09

### Added
- `MCP_ALLOWED_HOSTS` and `MCP_ALLOWED_ORIGINS` (both unset by default) switch on the
  MCP SDK's `Host` / `Origin` check of the HTTP transport for any `MCP_HOST`, including
  `0.0.0.0`, as protection against DNS rebinding (MCP SEP-3609). A wrong `Host` gets
  HTTP 421, a wrong `Origin` HTTP 403. With the settings unset nothing changes, except
  that an HTTP server bound to a non-loopback address now logs one start-up warning.
  See [docs/mcp-server.md](docs/mcp-server.md#host-and-origin-check-http-transport).
- `HCR_DEBUG` set to `1`, `true`, `yes` or `on` (case-insensitive) prints `[DEBUG]`
  lines with tracebacks for failures that the indexer, the MCP server and the
  launcher otherwise swallow. Off by default.

### Fixed
- A manifest file of a removed branch or tag overlay that holds a JSON array, `null` or
  another non-object, or an object whose `branch`, `kind`, `files` or `vector_ids` has
  a shape the cleanup cannot read (for example `"files": null`, `"files": []`,
  `"files": {"a.py": null}`, `"vector_ids": null` or a `branch` that is an array), no
  longer aborts the cleanup of removed overlays. It is skipped with a warning that
  names the file and the reason, and the other overlay manifests are still processed,
  whatever order they are found in.
- Two Qdrant "collection not found" checks in `index_rag.py` (manifest regeneration and
  the refresh run) now use the same matching as the other readers
  (`is_not_found_error`). An error counts as a missing collection when its HTTP status
  is 404 (or it carries no status) and its text contains the word "collection"
  together with one of "not found", "doesn't exist", "does not exist" or "not_found".
  The status line of an HTTP 404 response already contains the reason phrase
  "Not Found", so every 404 whose text also contains "collection" matches, for example
  a 404 "Cannot GET /collections/c". A 404 that does not mention a collection, and a
  response with any other status, is raised instead of being mistaken for a missing
  collection.

### Changed
- `config.py` no longer imports `Path` (it was unused). A private config that does
  `from config import *` and relies on `Path` must import it itself.

### Deprecated
- The per-repository `diff_full_reindex_threshold` key in `git_repo` entries of
  `SOURCE_DIRS` never had any effect: the indexer only reads the global
  `DIFF_FULL_REINDEX_THRESHOLD`, which keeps working. Configs that set the key
  still load and now log a one-time warning. Remove the key.

## [0.26.0] - 2026-12-06

### Added
- Install from PyPI and run with uv: `uvx hybrid-code-rag-mcp setup`. The
  setup wizard picks the embedding backend and writes the config; the
  wrapper also offers `add`, `index` and `serve`. Docs start with a new
  Step 0 that installs uv.
- An in-process ONNX embedding backend (fastembed, `EMBED_BACKEND=onnx`) for
  machines without Docker. TEI stays the default when Docker is available.
- A managed Qdrant binary that the CLI downloads and runs on its own port,
  and refuses to reuse a foreign Qdrant instance.
- An index write lock: overlapping write runs on the same index exit with
  code 75 instead of running concurrently.
- A publish workflow: a `v*` tag builds the sdist and wheel, publishes them to
  PyPI with trusted publishing and attaches them to the GitHub Release.

### Changed
- Provenance now blocks mixing embedding backends in one collection. Vectors
  from ONNX and from TEI are never written together; an ONNX write on a legacy
  (pre-provenance) collection is a hard error, so reindex with `--clear` to
  switch backends.
- Old commands and a classic clone work as before; the new wrapper is
  additive and `EMBED_BACKEND` defaults to the previous behaviour.

### Fixed
- `requirements`: pin `onnxruntime-gpu==1.24.4` (1.24.3 has no wheels).

### Upgrade notes
- No config change and no `--clear` for existing TEI setups.

## [0.25.0] - 2026-11-30

### Fixed
- Kotlin classes and objects that delegate with `by` and then declare a
  body are chunked as members again. tree-sitter-kotlin reports no
  `class_body` and parses that body as the delegate's trailing lambda, so
  the reader emitted the whole type as `class_summary` splits (often over
  20k characters) and no method chunks. A trailing lambda whose statements
  are mostly declarations is now the class body: the summary lists
  signatures, and functions, properties, initializers and nested types are
  their own chunks. Property accessors that the grammar lifts out next to
  the property stay on that property chunk. A trailing lambda of ordinary
  expressions stays part of the delegate. A `companion object` in that
  position is still not a separate chunk. `MAX_CHUNK_CHARS` is unchanged.

### Upgrade notes
- No config change and no `--clear`. The next refresh re-chunks a Kotlin
  file only when change detection marks it modified. A file already stored
  as whole-class summary splits keeps those points until its content
  changes or its manifest entry is removed and the file is indexed again.

## [0.24.0] - 2026-11-16

### Added
- A CPU-only Docker Compose quickstart under `examples/quickstart/`, with a
  bundled sample project, an HTTP MCP server, and a [QUICKSTART.md](QUICKSTART.md)
  walkthrough from `git clone` to the first search. An optional
  `docker-compose.gpu.yml` override switches the embedder to a TEI CUDA
  image with GPU reservation; CPU remains the default. `REPO_PATH`,
  `REPO_URL` and `REPO_REF` select the tree to index from a `.env` file or
  from the shell at start time (no compose edits). `start.sh` (bash) and
  `start.ps1` (PowerShell) wrap the same flags (`--repo`/`-Repo`,
  `--ref`/`-Ref`, `--gpu`/`-Gpu`, `--gpu-device`/`-GpuDevice`) with the
  same defaults. GPU pinning is optional: `--gpu-device`, `-GpuDevice`,
  or `GPU_DEVICE` plus `docker-compose.gpu-device.yml` pin TEI to a host
  GPU; when unset, `CUDA_VISIBLE_DEVICES` is not set and a single-GPU
  machine needs no extra flag. An optional repo-only Python file
  (`--repo-config` / `-RepoConfig` / `REPO_CONFIG`, see
  `examples/quickstart/repo_config.example.py`) can narrow `SOURCE_DIRS`
  and set the MCP tool name and description; infrastructure stays on the
  CPU or GPU profile, and a change to that file rebuilds the index with
  `--clear`. Only the MCP port is published on the host (`MCP_PORT`,
  default 8125); Qdrant and TEI stay on the Compose network. With
  `--gpu` / `-Gpu`, `start.sh` and `start.ps1` pick the TEI CUDA image
  from the selected GPU's `nvidia-smi` compute cap. A from-scratch CPU
  measurement (Windows 11 laptop, 13th Gen Intel Core i9-13980HX, 32 GB RAM, Docker
  Desktop 29.8.1, 2026-11-14) reached MCP ready in 227 s with 2.57 GiB
  peak container RAM; see [QUICKSTART.md](QUICKSTART.md#measured).
- `TEI_MANAGE_DOCKER` (default `True`). Set it to `False` so the indexer
  and the MCP server use an already running TEI server (for example one
  started by Compose) and only wait for `TEI_URL/health`, without creating
  a container of their own.
- An official Django 6.1.3 retrieval benchmark (v2.1) under `bench/django/`:
  40 questions, six variants (`none`, `read_only`, ripgrep, hybrid-code-rag-mcp,
  claude-context, Serena), one repetition. The chart and caveats are in the README; full tables are in
  [bench/django/results/](bench/django/results/); the method is in
  [bench/django/METHOD.md](bench/django/METHOD.md).

### Fixed
- The host Qdrant helper no longer starts containers with `--privileged`.
  Official images do not need it; SELinux hosts still get the `:Z` volume
  suffix.

### Upgrade notes
- No reindex and no config change. The Compose quickstart, the Qdrant helper
  fix and `TEI_MANAGE_DOCKER` are additive. Existing indexes stay valid.
  Set `TEI_MANAGE_DOCKER = False` when an already running TEI (for example
  one started by Compose) should be reused.

## [0.23.0] - 2026-11-16

### Fixed
- Loading the manifest keeps `sql_dialect` on each file. A PostgreSQL source
  was re-embedded on every refresh: the load dropped the dialect, a missing
  dialect means T-SQL, and change detection then marked every `.sql` file
  modified even when the hash and mtime matched. A missing or blank dialect
  still means T-SQL, so existing T-SQL indexes are unchanged.

### Upgrade notes
- No reindex and no config change. The next incremental refresh of a
  PostgreSQL source is a no-op when the files themselves are unchanged.
  `--clear` is not required.

## [0.22.1] - 2026-10-29

### Fixed
- A branch search no longer serves overlay tombstones from a state document
  whose parts a newer publish has already deleted, and a slower read cannot
  replace a newer cached set. Concurrent searches for the same overlay share
  one read of those parts. A failure whose digest did not change still keeps
  the last complete set, or the local manifest when there is none.
- Symbol-lookup candidates follow overlay dedup. With `branch` set, a
  tombstoned path is dropped, and a main-branch chunk is dropped when either
  retrieval leg found the overlay copy of that file. A search with no overlay
  is unchanged.
- Overlay tombstone point ids include `INDEX_STATE_TOMBSTONES_PER_POINT`.
  Two series of the same deleted-file set that differ only in that setting
  no longer share ids, so a publish cannot overwrite parts a live state
  document still references. Each overlay entry records `tombstone_per_point`.
  A document published earlier (no such field, previous ids) stays readable;
  the next publish writes a new series, switches the document and then
  deletes the old parts.

### Upgrade notes
- **Upgrade the MCP server(s) before or together with the indexer.** A publish by
  the new indexer writes overlay tombstone points under new ids (they include
  `INDEX_STATE_TOMBSTONES_PER_POINT`). An MCP server from before this change
  (0.22.0 and older) reading that collection logs `tombstone part ... is missing`
  and, when it has no local manifest (a serving-only server), uses an empty
  tombstone list until the server is upgraded, so a branch search can return
  chunks of files the overlay deleted.
- The reverse is safe: an older indexer with a newer MCP server works, and a
  state document published by an older release is still read and is migrated by
  the next publish. No reindex and no config change needed.

## [0.22.0] - 2026-10-27

### Added
- `UI_CHUNK_CONTEXT` (default `False`): richer Qt Designer `.ui` chunks. Every chunk carries the form class, window title and a parent-directory file name; object chunks also carry the parent widget path (with tab and group titles). The form header lists the form's visible texts, in order and de-duplicated, capped at 1500 characters. Consecutive sibling widgets below 300 characters are merged up to the existing group ceiling, and a container above that ceiling is split into its child widgets. `False` keeps the previous chunk text. Set it to `True` and reindex `.ui` files to apply it.

### Upgrade notes
- No reindex and no config change needed: `UI_CHUNK_CONTEXT` is off by default
  and `.ui` chunks stay byte-identical.
- To enable it, set `UI_CHUNK_CONTEXT = True` in the project config and rebuild
  with `--clear` (the change-detection hash is the raw file bytes, so an
  incremental refresh does not re-chunk unchanged `.ui` files). Search code is
  unchanged, so an index built with it on can also be queried by 0.21.1.

## [0.21.1] - 2026-10-26

### Fixed
- A leading UTF-8 BOM is dropped when a source file is read for chunking,
  so the first declaration keeps its type and name and the marker does not
  appear in chunk text. The change-detection hash is still the raw file
  bytes, so a refresh does not rewrite files whose bytes did not change.
  UTF-16 files still use the single-byte fallback.
- A C or C++ function whose signature is split across preprocessor branches
  (`#if`, `#ifdef`, `#ifndef`, `#elif`, `#else`) is indexed as one function
  chunk that includes every signature branch and the whole body. Conditional
  includes, include guards, and a complete function wrapped in `#ifdef` are
  unchanged.

### Upgrade notes
- No config change. Both fixes apply when a file is chunked again. The
  change-detection hash is the raw file bytes, so an incremental refresh does
  not re-read unchanged files: to get the corrected chunks for existing files,
  rebuild with `--clear` (or touch the affected files). An existing index keeps
  working without a rebuild.

## [0.21.0] - 2026-10-25

### Added
- Validation suites may set `query_pl` and `query_en` so Polish and English share one expected result. `validate_rag.py --lang pl|en` scores that language. `--lang both` scores both against one index and reports the score delta (English minus Polish) plus tests whose result or match position differs. `--strict-lang` (including with `--list`) fails when any test lacks either language or when ids are duplicated. A legacy `query` stays language-neutral. Omitting `--lang` keeps the previous report.
- Validation suites may set optional `query_class` (`semantic`, `exact`, or `mixed`). When any test sets it, the console summary and JSON include per-class score and PASS/PARTIAL/FAIL counts. Unknown values warn and stay unclassified. Suites that omit the field keep the previous report.
- `validate_rag.py --diag-rank N` records, per test, the rank of the first full criteria match within a separate top-N search and the top-3 file paths. The scored search is a different call, so fusion and rerank pools stay the same.
- Config key `VALIDATION_TESTS_FILE` (absolute path) selects the suite when `--tests` is omitted. `--tests` still wins.
- Config key `HF_EMBED_BATCH_SIZE` (default `None`) sets the inner SentenceTransformer forward batch for local (non-TEI) embedders. `None` keeps the llama_index default of 10. It changes padding and speed, not the vectors. TEI is not affected.

### Changed
- **Search tool asks for English queries.** The `query` parameter
  description now tells agents to phrase questions in English even when the
  codebase, tickets or docs use another language, and to paste quotes in
  other languages (error messages, UI labels, log lines) and identifiers
  verbatim inside the English query. The MCP server also sends the same rule
  as server-level `instructions`. No reindex needed; restart the MCP server.
- **Validator and MCP search share one pipeline.** `shared.search.asearch`
  is the retrieval path for the MCP search tool and for `run_query`. The
  validator applies the same main-branch filter, branch over-fetch, sparse
  precompute, symbol lookup and rerank as the tool. `run_query` requires a
  config; omitted `profiles` come from that config
  (`rerank_profiles_for_config`) instead of every registered profile.
  `--alpha` still overrides `HYBRID_ALPHA` for the run. Query-time only,
  no reindex.

### Fixed
- Local embedders on CUDA now load in the dtype that `EMBED_MODEL_KWARGS`
  requests. Some models (NomicBert) ignored `torch_dtype` and stayed fp32.
  CPU loads are unchanged.
- Indexing with a local embedder no longer fails with `Already borrowed`
  when truncation stats and the dense worker use the fast tokenizer at the
  same time. One lock now serialises both. TEI is not affected.

## [0.20.0] - 2026-10-24

### Added
- **Optional cross-encoder rerank stage.** `RERANK_CROSS_ENCODER_MODEL`
  (default `None`) names a fastembed `TextCrossEncoder`. Unset, retrieval
  and reranking are unchanged. Set, the fused pool is
  `max(heuristic fetch, RERANK_CROSS_ENCODER_POOL)` (default pool 32, never
  below the heuristic fetch, so an overview over-fetch stays), each
  candidate including symbol-lookup hits is scored on its leading
  `RERANK_CROSS_ENCODER_DOC_CHARS` characters (default 1000), and the score
  `w * sigmoid(logit) + (1 - w) * fused` (`RERANK_CROSS_ENCODER_WEIGHT`,
  default 0.5) is sorted before the existing heuristic reranker.
  `RERANK_CROSS_ENCODER_DEVICE` is `"cpu"` (default) or `"cuda"`; CUDA falls
  back to CPU with a warning. `RERANK_CROSS_ENCODER_BATCH` defaults to 16.
  Invalid weight, pool, document length, batch or device fails at config
  load. Query-time only, no reindex. The model is read from the local
  Hugging Face / fastembed cache and downloaded on first use. The default
  stays off. Recommended starting point when a repository benefits:
  `jinaai/jina-reranker-v1-turbo-en`, pool 16, weight 0.3, 1000 characters,
  CPU (about 1 s/query). On one very large C repository it raised the
  tuning set from 57.8 to 60.5 and a held-out set from 62.5 to 65.0. On 18
  other validation suites no suite total dropped and 12 improved (up to
  +6.5); with the stage off every suite is identical, test for test. Deeper
  pools (50) scored higher on tuning but did not generalise to the held-out
  set and cost several seconds per query on CPU.
  `validate_rag.py --set RERANK_CROSS_ENCODER_MODEL=...` applies at query
  time. See [Optional cross-encoder stage](docs/reranker.md#optional-cross-encoder-stage).

## [0.19.0] - 2026-10-23

### Added
- **Query-adaptive hybrid alpha.** `HYBRID_ALPHA_MODE = "fixed"` (default) uses
  `HYBRID_ALPHA` for every query, as before. `"adaptive"` classifies each
  query as `identifier`, `mixed` or `natural` with deterministic rules and
  picks `HYBRID_ALPHA_IDENT` (default 0.3), `HYBRID_ALPHA_MIXED` or
  `HYBRID_ALPHA_NL` (`None` means `HYBRID_ALPHA`). Natural-language queries
  therefore keep the configured alpha unless `HYBRID_ALPHA_NL` is set; only
  identifier-like queries shift toward BM25. The choice is orthogonal to
  `HYBRID_FUSION` (`minmax`, `rrf` and `dbsf` all use the chosen number as
  their dense weight). Query-time only, no reindex. An unknown mode or a
  class alpha outside [0, 1] fails at config load. `validate_rag.py --alpha`
  still replaces `HYBRID_ALPHA` for every query in fixed mode; in adaptive
  mode it replaces the base used for mixed and natural defaults.
  `HYBRID_ALPHA_IDENT` is unchanged. Validation JSON gains per-test `alpha`
  and `query_shape` only in adaptive mode. Measured on the public suites
  and the Linux kernel index, the default `HYBRID_ALPHA_IDENT = 0.3` lowered
  identifier-query scores (88.5% -> 84.0%) while semantic questions were
  unchanged, so keep `"fixed"`.
- **Distribution-based score fusion.** `HYBRID_FUSION = "dbsf"` normalises
  each hybrid leg with its mean and population standard deviation,
  `(s - (mu - 3*sigma)) / (6*sigma)` clipped to 0..1, then blends
  `alpha * dense + (1 - alpha) * sparse`. A leg whose scores are all equal,
  or a single hit (`sigma` is 0), normalises to 1. An empty leg contributes
  0 and the other leg is still normalised and weighted, so scores stay in
  0..1. `HYBRID_RRF_K` is ignored. Query-time only, no reindex. The default
  stays `"minmax"`: measured, `"dbsf"` was even overall but lost on
  semantic questions of large repositories.
- **docs/hybrid-fusion.md**: all fusion modes, query-adaptive alpha, the
  query-shape rules and measured results in one document.

### Changed
- The long "Hybrid fusion" section of the README moved to
  [docs/hybrid-fusion.md](docs/hybrid-fusion.md); the README keeps a short
  summary with the recommendation.

## [0.18.0] - 2026-10-23

### Added
- **Configurable hybrid fusion.** `HYBRID_FUSION = "minmax" | "rrf"` chooses how
  the dense and BM25 result lists are combined. `"minmax"` (default) is the
  previous Relative Score Fusion, unchanged. `"rrf"` is weighted Reciprocal
  Rank Fusion, `(k + 1) * (alpha / (k + rank_dense) + (1 - alpha) / (k + rank_sparse))`,
  with `HYBRID_ALPHA` as the dense weight and `HYBRID_RRF_K` (default 60) as k;
  scores stay in 0..1 so the reranker rules are unaffected. Query-time only, no
  reindex. An unknown `HYBRID_FUSION` or a negative / non-numeric `HYBRID_RRF_K`
  fails at config load with a clear error. On the public evaluation suites
  `"rrf"` was not better overall (see [Hybrid fusion](README.md#hybrid-fusion)),
  so the default stays `"minmax"`.

## [0.17.1] - 2026-10-23

### Fixed
- Changing `INDEX_STATE_TOMBSTONES_PER_POINT` while an overlay's tombstones
  stayed the same deleted the tombstone points that publish had just
  written (same digest, so the new parts reuse the old ids), and later runs
  saw the series as unchanged and never wrote it again. A serving-only MCP
  server then had no tombstones for that branch and branch search returned
  main-branch chunks of files deleted on the branch. A publish no longer
  deletes ids the new state document references, and an unchanged series
  with a missing part is written again (this also repairs collections
  affected in 0.17.0 on their next indexer run).
- A publish that stopped half-way (killed, or a Qdrant error before the
  state switch or while deleting the old parts) left tombstone points that
  no state document referenced, for good. After every switch, all
  tombstone points the new document does not reference are now deleted.

## [0.17.0] - 2026-10-23

### Added
- Centralized serving: the indexer publishes a compact index state (indexed
  commits, run info, overlay summaries) into Qdrant collection metadata
  (Qdrant >= 1.16; a reserved point on older servers) after every run and
  overlay update, and overlay tombstones into reserved points. A
  serving-only MCP server needs no manifest file: `get_index_state` and
  `search_rag(branch=...)` read the state and tombstones from Qdrant; the
  local manifest remains the fallback for collections published by older
  releases. Publish time and bytes are logged (`[INDEX STATE] ...`).
  New settings `INDEX_STATE_PUBLISH`, `INDEX_STATE_TOMBSTONES_PER_POINT`,
  `INDEX_STATE_CACHE_S`. See [docs/mcp-server.md](docs/mcp-server.md#centralized-serving).
- `EMBEDDING_MODE = "remote"` with `EMBEDDING_URL`: embeddings from any
  OpenAI-compatible `/v1/embeddings` endpoint; all TEI settings, Docker
  checks and local weight downloads are ignored by the indexer and the MCP
  server. Optional `EMBEDDING_API_KEY` (or the `HCR_EMBEDDING_API_KEY`
  environment variable), `EMBEDDING_API_MODEL`, `EMBEDDING_TIMEOUT`,
  `EMBEDDING_REQUEST_RETRIES` (transient errors are retried). The served
  model is logged from `/v1/models` when available.
- Embedding provenance: model name, `EMBEDDING_QUANT`, dimension, distance,
  prefixes, truncate dimension, sparse model, indexer version and an
  embedding fingerprint are stored per collection. The MCP server verifies
  them at startup and refuses to start on any mismatch
  (`EMBEDDING_FINGERPRINT_MIN_COSINE`, default 0.98); the indexer checks
  before writing. Older collections start with a warning and are backfilled
  by the next run.
- Keyword payload index on `file_path` (`QDRANT_FILE_PATH_INDEX`, default on).
- `QDRANT_DOCKER_IMAGE`: image for new Qdrant containers.
- `tools/mcp_load_test.py`: concurrent-client throughput/latency test for
  the HTTP MCP server.

### Changed
- The cron guards (`refresh_guard.py`, `git_pull_guard.py`) read process
  names first and the command line only of processes that can run a Python
  script (interpreters, `py`/`uv`/`conda`-style launchers, `flock`/`timeout`
  wrappers; unreadable names are always checked). One scan took ~3-6 s on
  a Windows host with ~340 processes, mostly spent on protected processes.
  Detection is unchanged; an interpreter with another name can be added
  with `HCR_GUARD_PROCESS_NAMES` (`*` restores the full scan).
- New Qdrant containers use the pinned image `docker.io/qdrant/qdrant:v1.17.0`
  instead of `latest`. Existing containers are not touched.
- The MCP server runs query embedding, BM25 query encoding, reranking and
  Qdrant state reads in worker threads, so concurrent HTTP clients are no
  longer serialized on the event loop. Results are unchanged.
- `EMBED_BACKEND = "openai"` retries transient HTTP errors and no longer
  starts the TEI container when `USE_TEI` is also set.

### Fixed
- The provenance check no longer reports a false backend mismatch between a
  TEI-built collection and an OpenAI-compatible endpoint serving the same
  model.
- On Windows, reading a manifest at the moment the indexer renames a new
  version into place could fail with a transient `PermissionError`:
  `get_index_state` then reported "No index manifest found" (or left out an
  overlay) and the indexer could fail to load its manifest. Manifest reads
  now retry that error briefly, like the atomic writer already does.

### Upgrade notes
- No reindex and no config change. All new settings are optional and their
  defaults keep the previous behaviour: `EMBEDDING_MODE` defaults to
  `"local"` (`EMBEDDING_URL` is only read with `"remote"`), `EMBEDDING_QUANT`
  to unset, and `MODEL_NAME` keeps its meaning (it is now also recorded in
  the provenance). The first indexer run (refresh) after the upgrade adds the
  state, provenance and the `file_path` index to existing collections; until
  then the MCP server starts with a warning and reads the local manifest.
- `QDRANT_DOCKER_IMAGE` unset means the pinned `docker.io/qdrant/qdrant:v1.17.0`
  for containers created from now on; existing containers keep their image.
- An MCP server whose model/prefix/quantization config differs from the
  indexer's now stops at startup instead of serving degraded results.
- `HCR_GUARD_PROCESS_NAMES` (environment, optional) is only needed when the
  indexer runs under an interpreter with an unusual executable name.
  See [docs/indexing.md](docs/indexing.md#upgrading-centralized-serving-and-remote-embeddings-0170).

## [0.16.0] - 2026-10-22

### Added
- Rust reader for `.rs` files (tree-sitter `rust` grammar from the existing
  `tree-sitter-language-pack` dependency). Chunks follow the Go/C#/PHP
  layout: structs, enums and unions as class summaries listing the methods of
  every `impl` in the same file, traits, impl blocks, functions and methods,
  `new` constructors, `const` / `static` / `type` items, `macro_rules!`,
  item-level macro calls and runs of them, `extern` blocks, inline modules
  with a module summary, doc comments, attributes and `cfg` metadata.
  `object_name` and `symbols` feed the symbol lookup and follow
  `SYMBOLS_PER_SPLIT_PART` / `SYMBOLS_MAX_PER_CHUNK`. A `rust` rerank profile
  adds `Name.rs` targets, test and `-sys` binding paths and declaration names.
  See [docs/rust-chunking.md](docs/rust-chunking.md).

### Fixed
- Cron guards: `refresh_guard.py` started the indexer while an earlier
  tick's `git_pull_guard.py` was still running (a slow fetch can outlast the
  cron period; the next tick's pull guard skips with exit code 0, so its
  refresh guard runs). That pull guard then pulled under the running
  indexer. `refresh_guard.py` now skips while a pull guard for the config
  runs, and on the 3rd consecutive sighting of the same pull guard kills its
  process tree and goes on.
- `git_pull_guard.py` checks for a running indexer again right before it
  stashes and pulls the working branch, and skips the pull if one started
  during the fetches.

### Upgrade notes
- No reindex. `.rs` files are indexed only when a `SOURCE_DIRS` entry lists
  `.rs`; configs without it behave as before.
- Cron guards: no reindex and no config change needed. `refresh_guard_state.json` can
  contain a `pull_guard` entry. If the two guards run as separate jobs that
  overlap (not chained with `&&`), a tick whose pull is still running skips
  its refresh.

## [0.15.0] - 2026-10-22

### Fixed
- Cron guards: `git_pull_guard.py` no longer finds its own process or its
  cron shell in the process scan. Before, every hourly run skipped the pull
  and the third one killed its own shell, so `refresh_guard.py` never ran.
  Both guards now ignore the calling process and its ancestors.
- Cron guards: the skip counter is tied to the process it counts (pid and
  start time). A run that was not seen before starts at 1, so a fresh run
  (for example a manual full reindex) is no longer killed after one
  sighting.
- Cron guards: a kill stops the whole process tree (shell wrapper or venv
  launcher plus the Python process), and `refresh_guard.py` does not start a
  second indexer if one for the config is still running after the kill.
- `refresh_guard.py` holds a lock file (`refresh_guard_state.json.lock`)
  from its scan until the new indexer has started, so two overlapping
  invocations cannot both start one.
- Manifest saves with the default `MANIFEST_SAVE_INTERVAL_S = 0` are atomic:
  the indented JSON is written to a temp file and renamed into place (with
  retries on Windows), like the interval mode. A kill during a save no longer
  leaves a truncated manifest that stops every later refresh. The file
  content is byte-identical to before. Temp files left by a killed writer
  are removed on the next save.
- Refresh: when deleting the old points of a modified file fails, the file
  is skipped and keeps its old manifest entry. Before, its new chunks were
  upserted anyway and old chunks beyond the new chunk count stayed in Qdrant
  for good.
- Refresh: a run killed between a Qdrant change and the manifest save no
  longer leaves orphan or missing points. Before each delete or upsert the
  change is appended to `<manifest>.pending.jsonl`; the next run deletes the
  points of every file the journal and the manifest disagree on and
  re-indexes it. The journal is removed after a run that ends in sync, and
  also kept for files whose delete or upsert failed. `--clear` removes it.
- Refresh: a file that changes between the scan and the read is stored with
  an empty hash, so the next refresh re-indexes it. Before, the manifest kept
  the hash from the scan while Qdrant held the newer content, and a later
  revert to the scanned content was never re-indexed.
- Branch and tag overlays: the overlay signature (which lets the next run
  skip an overlay whose refs did not move) is stored only when every delete
  and upsert of the run succeeded. Before, a run with Qdrant unreachable or
  failing stamped it anyway and the overlay stayed incomplete until the
  branch moved.
- `perform_refresh_qdrant` returns `True` when the run reached Qdrant and
  every delete and upsert succeeded, `False` otherwise.
- Cron guards: the process scan only matches the interpreter process
  (script and `--config <name>` as separate arguments, exact config name).
  The cron shell of an earlier tick (`sh -c "... git_pull_guard.py --config X
  && ... refresh_guard.py ..."`), which stays alive while its refresh guard
  waits for the indexer, no longer counts as a running pull guard. Before,
  later ticks skipped the pull twice and then killed that shell's whole
  tree, the running indexer included. A config whose name contains another
  config's name (`c1` and `c10`) no longer matches the other's processes.
- `git_pull_guard.py` does not fetch or pull while `index_rag.py` for the
  same config is running (for example the previous tick's refresh outlasting
  the cron period), so the working tree no longer changes under a running
  indexer. It logs the skip and exits 0; a later tick pulls.
- Main-branch deletes (modified and deleted files, and the recovery of an
  interrupted run) remove only main-branch points of a path. Before, they
  also removed the branch and tag overlay points of the same path; the
  overlay then looked up to date and the file was missing from searches on
  that branch until its ref moved.
- A removed branch or tag overlay is deleted by its `branch` label, which
  also catches points its manifest never recorded (ids only when the label
  is also a configured main branch). When that delete fails its manifest is
  kept and the next run retries.
- When the recovery of an interrupted run cannot delete the old points
  (Qdrant down or failing), the run stops with exit code 3 and keeps the
  journal. Before, it went on and re-added the files without deleting their
  old points, which could leave a stale chunk behind for good.

### Upgrade notes
- No reindex and no config change needed.
- A `pending.jsonl` file can appear next to `index_manifest.json` (and next to
  overlay manifests) while a run is in progress or after a run that did not
  finish; the next run uses and removes it. Do not delete it by hand.
- Overlay points that an earlier main refresh deleted come back when the
  overlay's ref moves. To restore them now, delete that overlay's
  `index_manifest_branch_*.json` and run a refresh.
- The indexer exits with code 3 when it cannot repair an interrupted run;
  `refresh_guard.py` passes that code on.

## [0.14.0] - 2026-10-22

### Added
- `SYMBOLS_PER_SPLIT_PART` (default `False`): when a long chunk is split into
  parts, each part keeps only the names from the chunk's `symbols` list that
  appear in its own text (a macro alias such as `sys_read` is kept where
  `read` appears). By default every part still inherits the full list, as
  before. On generated headers with thousands of `#define` lines per group the
  inherited lists multiplied the payload (gigabytes on a large C tree), made
  some Qdrant upserts take minutes and let the symbol lookup match every part
  of the group. Applies to the C/C++ reader and to the shared split path of
  the structured readers.
- `SYMBOLS_MAX_PER_CHUNK` (default `0` = no limit): upper bound on the
  `symbols` list of any chunk. A longer list keeps its first N names and the
  chunk gets `symbols_truncated: true`.
- `LOG_REFRESH_CHANGES_MAX` (default `0` = list all): caps the paths listed
  per action (add / modify / delete) in the change summary at the start of an
  index run, followed by a count of the rest. `--verbose` always lists all.

### Changed
- The source scan walks each source directory once (instead of once per
  extension) and skips excluded directories instead of listing and rejecting
  every file under them. Same files in the same order as before; on a tree of
  about 64,000 C files the walk and exclude checks went from about 32 s to a
  few seconds.

### Fixed
- A full or incremental index run scanned and hashed all source files twice
  before the first embedding request. The states from the first scan are now
  reused (about 70 s saved on a 64,000-file tree).

### Upgrade notes
- No reindex and no config change needed with the defaults.
- **Reindex required for C/C++ sources** when you enable
  `SYMBOLS_PER_SPLIT_PART` or set `SYMBOLS_MAX_PER_CHUNK`: existing points keep
  their old `symbols` payload until they are re-embedded
  (`--clear --yes`, or touch the affected files).

## [0.13.0] - 2026-10-21

### Added
- `MANIFEST_SAVE_INTERVAL_S` (default `0`): throttle for manifest saves
  during indexing. `0` keeps the previous behaviour (save after every batch
  of processed files, on the main thread). A positive value saves at most
  every N seconds on a single background thread from a shallow snapshot, as
  compact JSON written to a temp file and renamed into place; the end of a
  run and a failed run (exception or Ctrl+C) always save synchronously.
  Applies to main-branch, refresh and branch/tag overlay runs. On large
  indexes the per-batch full rewrite dominated the indexer's main thread and
  left the GPU idle.
- Every manifest save logs its size and duration (`[MANIFEST] ...`), and each
  indexing run logs a save summary.

### Upgrade notes
- No reindex and no config change needed. Existing manifests load
  unchanged; compact manifests written with a positive interval load in
  older versions too.

## [0.12.0] - 2026-10-20

### Added
- `INDEX_PARSE_WORKERS` (default `1`): opt-in parallel parsing/chunking in
  the indexer. `1` keeps the sequential parse-ahead path; set e.g. `4` or `8`
  to use a thread pool. Results stay in file order, so chunks and point IDs
  match the sequential path. On embedding-bound runs it gave no speedup: a
  full index of a ~64k-file C repository took about the same wall time with
  8 workers as with 1 (8 workers were ~5% slower), because the GPU embedding
  stage, not parsing, sets the pace. Leave it at `1` unless parsing is your
  bottleneck.
- `RESPECT_GITIGNORE` (default `True`): for `git_repo` sources the indexer
  skips files ignored by git (`.gitignore`, nested ignore files,
  `.git/info/exclude`, and the global excludes file) by asking
  `git check-ignore`. Tracked files always stay. Non-git sources are
  unchanged.
- `QDRANT_DELETE_CHUNK_SIZE` (default `500`): refresh deletes batch
  `file_path` values into one `MatchAny` filter call per chunk instead of
  one delete per file.
- Tests for the gitignore filter, batched deletes and `INDEX_PARSE_WORKERS`
  (fake Qdrant and embedding; no GPU or running services needed).

### Changed
- **Migration (`RESPECT_GITIGNORE`):** the first refresh after upgrading
  removes vectors for gitignored paths from existing indexes (they are no
  longer in the scanned file set, so refresh treats them as deletes). Set
  `RESPECT_GITIGNORE = False` in the project config to keep the previous
  behaviour (only the explicit per-source `exclude` list applies).

### Fixed
- Refresh no longer drops a manifest entry when the Qdrant delete for that
  file (or delete chunk) fails, so the manifest stays aligned with the
  collection.

### Upgrade notes
- **No reindex required.** With the new default `RESPECT_GITIGNORE = True`,
  the first refresh after upgrading deletes vectors (and manifest entries)
  for paths of `git_repo` sources that git ignores; tracked files stay. Set
  `RESPECT_GITIGNORE = False` in the project config to keep indexing them.
  `QDRANT_DELETE_CHUNK_SIZE` and `INDEX_PARSE_WORKERS` need no action.

## [0.11.0] - 2026-10-19

### Added
- C/C++ rerank profile: for behaviour queries ("handle a page fault for a
  VMA", "how is a socket buffer freed") struct / class summaries yield to
  function bodies when a body of the same language is in the candidate pool
  (`summary_yield` 0.15, scaled by the new `RERANK_BODY_PREFERENCE`, default
  `1.0`, `0` = off). Not applied when the query asks about a structure, type,
  field, macro, flag or declaration, or names an identifier the summary
  declares or mentions (a field such as `max_open_files`). Other languages
  are not affected.
- Rerank profiles can add identifier shapes for queries
  (`query_identifier_patterns`). The C/C++ profile recognises reserved names
  with a leading double underscore (`__alloc_pages_slowpath`, `__schedule`),
  so the declared-name rules and the exact symbol lookup see them. Dunder
  names such as `__init__` are not matched, and projects without C/C++
  sources are unchanged.

### Changed
- Docs: `DEPRIORITIZED_PATHS` set per project for source trees that are
  rarely the answer, for example `*/arch/<arch>/*` for every architecture in
  a Linux kernel checkout, so generic code ranks before architecture-specific
  copies. A query that names the architecture (`x86`, `arm64`) is exempt.

### Fixed
- C/C++ reader: a function whose body the grammar could not close (for
  example an unknown macro inside a `switch`) swallowed every following
  definition of the file into split parts named after the first function.
  The body is now cut at the next `}` in column 0 and the rest of the file is
  parsed again, so each following function gets its own chunk and name.
- C/C++ reader: functions defined through a one-argument macro
  (`SYSCALL_DEFINE0(getpid)`, `DEFINE_IDTENTRY(exc_name)`) are named after the
  argument instead of having no name; `SYSCALL_DEFINEn` / `COMPAT_SYSCALL_DEFINEn`
  functions also list `sys_<name>` / `compat_sys_<name>` in `symbols`.
- C/C++ reader: attribute-like macros between the return type and the name
  (`asmlinkage __visible void __softirq_entry f(void)`, `static void noinline
  __cold f(void)`) no longer cut the header off the body or lose the name
  (used only when the plain parse has errors), and functions returning a
  function pointer are named.

### Upgrade notes
- **Reindex required for C/C++ projects** to get the reader fixes:
  `python src/index_rag.py --config <name> --clear --yes`. Without a reindex
  only changed files get the new chunks. Projects without C/C++ files need no
  reindex. The ranking changes are query-time only; set
  `RERANK_BODY_PREFERENCE = 0` to restore the previous C/C++ ranking.

## [0.10.0] - 2026-10-18

### Added
- Version numbers: a single version source (`src/shared/version.py`), a
  `--version` flag for the indexer and the MCP server, and the version in the
  start-up log of both.
- `index_manifest.json` records `indexer_version` (updated on every run) and
  `first_indexer_version` (kept from the first versioned run; after `--clear`
  it is the version that built the index). `get_index_state` shows the index
  version next to the running server version.

### Fixed
- A repository removed from `SOURCE_DIRS` kept its entry in the manifest
  `repo_commits` and kept showing up in `get_index_state`. Entries of
  repositories that are no longer configured are now dropped on the next run.

### Upgrade notes
- No reindex. Manifests without the version fields load and refresh normally;
  the next indexer run adds them.

## [0.9.1] - 2026-10-18

### Changed
- The exact symbol lookup reuses the query embedding and runs concurrently
  with the hybrid search, which removes most of its added latency. Results are
  unchanged.

### Upgrade notes
- No reindex, no config change.

## [0.9.0] - 2026-10-18

### Added
- **Exact symbol lookup.** When a query names a code identifier (`snake_case`,
  `camelCase`, `Owner::member`, `struct foo`, `foo()`), chunks that declare that
  name are added to the reranker candidates. Settings: `SYMBOL_LOOKUP_K = 4`
  (0 = off), `SYMBOL_LOOKUP_FIELDS = ["object_name", "symbols"]`,
  `SYMBOL_LOOKUP_SCORE = "top"`.
- **Deeper hybrid fusion.** `HYBRID_PREFETCH_K = 100`: the dense and sparse
  legs each fetch 100 candidates before fusion, so chunks that rank moderately
  in both legs can still reach the reranker.
- **Pool-level rerank rules** ([docs/reranker.md](docs/reranker.md#pool-level-rules)),
  on by default: mention penalty from the language profile
  (`RERANK_PROFILE_MENTION = True`), enum/flag intent (`RERANK_TYPE_INTENT = True`),
  at most 2 results per file for "A and B" queries (`RERANK_FILE_CAP = 2`),
  demotion of `tests/` and `tools/` paths (`DEPRIORITIZED_PATHS`,
  `DEPRIORITIZED_PATH_PENALTY = 0.10`) and prototypes yielding to definitions
  (`RERANK_PROTOTYPE_YIELD = 0.3`).
- C/C++ reader: leading comments and kernel-doc/Doxygen blocks join the
  declaration below them; functions defined through macros become function
  chunks; file-scope initialized tables become their own chunks (large ones are
  cut, not split); annotation macros no longer break parsing; `.h` files fall
  back to the C grammar when it parses better; large parse-error regions are
  recovered; grouped chunks record every defined name in a `symbols` payload.
- `QDRANT_TIMEOUT = 60` (seconds): Qdrant client timeout.
- `QDRANT_UPSERT_MAX_BYTES` (16 MiB): upsert requests are capped by size; a
  rejected or timed-out batch is halved and retried.
- Validation: `--set KEY=VALUE` overrides, a doc-hint metric and per-query
  latency in the JSON output.

### Changed
- TEI defaults: URL `http://127.0.0.1:{TEI_DOCKER_PORT}` instead of `localhost`,
  `TEI_CONCURRENT_REQUESTS = 16` (was 64); transient TEI errors are retried
  with backoff.
- Qdrant containers created by the tool start with telemetry disabled.
- Validation no longer gives partial credit for a `node_type` match alone when
  a test sets a `file_pattern`. Suites that relied on it score lower.

### Upgrade notes
- Retrieval and rerank changes are query-time only: **no reindex**. The symbol
  lookup works on any index via `object_name`; `symbols` is only filled by the
  new C/C++ reader. Keyword payload indexes for both fields are created for new
  collections only; existing collections work without them.
- **Reindex required** for indexes that contain C/C++ files, to get the new
  C/C++ chunks (otherwise only changed files get them).
- Restore the previous ranking with:
  ```python
  HYBRID_PREFETCH_K = None
  SYMBOL_LOOKUP_K = 0
  RERANK_PROFILE_MENTION = False
  RERANK_TYPE_INTENT = False
  RERANK_FILE_CAP = 0
  DEPRIORITIZED_PATHS = []
  RERANK_PROTOTYPE_YIELD = 0.0
  ```
- To apply the telemetry setting, recreate an older Qdrant container on the
  same storage.

## [0.8.0] - 2026-10-17

### Added
- Readers for **C#** (`.cs`), **Go** (`.go`) and **PHP** (`.php`; Blade and
  `.phtml` templates are indexed as text). More C++, JS/TS, Python and script
  extensions are routed to their readers; `.tsx` uses the TSX grammar.
- **Reranker profiles:** a generic, language-neutral core plus per-reader
  profiles, and query-intent rules for identifiers, tests, bindings and
  declarations ([docs/reranker.md](docs/reranker.md)).
- **Tag overlays:** a moving git tag (for example `current_release`) can be
  indexed as an overlay holding only the files that differ from the main tip.
  Configure it under `overlays` with `kind: "tag"` and
  `diff: "against_main_tip"`; search it with `branch="<tag name>"`
  ([docs/git-overlays.md](docs/git-overlays.md)). `git_pull_guard.py`
  force-updates configured tags from `origin`.
- Unchanged overlays are skipped without reading files; log lines are prefixed
  `[BRANCH]` or `[TAG]`.

### Changed
- Python reader rewritten on the Java/Kotlin conventions (class summaries,
  methods, fields, import groups).
- JS/TS: a JSDoc or `//` block directly above a declaration is now part of that
  declaration's chunk instead of a separate comment chunk.
- Per-line `//` comments are merged into one comment block (C#, Go, PHP).
- Overlay `kind` defaults to `"branch"`; the legacy `branches` list keeps
  working unchanged.

### Fixed
- Kotlin: functions and classes whose `where` clause starts on a new line kept
  losing the clause, their body and their class context.
- `git_pull_guard.py` reported failed fetches and fast-forwards as successful.

### Upgrade notes
- New readers: add the extensions to `SOURCE_DIRS` and run the indexer.
- **Reindex required** for indexes that contain Python, JS/TS or Kotlin
  files, to get the new chunks.
- Reranker changes are query-time only: no reindex; re-run your validation
  suites.
- Existing branch overlays need no change and no rebuild; old overlay manifests
  get one full compare on the next run.

## [0.7.0] - 2026-10-14

### Added
- **Kotlin** reader (`.kt`, `.kts`) with the same chunk headers as Java
  ([docs/kotlin-chunking.md](docs/kotlin-chunking.md)).

### Changed
- Nested Java and Kotlin classes show the outer-class chain
  (`Outer > Inner`) in the `// Class:` header.

### Upgrade notes
- **Reindex required** for indexes that contain Java files, to get the new
  nested-class headers.

## [0.6.0] - 2026-10-11

### Added
- **OpenAI-compatible embedding backend** for any `/v1/embeddings` server such
  as llama.cpp `llama-server`: `EMBED_BACKEND = "openai"` with `USE_TEI = False`,
  `OPENAI_EMBED_URL` (default `http://localhost:8092`), `OPENAI_EMBED_MODEL`
  (defaults to `MODEL_NAME`), `OPENAI_EMBED_MAX_TOKENS = 4000` (longer inputs are
  truncated server-side) and optional `OPENAI_EMBED_ENDPOINTS` to spread requests
  over several servers ([docs/installation.md](docs/installation.md)).
- PyTorch backend: query/text prefixes, `EMBED_CONFIG_KWARGS` and
  `EMBED_TRUNCATE_DIM` (Matryoshka dimension), enough for EmbeddingGemma-style
  models.
- **Pipelined embedding** (opt-in): `EMBED_PIPELINE_DEPTH = 0` by default; e.g.
  `6` overlaps dense embedding with sparse embedding, upserts and parsing, which
  helps TEI on a GPU (little gain on CPU).
- `EMBED_PARSE_QUEUE_SIZE = 400` (was fixed at 2) and a configurable
  `QDRANT_UPSERT_BATCH_SIZE = 500`.
- VRAM tuning guide ([docs/vram-tuning.md](docs/vram-tuning.md)).

### Changed
- `--clear` also deletes overlay manifests, so overlays are rebuilt after a
  clear.

### Upgrade notes
- No reindex: the pipelined and sequential paths produce identical points.
  Switching to a different embedding model always requires a reindex.
- Exact previous behaviour: `EMBED_PIPELINE_DEPTH = 0`,
  `EMBED_PARSE_QUEUE_SIZE = 2`.

## [0.5.0] - 2026-10-08

### Added
- **C/C++** reader (`.c`, `.cpp`, `.h`) with class summaries and one chunk per
  function, and a Qt `.ui` form reader.
- Per-path `sql_dialect`: `tsql` (default) or `postgresql`.
- Validation suites can be loaded from an external YAML file (`--tests`).

### Upgrade notes
- No reindex: omitting `sql_dialect` keeps T-SQL chunking. Changing the dialect
  reindexes only the `.sql` files on that path.

## [0.4.1] - 2026-10-01

### Changed
- The project is relicensed under the **Apache License 2.0**, including
  versions previously released under AGPLv3. The unused AGPL `pymupdf`
  dependency was removed.

### Upgrade notes
- No code changes affecting indexing or search.

## [0.4.0] - 2026-08-09

### Added
- `get_index_state` MCP tool: last index time, indexed commits, overlays, point
  count and whether `HEAD` still matches the index (reads manifests only).
- Portable launcher for the self-index MCP server.

## [0.3.0] - 2026-06-06

### Added
- **Groovy** reader (`.groovy`).

## [0.2.1] - 2026-04-12

### Fixed
- TEI container creation on CUDA 12.4 and older drivers.
- `git_pull_guard.py` fast-forwards all configured branches, not only the one
  checked out.
- Default TEI embedding timeout raised to 600 s.
- Renamed and copied files in branch overlays no longer cause repeated
  warnings.
- The git-diff fast path of incremental refresh missed uncommitted edits in
  the working copy.

### Changed
- Dependencies are pinned.

## [0.2.0] - 2026-03-26

### Added
- **Git branch overlays:** index feature branches as small overlays on top of
  the main branch and search them with the MCP `branch` argument; repo groups
  with configured branches (`type: "git_repo"` in `SOURCE_DIRS`).
- **TEI** (Text Embeddings Inference) as the default embedding backend
  (`USE_TEI = True`), also on CPU; multi-GPU support (best GPU picked by free
  VRAM).
- Faster indexing: cross-file chunk pooling, concurrent TEI requests, a
  parse-ahead thread and deferred HNSW building during bulk ingest.
- Git-diff fast path for incremental refresh and `--dry-run` mode.
- Readers for **Java**, **JavaScript/TypeScript**, Hibernate `.hbm.xml` and
  JasperReports `.jrxml`.
- Cron helpers: `refresh_guard.py`, `git_pull_guard.py`, `git_pull_all.py`.
- Retrieval validation framework with per-config YAML suites.
- `QDRANT_DELETE_TIMEOUT`.

### Changed
- `QDRANT_MODE = "local"` / `"remote"` replaces `QDRANT_USE_DOCKER`.
- Project layout: sources in `src/`, configs in `project-configs/`,
  requirements in `requirements/`.
- Chunking strategy overhauled; manifests are portable across operating
  systems (CRLF-insensitive hashes, platform-independent keys).

### Upgrade notes
- **Reindex required** for indexes built with 0.1.0 (new chunking).
- **Config change required:** replace `QDRANT_USE_DOCKER` with `QDRANT_MODE`,
  move project configs to `project-configs/` and use the `type: "git_repo"` /
  `source_set` entry format in `SOURCE_DIRS`.

## [0.1.0] - 2026-03-08

### Added
- First version (development since 2026-02-28): local RAG indexer and MCP server (stdio and HTTP) for
  Delphi/Pascal, DFM forms, SQL (including T-SQL procedures) and FastReport.
- Qdrant backend with hybrid dense + sparse (BM25-style) search, incremental
  refresh driven by a manifest, path mapping and path excludes.

[Unreleased]: https://github.com/jakubstuglik/hybrid-code-rag-mcp/compare/v0.28.1...HEAD
[0.28.1]: https://github.com/jakubstuglik/hybrid-code-rag-mcp/compare/v0.28.0...v0.28.1
[0.28.0]: https://github.com/jakubstuglik/hybrid-code-rag-mcp/compare/v0.27.0...v0.28.0
[0.27.0]: https://github.com/jakubstuglik/hybrid-code-rag-mcp/compare/v0.26.0...v0.27.0
[0.26.0]: https://github.com/jakubstuglik/hybrid-code-rag-mcp/compare/v0.25.0...v0.26.0
[0.25.0]: https://github.com/jakubstuglik/hybrid-code-rag-mcp/compare/v0.24.0...v0.25.0
[0.24.0]: https://github.com/jakubstuglik/hybrid-code-rag-mcp/compare/v0.23.0...v0.24.0
[0.23.0]: https://github.com/jakubstuglik/hybrid-code-rag-mcp/compare/v0.22.1...v0.23.0
[0.22.1]: https://github.com/jakubstuglik/hybrid-code-rag-mcp/compare/v0.22.0...v0.22.1
[0.22.0]: https://github.com/jakubstuglik/hybrid-code-rag-mcp/compare/v0.21.1...v0.22.0
[0.21.1]: https://github.com/jakubstuglik/hybrid-code-rag-mcp/compare/v0.21.0...v0.21.1
[0.21.0]: https://github.com/jakubstuglik/hybrid-code-rag-mcp/compare/v0.20.0...v0.21.0
[0.20.0]: https://github.com/jakubstuglik/hybrid-code-rag-mcp/compare/v0.19.0...v0.20.0
[0.19.0]: https://github.com/jakubstuglik/hybrid-code-rag-mcp/compare/v0.18.0...v0.19.0
[0.18.0]: https://github.com/jakubstuglik/hybrid-code-rag-mcp/compare/v0.17.1...v0.18.0
[0.17.1]: https://github.com/jakubstuglik/hybrid-code-rag-mcp/compare/v0.17.0...v0.17.1
[0.17.0]: https://github.com/jakubstuglik/hybrid-code-rag-mcp/compare/v0.16.0...v0.17.0
[0.16.0]: https://github.com/jakubstuglik/hybrid-code-rag-mcp/compare/v0.15.0...v0.16.0
[0.15.0]: https://github.com/jakubstuglik/hybrid-code-rag-mcp/compare/v0.14.0...v0.15.0
[0.14.0]: https://github.com/jakubstuglik/hybrid-code-rag-mcp/compare/v0.13.0...v0.14.0
[0.13.0]: https://github.com/jakubstuglik/hybrid-code-rag-mcp/compare/v0.12.0...v0.13.0
[0.12.0]: https://github.com/jakubstuglik/hybrid-code-rag-mcp/compare/v0.11.0...v0.12.0
[0.11.0]: https://github.com/jakubstuglik/hybrid-code-rag-mcp/compare/v0.10.0...v0.11.0
[0.10.0]: https://github.com/jakubstuglik/hybrid-code-rag-mcp/compare/v0.9.1...v0.10.0
[0.9.1]: https://github.com/jakubstuglik/hybrid-code-rag-mcp/compare/v0.9.0...v0.9.1
[0.9.0]: https://github.com/jakubstuglik/hybrid-code-rag-mcp/compare/v0.8.0...v0.9.0
[0.8.0]: https://github.com/jakubstuglik/hybrid-code-rag-mcp/compare/v0.7.0...v0.8.0
[0.7.0]: https://github.com/jakubstuglik/hybrid-code-rag-mcp/compare/v0.6.0...v0.7.0
[0.6.0]: https://github.com/jakubstuglik/hybrid-code-rag-mcp/compare/v0.5.0...v0.6.0
[0.5.0]: https://github.com/jakubstuglik/hybrid-code-rag-mcp/compare/v0.4.1...v0.5.0
[0.4.1]: https://github.com/jakubstuglik/hybrid-code-rag-mcp/compare/v0.4.0...v0.4.1
[0.4.0]: https://github.com/jakubstuglik/hybrid-code-rag-mcp/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/jakubstuglik/hybrid-code-rag-mcp/compare/v0.2.1...v0.3.0
[0.2.1]: https://github.com/jakubstuglik/hybrid-code-rag-mcp/compare/v0.2.0...v0.2.1
[0.2.0]: https://github.com/jakubstuglik/hybrid-code-rag-mcp/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/jakubstuglik/hybrid-code-rag-mcp/releases/tag/v0.1.0
