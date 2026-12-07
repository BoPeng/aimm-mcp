"""``aimm mcp``: aimm's MCP server, for Claude Code, Codex or another MCP client.

- ``aimm mcp [--config FILE]`` (stdio): the client starts it. It edits config.toml, or with
  --config your own FILE over it, which is then only read (``aimm mcp alice.toml`` edits one
  of several users' files), and reads what aimm found. stdout carries
  the protocol: the log goes to stderr and the log file.
- ``aimm mcp --http [--config FILE | FILE...] [--host 127.0.0.1] [--port 8468]``: runs the monitor as
  ``aimm run`` does, with the server at ``http://<host>:<port>/mcp`` behind a bearer token
  (``$AIMM_HOME/mcp-token``), and the monitor tools. ``aimm webui`` serves the same at its own
  ``/mcp`` when aimm-mcp is installed.

The command is added to aimm's parser by ``add_command``; the SDK is imported when it runs.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

from aimm_core.cli import config_options, tenant_files

__all__ = ["DEFAULT_HOST", "DEFAULT_PORT", "add_command", "mcp_command"]

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8468


def add_command(commands: Any) -> None:
    """Add ``aimm mcp`` to aimm's commands (the ``aimm_core.commands`` hook)."""
    sub = commands.add_parser(
        "mcp",
        help="serve aimm's tools to an MCP client (Claude Code, Codex, ...)",
        description=(
            "Serve aimm's tools over MCP: configure aimm, read what it found and, with --http, "
            "control a running monitor. Without --http the MCP client starts it (stdio): "
            "e.g. claude mcp add aimm -- aimm mcp"
        ),
    )
    tenant_files(sub)
    config_options(sub)
    sub.add_argument(
        "--http",
        action="store_true",
        help="run the monitor, with the MCP server at /mcp over HTTP (a bearer token)",
    )
    sub.add_argument(
        "--host",
        default=DEFAULT_HOST,
        help=f"with --http, the address to serve on (default {DEFAULT_HOST}: this computer only)",
    )
    sub.add_argument(
        "--port",
        type=int,
        default=DEFAULT_PORT,
        help=f"with --http, the port (default {DEFAULT_PORT})",
    )
    sub.set_defaults(func=mcp_command)


def mcp_command(args: argparse.Namespace) -> int:
    """Serve over stdio, or run the monitor with the server over HTTP (``--http``)."""
    if args.http:
        from .run import run_http

        return run_http(args)
    if len(args.tenants) > 1:
        print(
            "aimm mcp edits one file: the base config, or one tenant's file (FILE). "
            "Serve several tenants with --http.",
            file=sys.stderr,
        )
        return 1
    from .run import run_stdio

    return run_stdio(args, Path(args.tenants[0]) if args.tenants else None)
