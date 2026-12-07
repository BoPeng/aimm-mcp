"""HTTP mode: aimm's MCP server over streamable HTTP at ``/mcp``, behind a bearer token.

``http_mount(engine, ...)`` gives a ``Mount``: the ``route`` to add to an ASGI app (a
Starlette ``Route`` at ``/mcp``), and the ``lifespan`` that runs the SDK's session manager.
The session manager must run (``async with mount.lifespan(app)``) while the route serves:
``aimm webui`` adds both to its FastAPI app, and ``aimm mcp --http`` serves them alone
(``app``). Requests run in the loop of the engine, which they share.

The token is generated on first use and kept in ``$AIMM_HOME/mcp-token`` (readable by its
owner only); clients send it as ``Authorization: Bearer <token>``, and it is compared in
constant time. Cookies and a reverse proxy's login do not apply. On a loopback address (not
behind a proxy), the SDK's DNS-rebinding protection checks the Host and Origin headers too.
"""

from __future__ import annotations

import contextlib
import hmac
import json
import logging
import os
import secrets
from pathlib import Path
from typing import Any, AsyncIterator, List

from ai_marketplace_monitor.engine import Engine
from mcp.server.streamable_http_manager import StreamableHTTPASGIApp
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from .backends import EngineBackend
from .logs import LogSource
from .server import AimmServer

__all__ = [
    "PATH",
    "TOKEN_NAME",
    "BearerAuth",
    "Mount",
    "app",
    "connect_command",
    "http_mount",
    "load_token",
    "token_path",
]

PATH = "/mcp"
TOKEN_NAME = "mcp-token"
LOOPBACK = ("127.0.0.1", "localhost", "::1")


def token_path() -> Path:
    """Where the token is: ``mcp-token`` in aimm's home directory (``$AIMM_HOME``)."""
    home = os.environ.get("AIMM_HOME") or str(Path.home() / ".ai-marketplace-monitor")
    return Path(home).expanduser() / TOKEN_NAME


def load_token(path: Path | None = None) -> str:
    """The token, generated (and written, mode 0600) the first time."""
    path = token_path() if path is None else path
    if path.is_file():
        token = path.read_text("utf-8").strip()
        if token:
            if path.stat().st_mode & 0o077:
                os.chmod(path, 0o600)
            return token
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    token = secrets.token_urlsafe(32)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(token + "\n")
    os.chmod(path, 0o600)
    return token


class BearerAuth:
    """An ASGI app that passes only requests with the bearer token to ``app``."""

    def __init__(self: "BearerAuth", app: ASGIApp, token: str) -> None:
        self.app = app
        self._token = token.encode("utf-8")

    def allowed(self: "BearerAuth", scope: Scope) -> bool:
        for key, value in scope.get("headers") or []:
            if key.lower() == b"authorization":
                scheme, _, given = value.partition(b" ")
                if scheme.lower() == b"bearer":
                    return hmac.compare_digest(given.strip(), self._token)
        return False

    async def __call__(self: "BearerAuth", scope: Scope, receive: Receive, send: Send) -> None:
        # every request needs the token: only the server's own lifespan events pass without
        if scope["type"] == "lifespan" or self.allowed(scope):
            await self.app(scope, receive, send)
            return
        if scope["type"] != "http":
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
            return
        body = json.dumps(
            {"error": "unauthorized", "message": f"Send the token in {token_path()}."}
        ).encode()
        await send(
            {
                "type": "http.response.start",
                "status": 401,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"www-authenticate", b'Bearer realm="aimm"'),
                    (b"content-length", str(len(body)).encode()),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})


def connect_command(url: str, path: Path | None = None) -> str:
    """The command that adds the server to Claude Code (the token read from its file)."""
    path = token_path() if path is None else path
    return (
        f'claude mcp add --transport http aimm {url} --header "Authorization: Bearer '
        f'$(cat {path})"'
    )


class Mount:
    """aimm's MCP server for an ASGI app: a route at ``/mcp``, and the lifespan it needs."""

    def __init__(
        self: "Mount",
        server: AimmServer,
        token: str,
        check_host: bool = True,
        token_file: Path | None = None,
    ) -> None:
        self.server = server
        self.token_file = token_path() if token_file is None else token_file
        security = (
            TransportSecuritySettings(
                enable_dns_rebinding_protection=True,
                allowed_hosts=["127.0.0.1:*", "localhost:*", "[::1]:*"],
                allowed_origins=["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*"],
            )
            if check_host
            else TransportSecuritySettings(enable_dns_rebinding_protection=False)
        )
        # makes the SDK's session manager (the Starlette app it returns is not used)
        server.mcp.streamable_http_app(streamable_http_path=PATH, transport_security=security)
        self.session_manager = server.mcp.session_manager
        self.endpoint = BearerAuth(StreamableHTTPASGIApp(self.session_manager), token)
        self.route = Route(PATH, endpoint=self.endpoint)

    @contextlib.asynccontextmanager
    async def lifespan(self: "Mount", app: Any = None) -> AsyncIterator[None]:
        """Run the session manager (once: a Mount cannot be started twice)."""
        async with self.session_manager.run():
            yield

    def url(self: "Mount", base_url: str) -> str:
        return base_url.rstrip("/") + PATH

    def info(self: "Mount", base_url: str) -> dict:
        """Where the server is and how to connect, for a status page (never the token)."""
        url = self.url(base_url)
        return {
            "url": url,
            "token_file": str(self.token_file),
            "connect": connect_command(url, self.token_file),
        }


def http_mount(
    engine: Engine,
    log_source: LogSource | None = None,
    *,
    host: str = "127.0.0.1",
    check_host: bool | None = None,
    logger: logging.Logger | None = None,
) -> Mount:
    """The MCP server in HTTP mode over a running engine (of files), for ``/mcp``.

    ``log_source`` is what ``get_logs`` reads, e.g. the web UI's ``LogBroadcastHandler``.
    ``check_host`` checks the Host and Origin headers (against DNS rebinding); by default it
    does when ``host``, the address served on, is a loopback one. Behind a reverse proxy,
    which sends its own Host, it must be False.
    """
    server = AimmServer(
        EngineBackend(engine, logger), http=True, log_source=log_source, logger=logger
    )
    path = token_path()
    if check_host is None:
        check_host = host in LOOPBACK
    return Mount(server, load_token(path), check_host, path)


def app(mount: Mount, extra: List[Route] | None = None) -> Starlette:
    """An ASGI app of the mount alone (``aimm mcp --http``)."""
    return Starlette(routes=[mount.route, *(extra or [])], lifespan=mount.lifespan)
