# Copyright 2025-2026 Jakub Stuglik
# SPDX-License-Identifier: Apache-2.0
"""MCP client configuration snippets with an absolute launcher path."""

from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path
from typing import List, Tuple

CLIENTS = ("claude-desktop", "cursor", "vscode", "claude-code", "codex", "generic")


def launcher(name: str) -> Tuple[str, List[str]]:
    """(command, args) that start ``serve <name>`` from any MCP client.

    Uses the installed ``hybrid-code-rag-mcp`` executable when present
    (``uv tool install``), otherwise ``uvx`` with an absolute path, because
    MCP clients often start servers without the user's shell PATH.
    ``HCR_UVX_FROM`` adds ``--from <spec>`` (e.g. a local wheel).
    """
    serve = ["serve", name]
    exe = shutil.which("hybrid-code-rag-mcp")
    if exe and "uv" not in Path(exe).parts[-3:-1] and not os.environ.get("HCR_UVX_FROM"):
        return str(Path(exe).resolve()), serve
    uvx = shutil.which("uvx")
    if uvx:
        spec = os.environ.get("HCR_UVX_FROM")
        pre = ["--from", spec, "hybrid-code-rag-mcp"] if spec else ["hybrid-code-rag-mcp"]
        return str(Path(uvx).resolve()), pre + serve
    return sys.executable, ["-m", "hybrid_code_rag_mcp", *serve]


def snippet(client: str, name: str) -> str:
    cmd, args = launcher(name)
    server = f"hcr-{name}"
    if client in ("claude-desktop", "cursor", "generic"):
        return json.dumps({"mcpServers": {server: {"command": cmd, "args": args}}}, indent=2)
    if client == "vscode":
        return json.dumps({"servers": {server: {"type": "stdio", "command": cmd, "args": args}}}, indent=2)
    if client == "claude-code":
        quoted = " ".join(_q(a) for a in [cmd, *args])
        return f"claude mcp add {server} -- {quoted}"
    if client == "codex":
        arr = ", ".join(json.dumps(a) for a in args)
        return f"[mcp_servers.{server}]\ncommand = {json.dumps(cmd)}\nargs = [{arr}]"
    raise ValueError(f"unknown client {client!r}; choose from {', '.join(CLIENTS)}")


def _q(a: str) -> str:
    return f'"{a}"' if (" " in a or "\\" in a) else a


def config_location(client: str) -> str:
    home = Path.home()
    if client == "claude-desktop":
        if sys.platform == "win32":
            return str(Path(os.environ.get("APPDATA", home)) / "Claude" / "claude_desktop_config.json")
        if sys.platform == "darwin":
            return str(home / "Library/Application Support/Claude/claude_desktop_config.json")
        return str(home / ".config/Claude/claude_desktop_config.json")
    return {
        "cursor": str(home / ".cursor" / "mcp.json"),
        "vscode": ".vscode/mcp.json in your project",
        "claude-code": "run the command in a terminal",
        "codex": str(home / ".codex" / "config.toml"),
        "generic": "your MCP client's server list",
    }[client]
