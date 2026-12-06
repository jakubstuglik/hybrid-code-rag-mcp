# Copyright 2025-2026 Jakub Stuglik
# SPDX-License-Identifier: Apache-2.0
"""Installable front end for hybrid-code-rag-mcp (``uvx hybrid-code-rag-mcp``).

The indexer and MCP server are unchanged: this package only writes a normal
per-repo ``config.py`` and runs the same ``src/index_rag.py`` and
``src/rag_mcp.py`` entry points in a child process.
"""

from hybrid_code_rag_mcp.engine import engine_version

__version__ = engine_version()
