"""aimm-mcp: AI Marketplace Monitor's tools over MCP, for Claude Code, Codex or another client.

``aimm mcp`` serves them over stdio (``cli``); ``http_mount`` gives the ``/mcp`` route over a
running engine, which ``aimm mcp --http`` and ``aimm webui`` serve; ``AimmServer`` is the
server itself. The MCP SDK is imported only when one of them is used, so that other aimm
commands do not wait for it.
"""

from importlib import import_module
from importlib.metadata import PackageNotFoundError, version
from typing import Any

try:
    __version__ = version("aimm-mcp")
except PackageNotFoundError:  # pragma: no cover - not installed
    __version__ = "0.0.0"

_LAZY = {
    "AimmServer": "server",
    "Mount": "http",
    "connect_command": "http",
    "http_mount": "http",
    "load_token": "http",
    "token_path": "http",
}

__all__ = [
    "AimmServer",
    "Mount",
    "__version__",
    "connect_command",
    "http_mount",
    "load_token",
    "token_path",
]


def __getattr__(name: str) -> Any:
    if name in _LAZY:
        return getattr(import_module(f".{_LAZY[name]}", __name__), name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
