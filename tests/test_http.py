"""HTTP mode: /mcp over a running engine, behind the token, served by uvicorn on a free port."""

from __future__ import annotations

import asyncio
import logging
import os
import socket
import stat
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, AsyncIterator, Dict, List

import httpx2
import pytest
import uvicorn
from ai_marketplace_monitor.engine import Engine, EngineOptions, FileSource
from ai_marketplace_monitor.testing import DemoMarketplace, MemoryStore, demo_listing
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from aimm_mcp import server as mcp_server
from aimm_mcp.http import app, connect_command, http_mount, load_token, token_path
from aimm_mcp.logs import LogBuffer
from aimm_mcp.run import Server

from .conftest import TENANT, Asked, call, data

FAST: Dict[str, Any] = {
    "poll_interval": 0,
    "notify_settle": 0.005,
    "retry_delay": 0.005,
    "idle_wait": 0.02,
}


@dataclass
class Running:
    url: str
    token: str
    engine: Engine
    log: LogBuffer


def stock(engine: Engine) -> None:
    """What the demo marketplace finds, and its listing pages."""
    for marketplace in engine.instances(DemoMarketplace):
        marketplace.results = {"bike": [demo_listing("1", "Carbon bike")]}
        for listing_id in ("1", "5"):
            marketplace.details[listing_id] = demo_listing(
                listing_id, "Carbon bike", description="A carbon bike.", seller="Pat"
            )


@pytest.fixture
async def running(base: Path, alice: Path) -> AsyncIterator[Running]:
    bob = base.parent / "bob.toml"
    bob.write_text(TENANT.replace("bike", "guitar").replace("alice", "bob"))
    engine = Engine(FileSource(base, [alice, bob]), EngineOptions(**FAST), store=MemoryStore())
    log = LogBuffer()
    aimm = logging.getLogger("aimm")
    aimm.addHandler(log)
    level = aimm.level
    aimm.setLevel(logging.INFO)
    engine.open()
    stock(engine)
    # paused while the tests look at it: a search runs only when asked
    engine.pause()
    await engine.start()
    mount = http_mount(engine, log, host="127.0.0.1")
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = Server(uvicorn.Config(app(mount), log_level="warning", lifespan="on"))
    task = asyncio.create_task(server.serve(sockets=[sock]))
    while not server.started:
        await asyncio.sleep(0.01)
    try:
        yield Running(f"http://127.0.0.1:{port}/mcp", load_token(), engine, log)
    finally:
        server.should_exit = True
        await task
        await engine.stop()
        aimm.removeHandler(log)
        aimm.setLevel(level)


@asynccontextmanager
async def client(
    running: Running, mode: str = "legacy", asked: Asked | None = None
) -> AsyncIterator[Client]:
    headers = {"Authorization": f"Bearer {running.token}"}
    async with httpx2.AsyncClient(headers=headers, timeout=30) as http:
        transport = streamable_http_client(running.url, http_client=http)
        async with Client(transport, mode=mode, elicitation_callback=asked) as found:
            yield found


INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "1"},
    },
}
ACCEPT = {"Accept": "application/json, text/event-stream"}


async def test_the_token_is_needed(running: Running) -> None:
    async with httpx2.AsyncClient(timeout=10) as http:
        for headers in ({}, {"Authorization": "Bearer wrong"}, {"Authorization": "Basic x"}):
            response = await http.post(running.url, json=INITIALIZE, headers={**ACCEPT, **headers})
            assert response.status_code == 401, headers
            assert response.headers["www-authenticate"].startswith("Bearer")
            assert running.token not in response.text
        response = await http.post(
            running.url,
            json=INITIALIZE,
            headers={**ACCEPT, "Authorization": f"Bearer {running.token}"},
        )
        assert response.status_code == 200
        assert "mcp-session-id" in response.headers
    # the token file: made on first use, readable by its owner only
    path = token_path()
    assert path == Path(os.environ["AIMM_HOME"]) / "mcp-token"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert path.read_text().strip() == running.token and load_token() == running.token
    assert running.token not in connect_command(running.url)
    assert f"$(cat {path})" in connect_command(running.url)


async def test_a_page_of_another_site_is_refused(running: Running) -> None:
    async with httpx2.AsyncClient(timeout=10) as http:
        response = await http.post(
            running.url,
            json=INITIALIZE,
            headers={
                **ACCEPT,
                "Authorization": f"Bearer {running.token}",
                "Origin": "http://evil.example",
            },
        )
    assert response.status_code == 403


async def test_the_monitor_tools(running: Running) -> None:
    engine = running.engine
    async with client(running) as mcp:
        tools = {t.name: t for t in (await mcp.list_tools()).tools}
        assert {"monitor_status", "pause_monitor", "resume_monitor", "search_now"} <= set(tools)
        assert {"check_listing", "get_logs"} <= set(tools)
        assert "tenant" in tools["update_section"].input_schema["properties"]
        assert "running monitor" in (mcp.instructions or "")
        status = await call(mcp, "monitor_status")
        assert status["paused"] and [t["name"] for t in status["tenants"]] == ["alice", "bob"]
        assert status["tenants"][0]["items"] == ["bike"]
        assert dict(status["versions"])["ai-marketplace-monitor"]
        paused = await call(mcp, "pause_monitor", tenant="bob")
        assert paused["paused"] == "bob" and paused["monitor"]["tenants"][1]["paused"]
        unknown = await mcp.call_tool("pause_monitor", {"tenant": "carol"})
        assert unknown.is_error and "no running tenant carol" in str(unknown.content)
        # resumed, alice's search that came due runs; bob is still paused
        resumed = await call(mcp, "resume_monitor")
        assert resumed["resumed"] == "everything" and not resumed["monitor"]["paused"]
        assert engine.is_paused("bob") and not engine.is_paused("alice")
        await engine.drain()
        started = await call(mcp, "search_now")
        assert started["searches"] == ["search:bike:demo", "search:guitar:demo"]
        assert "Paused (bob)" in started["note"]
        await engine.drain()
        found = await call(mcp, "list_evaluations", tenant="alice")
        assert [(r["title"], r["stage"]) for r in found["records"]] == [
            ("Carbon bike", "notified")
        ]
        assert (await call(mcp, "list_evaluations"))["total"] == 1  # every tenant
        digest = await call(mcp, "preview_digest", tenant="alice")
        assert "Carbon bike" in digest["text"]
        several = await mcp.call_tool("preview_digest", {})
        assert several.is_error and "Name the tenant" in str(several.content)
        # what aimm would decide about a listing
        checked = await call(
            mcp, "check_listing", url="https://demo.example/item/5", tenant="alice"
        )
        assert checked["decision"] == "notified" and checked["listing"]["title"] == "Carbon bike"
        assert checked["rating"]["score"] == 4
        wrong = await mcp.call_tool(
            "check_listing", {"url": "https://elsewhere.example/1", "tenant": "alice"}
        )
        assert wrong.is_error and "is not a listing" in str(wrong.content)
        # the log
        logs = await call(mcp, "get_logs", since="1h")
        messages = [r["message"] for r in logs["records"]]
        assert any("bob paused through MCP" in m for m in messages)
        assert "sk-very-secret" not in str(logs)


async def test_search_now_is_rate_limited(
    running: Running, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(mcp_server.RATE_LIMITS, "search_now", (2, 300.0))
    async with client(running) as mcp:
        for _ in range(2):
            assert not (await mcp.call_tool("search_now", {"tenant": "alice"})).is_error
        limited = await mcp.call_tool("search_now", {"tenant": "alice"})
        assert limited.is_error and data(limited)["retry_after"] > 0
    # another session has its own limit
    async with client(running) as mcp:
        assert not (await mcp.call_tool("search_now", {"tenant": "bob"})).is_error


async def test_configuring_a_tenant_reaches_the_monitor(running: Running, alice: Path) -> None:
    engine = running.engine
    version = engine.tenants["alice"].version
    asked = Asked("yes")
    async with client(running, asked=asked) as mcp:
        listed = await call(mcp, "list_sections", tenant="alice")
        assert listed["file"] == str(alice)
        drafted = await call(
            mcp, "update_section", tenant="alice", section="item.bike", values={"max_price": 70}
        )
        assert drafted["ok"], drafted
        # the base config, by default, is another file with nothing drafted
        assert (await call(mcp, "save"))["message"] == "There is no unsaved change."
        saved = await call(mcp, "save", tenant="alice")
        assert saved["saved"], saved
        assert "+max_price = 70" in asked.messages[0]
        unknown = await mcp.call_tool("list_sections", {"tenant": "carol"})
        assert unknown.is_error and "no tenant carol" in str(unknown.content)
    assert "max_price = 70" in alice.read_text()
    # the engine read it at once
    assert engine.tenants["alice"].version != version


async def test_the_2026_protocol_over_http(running: Running) -> None:
    async with client(running, mode="auto") as mcp:
        status = await call(mcp, "monitor_status")
        assert [t["name"] for t in status["tenants"]] == ["alice", "bob"]
        assert (await call(mcp, "list_sections"))["editing"] == "the base config"


async def test_a_request_of_another_kind_without_the_token_is_refused() -> None:
    from aimm_mcp.http import BearerAuth

    reached: List[str] = []

    async def inner(scope: Any, receive: Any, send: Any) -> None:
        reached.append(scope["type"])

    sent: List[Any] = []

    async def send(message: Any) -> None:
        sent.append(message)

    async def receive() -> Any:
        return {}

    guard = BearerAuth(inner, "s3cret")
    await guard({"type": "websocket", "headers": []}, receive, send)
    assert reached == [] and sent == [{"type": "websocket.close", "code": 1008}]
    await guard(
        {"type": "websocket", "headers": [(b"authorization", b"Bearer s3cret")]}, receive, send
    )
    await guard({"type": "lifespan"}, receive, send)
    assert reached == ["websocket", "lifespan"]
