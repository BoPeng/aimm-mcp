"""Running ``aimm mcp``: over stdio, or with the monitor over HTTP (``--http``)."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
from pathlib import Path
from typing import Iterator, List

import uvicorn
from aimm_core.cli import (
    base_config,
    layer_file,
    log_level,
    open_engine,
    run_engine,
    setup_logging,
)
from aimm_core.engine import Engine
from aimm_core.utils import ensure_home, hilight

from .backends import FileBackend
from .http import LOOPBACK, Mount, app, http_mount
from .logs import LogBuffer, stdio_logging
from .server import AimmServer

__all__ = ["Server", "announce", "run_http", "run_stdio", "urls"]


def run_stdio(args: argparse.Namespace, file: Path | None) -> int:
    """Serve the configure and read tools over stdin and stdout until the client leaves."""
    base = base_config(args.path)
    ensure_home(base.parent)
    level, warning = log_level(args.verbose)
    logger = stdio_logging(level, base.parent)
    if warning:
        logger.warning(f"[Logging] {warning}")
    target = file.expanduser().resolve() if file is not None else None
    try:
        layer = layer_file(args.path, args.layer)
    except ValueError as e:
        logger.error(f"[MCP] {e}")
        return 1
    if layer is not None and target is not None:
        logger.error("[MCP] Give either --config FILE or a tenant's FILE, not both.")
        return 1
    backend = FileBackend(base, target, logger, layer=layer)
    server = AimmServer(backend, file=target, logger=logger)
    logger.debug(f"[MCP] Serving {layer or target or base} over stdio.")
    try:
        asyncio.run(server.mcp.run_stdio_async())
    except KeyboardInterrupt:
        pass
    finally:
        server.close()
    return 0


def urls(host: str, port: int) -> List[str]:
    """Where the server can be reached (an address of all interfaces: this computer's)."""
    if host in LOOPBACK or host in ("0.0.0.0", "::"):  # noqa: S104
        return [f"http://127.0.0.1:{port}"]
    return [f"http://[{host}]:{port}" if ":" in host else f"http://{host}:{port}"]


def announce(logger: logging.Logger, mount: Mount, base_url: str) -> None:
    """Say where the MCP server is, and how to connect to it (never the token)."""
    info = mount.info(base_url)
    logger.info(f"""{hilight("[MCP]", "succ")} The MCP server is at {hilight(info["url"])}""")
    logger.info(
        f"""{hilight("[MCP]", "info")} Its token is in {info["token_file"]}. Connect Claude Code with: {info["connect"]}"""
    )


class Server(uvicorn.Server):
    """uvicorn's server, leaving SIGINT and SIGTERM to the engine (``run_engine``)."""

    @contextlib.contextmanager
    def capture_signals(self: "Server") -> Iterator[None]:
        yield


async def serve(server: uvicorn.Server, engine: Engine, logger: logging.Logger) -> None:
    """Serve; if the server stops (e.g. the port is taken), stop the engine too.

    When the engine stops (``run_engine`` cancels this), the server shuts down in order, its
    lifespan (the MCP sessions) included, rather than being cancelled.
    """
    task = asyncio.ensure_future(server.serve())
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        server.should_exit = True
        await asyncio.gather(task, return_exceptions=True)
        raise
    except SystemExit:  # uvicorn exits when it cannot start
        logger.error(
            f"""{hilight("[MCP]", "fail")} The MCP server could not start on {server.config.host}:{server.config.port}."""
        )
    finally:
        engine.request_stop()


def run_http(args: argparse.Namespace) -> int:
    """Run the engine and the MCP server over HTTP until interrupted; the exit code."""
    base = base_config(args.path)
    ensure_home(base.parent)
    logger = setup_logging(args.verbose, base.parent)
    buffer = LogBuffer()
    logging.getLogger().addHandler(buffer)
    given = [*args.tenants, *([args.layer] if args.layer is not None else [])]
    missing = [str(p) for p in given if not Path(p).expanduser().exists()]
    if missing:
        logger.error(f"""{hilight("[Config]", "fail")} No such file: {", ".join(missing)}.""")
        return 1
    # a base config that cannot be read can be fixed through the configure tools
    try:
        engine = open_engine(
            args.path, args.tenants, logger, layer=args.layer, open_broken_base=True
        )
    except ValueError as e:
        logger.error(f"""{hilight("[MCP]", "fail")} {e}""")
        return 1
    try:
        mount = http_mount(engine, buffer, host=args.host, logger=logger)
    except (OSError, ValueError) as e:
        logger.error(f"""{hilight("[MCP]", "fail")} {e}""")
        return 1
    if args.host not in LOOPBACK:
        logger.warning(
            f"""{hilight("[MCP]", "fail")} Serving on {args.host}: other computers can reach it, over plain HTTP. Put a TLS proxy in front of it, or use 127.0.0.1."""
        )
    config = uvicorn.Config(
        app(mount),
        host=args.host,
        port=args.port,
        log_level="warning",
        access_log=False,
        lifespan="on",
        # an MCP client's open stream does not hold up stopping
        timeout_graceful_shutdown=3,
    )
    announce(logger, mount, urls(args.host, args.port)[0])
    try:
        asyncio.run(run_engine(engine, serve(Server(config), engine, logger)))
    except KeyboardInterrupt:
        pass
    except Exception as e:
        logger.error(f"""{hilight("[Monitor]", "fail")} {e}""")
        return 1
    return 0
