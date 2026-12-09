# rag_mcp.py
"""MCP server for RAG search. Tool name, description, and server name
are driven by config values (MCP_TOOL_NAME, MCP_TOOL_DESCRIPTION,
MCP_SERVER_NAME, MCP_HOST, MCP_PORT, MCP_ALLOWED_HOSTS, MCP_ALLOWED_ORIGINS)."""

import os
import sys
import argparse
import asyncio
import logging
import time
from pathlib import Path
from typing import Annotated

# Ensure the project root (for `import config`) and src/ (for `import shared`,
# `import config_loader`, etc.) are on sys.path when this script is invoked
# directly as `python src/rag_mcp.py` from the project root.
_here = os.path.dirname(os.path.abspath(__file__))
_root = os.path.dirname(_here)
for _p in (_root, _here):
    if _p not in sys.path:
        sys.path.insert(0, _p)


import config_loader  # noqa: E402  # sys.path is set up above
from shared.log import configure as log_configure, log, log_error, log_warn, log_debug  # noqa: E402  # sys.path is set up above
from shared.qdrant_client import get_qdrant_client  # noqa: E402  # sys.path is set up above
from shared.docker_utils import ensure_qdrant_running, ensure_tei_running  # noqa: E402  # sys.path is set up above
from shared.index_meta import ProvenanceMismatchError  # noqa: E402  # sys.path is set up above

# Shown to MCP clients as the ``query`` parameter description of the search
# tool. Embeddings and the reranker work best in English, whatever language
# the indexed code and docs use; quotes and identifiers must stay verbatim.
QUERY_PARAMETER_DESCRIPTION = (
    "Search query, written in English. Phrase the question or description in "
    "English even when the codebase, tickets or docs use another language: the "
    "index and reranker work best with English queries. Paste any quoted text "
    "in other languages (error messages, UI labels, log lines) and any "
    "identifiers (class, method, procedure, table, config key names) verbatim, "
    "inside the English query. Examples: 'where is the PrepareDataSet result "
    "validated', 'which code shows the message \"Accès refusé à l'opération\"', "
    "'how does the sync-interval setting affect retry behaviour', "
    "'What is OrderService?'. Prefer concrete symbols when known."
)

# Server-level MCP instructions (sent to clients on initialize).
SERVER_INSTRUCTIONS = (
    "Write search queries in English; paste quotes in other languages and "
    "identifiers verbatim."
)


# Bind addresses for which FastMCP (mcp 1.26) switches DNS rebinding protection
# on by itself. Any other address, 0.0.0.0 included, is unchecked unless
# MCP_ALLOWED_HOSTS is set.
SDK_PROTECTED_BIND_HOSTS = ("127.0.0.1", "localhost", "::1")


def _config_str_list(config, name: str) -> list[str]:
    """Read an optional list-of-strings setting; unset, ``[]`` and blanks give ``[]``.

    A bare string counts as one entry (not as a list of characters). Anything
    that is not a string or a list/tuple/set of strings is a config error:
    ignoring a malformed allowlist would silently leave the server unchecked.
    """
    value = getattr(config, name, None)
    if value is None:
        return []
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple, set, frozenset)):
        raise ValueError(f"{name} must be a list of strings, got {type(value).__name__}")
    items: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise ValueError(f"{name} must contain only strings, got {item!r}")
        if item.strip():
            items.append(item.strip())
    return items


def build_transport_security(config):
    """``TransportSecuritySettings`` for FastMCP, or ``None`` when no allowlist is set.

    ``MCP_ALLOWED_HOSTS`` (list of Host header values) turns the SDK's Host and
    Origin check on for any bind address. ``MCP_ALLOWED_ORIGINS`` lists the
    allowed Origin header values. ``None`` leaves the SDK default: the check
    is on for 127.0.0.1 / localhost / ::1 and off for every other address.
    """
    hosts = _config_str_list(config, "MCP_ALLOWED_HOSTS")
    if not hosts:
        return None
    origins = _config_str_list(config, "MCP_ALLOWED_ORIGINS")
    from mcp.server.transport_security import TransportSecuritySettings

    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=hosts,
        allowed_origins=origins,
    )


def transport_security_warnings(config, host: str, transport: str, security) -> list[str]:
    """Startup warnings about a Host/Origin check that is not in effect.

    Only the HTTP transport has Host and Origin headers; stdio gets none.
    """
    if transport != "streamable-http":
        return []
    messages: list[str] = []
    if security is None:
        if _config_str_list(config, "MCP_ALLOWED_ORIGINS"):
            messages.append(
                "[MCP] MCP_ALLOWED_ORIGINS is ignored because MCP_ALLOWED_HOSTS is not set."
            )
        if host not in SDK_PROTECTED_BIND_HOSTS:
            messages.append(
                f"[MCP] The HTTP transport listens on {host} and MCP_ALLOWED_HOSTS is not "
                "set, so the Host and Origin headers are not checked (no protection against "
                "DNS rebinding). Set MCP_ALLOWED_HOSTS (for example "
                '["localhost:*", "127.0.0.1:*"]) or bind MCP_HOST to 127.0.0.1. '
                "See docs/mcp-server.md."
            )
    return messages


def _fatal_provenance(config, exc: Exception, *, hard: bool = False) -> None:
    """Log the mismatch and stop the process (``hard``: from a request task)."""
    log_error(
        "[MCP] FATAL: embedding provenance mismatch for collection "
        f"'{getattr(config, 'COLLECTION_NAME', '?')}':\n{exc}\n"
        "  Queries would be embedded differently from the indexed documents.\n"
        "  Fix MODEL_NAME / EMBEDDING_QUANT / EMBEDDING_URL / prefixes to match the "
        "indexer, or re-index the collection with this setup."
    )
    if hard:
        # --lazy-init: raised inside a request; SystemExit would only end the task.
        os._exit(1)
    sys.exit(1)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--config",
        help="Config name (e.g., 'self-index') or path to config file",
    )
    parser.add_argument(
        "--lazy-init",
        action="store_true",
        help="Defer loading the embed model/index until first request.",
    )
    parser.add_argument(
        "--transport",
        choices=["streamable-http", "stdio"],
        default="streamable-http",
        help="MCP transport mode (default: streamable-http).",
    )
    from shared.version import __version__

    parser.add_argument(
        "--version",
        action="version",
        version=f"hybrid-code-rag-mcp {__version__}",
    )
    args = parser.parse_args()

    # When using stdio transport, stdout is the JSON-RPC channel.
    # Save the real stdout for FastMCP, then redirect sys.stdout to
    # stderr so stray print() calls from third-party libraries
    # (e.g., HuggingFace, sentence-transformers) cannot corrupt the
    # protocol stream.
    _real_stdout = sys.stdout
    if args.transport == "stdio":
        sys.stdout = sys.stderr

    # All log output goes to stderr (safe for both stdio and HTTP transport)
    log_configure(stream=sys.stderr)
    log(f"[MCP] hybrid-code-rag-mcp {__version__}")

    # Suppress noisy INFO logging from httpx (Qdrant HTTP client) and
    # sentence_transformers — only warnings and errors should reach stderr.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("sentence_transformers").setLevel(logging.WARNING)

    # Load config before anything else so all values are available
    config = config_loader.get_config(config_path=args.config)

    # Rerank profiles of the readers that index this project's files
    # (or the config's RERANK_PROFILES override).
    from shared.reranker import rerank_profiles_for_config

    rerank_profiles = rerank_profiles_for_config(config)
    log(f"[MCP] rerank profiles: {', '.join(rerank_profiles.names)}")

    # Ensure Qdrant is running (auto-start Docker for local mode)
    if not ensure_qdrant_running(config, stderr_prefix="[MCP]"):
        log("[MCP] ERROR: Qdrant is not available. Cannot start MCP server.")
        sys.exit(1)

    # Ensure TEI is running if configured (auto-start Docker container).
    # EMBEDDING_MODE = "remote" ignores every TEI setting.
    from shared.embedding import resolve_embedding_mode, uses_tei_container

    log(f"[MCP] embedding mode: {resolve_embedding_mode(config)}")
    if uses_tei_container(config):
        if not ensure_tei_running(config):
            log(
                "[MCP] ERROR: TEI embedding server is not available. Cannot start MCP server."
            )
            sys.exit(1)

    # ── FastMCP server (config-driven) ────────────────────────────
    from mcp.server.fastmcp import FastMCP
    from llama_index.core import VectorStoreIndex
    from shared.embedding import get_embed_model

    server_name = getattr(config, "MCP_SERVER_NAME", "rag-server")
    host = getattr(config, "MCP_HOST", "0.0.0.0")
    port = getattr(config, "MCP_PORT", 8123)
    tool_name = getattr(config, "MCP_TOOL_NAME", "search_rag")
    tool_desc = getattr(
        config, "MCP_TOOL_DESCRIPTION", "Search your codebase for relevant context."
    )

    try:
        transport_security = build_transport_security(config)
    except ValueError as exc:
        log_error(f"[MCP] ERROR: {exc}")
        sys.exit(1)
    for message in transport_security_warnings(config, host, args.transport, transport_security):
        log_warn(message)
    if transport_security is not None and args.transport == "streamable-http":
        log(
            f"[MCP] Host check on: {len(transport_security.allowed_hosts)} allowed host(s), "
            f"{len(transport_security.allowed_origins)} allowed origin(s)"
        )

    mcp = FastMCP(
        server_name,
        instructions=SERVER_INSTRUCTIONS,
        host=host,
        port=port,
        json_response=True,
        transport_security=transport_security,
    )

    _index = None
    _is_hybrid = False
    _index_lock = asyncio.Lock()
    # Reused for optional status queries — never construct a second client
    # inside get_index_state (client open was part of the slow path).
    _qdrant_client = None
    _provenance_lines: list[str] = []

    def _state_client():
        nonlocal _qdrant_client
        if _qdrant_client is None:
            _qdrant_client = get_qdrant_client(config)
        return _qdrant_client

    # Index state and overlay tombstones published by the indexer into
    # Qdrant (a serving-only server has no manifest files).
    from shared.index_meta import IndexStateCache

    _state_cache = IndexStateCache(
        _state_client,
        config.COLLECTION_NAME,
        ttl_s=float(getattr(config, "INDEX_STATE_CACHE_S", 10.0) or 0.0),
    )

    def _verify_embedding_provenance(client, embed_model) -> None:
        """Fatal check that this server embeds queries like the indexer did."""
        from shared.index_meta import check_serving_provenance

        _provenance_lines[:] = check_serving_provenance(
            client, config.COLLECTION_NAME, config, embed_model
        )

    def _build_index() -> VectorStoreIndex:
        nonlocal _is_hybrid, _qdrant_client
        start = time.perf_counter()
        embed_model = get_embed_model(device=config.MCP_EMBED_DEVICE, cfg=config)

        from qdrant.vector_store import get_qdrant_vector_store, detect_collection_mode

        # Detect collection mode to decide query strategy
        detect_client = get_qdrant_client(config)
        _qdrant_client = detect_client
        collection_mode = detect_collection_mode(detect_client, config.COLLECTION_NAME)
        _is_hybrid = collection_mode == "hybrid"
        log(f"[MCP] Collection mode: {collection_mode}")

        # Embedding provenance: any mismatch is fatal (ProvenanceMismatchError)
        _verify_embedding_provenance(detect_client, embed_model)

        storage_context, _, _ = get_qdrant_vector_store(
            text_key="text", cfg=config, device=config.MCP_EMBED_DEVICE
        )
        vector_store = storage_context.vector_store

        index = VectorStoreIndex.from_vector_store(
            vector_store, embed_model=embed_model
        )
        elapsed = time.perf_counter() - start
        log(f"[MCP] Index ready in {elapsed:.2f}s (store=qdrant, hybrid={_is_hybrid})")
        return index

    async def get_index() -> VectorStoreIndex:
        nonlocal _index
        if _index is None:
            async with _index_lock:
                if _index is None:
                    log("[MCP] Building index on first request...")
                    # Model load and the provenance check block; keep the
                    # event loop serving other clients meanwhile.
                    try:
                        _index = await asyncio.to_thread(_build_index)
                    except ProvenanceMismatchError as exc:
                        _fatal_provenance(config, exc, hard=True)
        return _index

    def _overlay_tombstones(feature_branch: str) -> list:
        """Tombstones from Qdrant; the local manifest only for old collections."""
        from shared.branch_dedup import get_branch_tombstones
        from shared.index_meta import serving_tombstones

        return serving_tombstones(
            _state_cache, feature_branch, lambda: get_branch_tombstones(feature_branch, config)
        )

    def _safe_int(value):
        try:
            return int(value)
        except (TypeError, ValueError, OverflowError):
            log_debug("not an integer; ignoring the value", exc_info=True)
            return None

    def _load_snippet_from_file(meta, max_chars: int = 4000) -> str:
        mapped_file_path = meta.get("file_path") if isinstance(meta, dict) else None
        if not mapped_file_path:
            return ""

        # Prefer disk_path stored at index time; fall back to runtime resolution
        file_path = meta.get("disk_path") if isinstance(meta, dict) else None
        if not file_path:
            from shared.manifest import resolve_key_to_disk_path

            file_path = resolve_key_to_disk_path(mapped_file_path, cfg=config)

        path = Path(file_path)
        if not path.is_absolute():
            path = Path(__file__).resolve().parent / file_path

        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            log_debug("could not read a snippet file", exc_info=True)
            return ""

        start_line = (
            _safe_int(meta.get("start_line")) if isinstance(meta, dict) else None
        )
        end_line = _safe_int(meta.get("end_line")) if isinstance(meta, dict) else None
        if start_line and end_line and start_line <= end_line:
            lines = text.splitlines()
            snippet = "\n".join(lines[start_line - 1 : end_line])
        else:
            snippet = text

        return snippet[:max_chars]

    # ── Register the search tool with config-driven name ──────────
    from pydantic import Field
    from shared.branch_dedup import BRANCH_PARAMETER_DESCRIPTION

    async def _search_tool(
        query: Annotated[
            str,
            Field(
                description=QUERY_PARAMETER_DESCRIPTION
            ),
        ],
        top_k: Annotated[
            int,
            Field(
                description="How many chunks to return after reranking (default 8). "
                "Use 5–8 for exact symbol lookups; 12–20 for broad or overview queries "
                "so class_summary / procedure_header style chunks can surface.",
                default=8,
            ),
        ] = 8,
        branch: Annotated[
            str,
            Field(
                description=BRANCH_PARAMETER_DESCRIPTION,
                default="",
            ),
        ] = "",
    ) -> str:
        start = time.perf_counter()
        log(
            f"[MCP] {tool_name} start (top_k={top_k}, query_len={len(query)}, branch={branch!r})"
        )

        index = await get_index()
        log(f"[MCP] index available after {time.perf_counter() - start:.2f}s")

        # Same pipeline as the validation runner (shared.search.asearch).
        # Formatting stays here. Tombstones stay on this server's cache.
        from shared.search import asearch

        nodes = await asearch(
            index,
            query,
            cfg=config,
            top_k=top_k,
            hybrid=bool(_is_hybrid),
            profiles=rerank_profiles,
            branch=branch,
            state_provider=_state_cache.state,
            tombstones_for=_overlay_tombstones,
            verbose=True,
            log=log,
            started_at=start,
        )

        formatted = []
        from shared.manifest import resolve_key_to_disk_path

        for n in nodes:
            meta = n.node.metadata
            content = n.node.get_content() or ""
            mapped_file_path = meta.get("file_path") if isinstance(meta, dict) else None

            # Prefer disk_path stored at index time; fall back to runtime resolution
            local_file_path = meta.get("disk_path") if isinstance(meta, dict) else None
            if not local_file_path and mapped_file_path:
                local_file_path = resolve_key_to_disk_path(mapped_file_path, cfg=config)

            if (
                not content
                or (local_file_path and content.strip() == local_file_path)
                or (mapped_file_path and content.strip() == mapped_file_path)
            ):
                content = _load_snippet_from_file(meta)

            # Include branch info in output when available
            branch_info = meta.get("branch", "")
            branch_line = f"BRANCH: {branch_info}\n" if branch_info else ""

            # Include resolved disk path for cross-repo file access
            disk_path_line = (
                f"DISK_PATH: {local_file_path}\n" if local_file_path else ""
            )

            formatted.append(
                f"FILE: {meta.get('file_path', 'unknown')}\n"
                f"{branch_line}"
                f"{disk_path_line}"
                f"TYPE: {meta.get('type', meta.get('node_type', 'text'))}\n"
                f"LINES: {meta.get('start_line', '?')}"
                f"–{meta.get('end_line', '?')}\n"
                f"{content[:4000]}"
            )

        context_str = "\n\n---\n\n".join(formatted)
        total = time.perf_counter() - start
        log(f"[MCP] {tool_name} done in {total:.2f}s")
        return f"**Relevant context ({server_name}):**\n\n{context_str}"

    # Set the function name so FastMCP registers it under the right name
    _search_tool.__name__ = tool_name
    _search_tool.__qualname__ = tool_name
    _search_tool.__doc__ = tool_desc
    mcp.tool()(_search_tool)

    # ── Index state tool (manifest + optional Qdrant; no embed model) ──
    state_tool_name = getattr(config, "MCP_INDEX_STATE_TOOL_NAME", "get_index_state")
    state_tool_desc = getattr(
        config,
        "MCP_INDEX_STATE_TOOL_DESCRIPTION",
        "Report what repository state this RAG index is serving.",
    )

    def _index_state_report() -> str:
        from shared.index_state import build_index_state_report

        state, source = _state_cache.state()
        if state is None:
            # Collections published before index state existed: local manifest
            return build_index_state_report(config, provenance_lines=_provenance_lines or None)
        return build_index_state_report(
            config,
            state=state,
            state_source=source,
            provenance_lines=_provenance_lines or None,
        )

    async def _index_state_tool() -> str:
        """Index state from Qdrant (published by the indexer), else the manifest.

        No embedding model, git or source walk. The Qdrant read (cached for
        INDEX_STATE_CACHE_S seconds) runs in a worker thread.
        """
        t0 = time.perf_counter()
        log(f"[MCP] {state_tool_name} enter")
        try:
            report = await asyncio.to_thread(_index_state_report)
        except Exception as exc:  # noqa: BLE001  # MCP tool boundary: the error becomes the tool answer
            log_error(f"[MCP] {state_tool_name} failed: {exc}")
            report = f"# Index state error\n\n{exc}\n"
        log(f"[MCP] {state_tool_name} {time.perf_counter() - t0:.3f}s")
        return report

    _index_state_tool.__name__ = state_tool_name
    _index_state_tool.__qualname__ = state_tool_name
    _index_state_tool.__doc__ = state_tool_desc
    mcp.tool()(_index_state_tool)

    # ── Eagerly build index unless --lazy-init ────────────────────
    if not args.lazy_init:
        try:
            _index = _build_index()
        except ProvenanceMismatchError as exc:
            _fatal_provenance(config, exc)

    # For stdio transport, run with the saved real stdout so the
    # JSON-RPC channel works even though sys.stdout was redirected.
    if args.transport == "stdio":
        import anyio
        from io import TextIOWrapper
        from mcp.server.stdio import stdio_server

        async def _run_stdio():
            real_stdin = anyio.wrap_file(
                TextIOWrapper(sys.stdin.buffer, encoding="utf-8")
            )
            real_stdout = anyio.wrap_file(
                TextIOWrapper(_real_stdout.buffer, encoding="utf-8")
            )
            async with stdio_server(stdin=real_stdin, stdout=real_stdout) as (
                read_stream,
                write_stream,
            ):
                await mcp._mcp_server.run(
                    read_stream,
                    write_stream,
                    mcp._mcp_server.create_initialization_options(),
                )

        anyio.run(_run_stdio)
    else:
        mcp.run(transport=args.transport)


if __name__ == "__main__":
    main()
