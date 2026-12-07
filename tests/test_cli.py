"""``aimm mcp`` on the command line, and one real stdio session with it."""

from __future__ import annotations

import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx2
import pytest
from ai_marketplace_monitor import cli
from mcp import Client, StdioServerParameters

from .conftest import BASE, call
from .test_http import ACCEPT, INITIALIZE


def test_the_command_is_added_to_aimm(capsys: pytest.CaptureFixture) -> None:
    with pytest.raises(SystemExit):
        cli.main(["mcp", "--help"])
    out = capsys.readouterr().out
    assert "--http" in out and "claude mcp add aimm -- aimm mcp" in out


def test_stdio_edits_one_file(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    files = [str(tmp_path / "a.toml"), str(tmp_path / "b.toml")]
    assert cli.main(["mcp", "-r", str(tmp_path), *files]) == 1
    assert "edits one file" in capsys.readouterr().err


async def test_a_real_stdio_session(base: Path) -> None:
    """``aimm mcp`` as a client starts it: stdout carries only the protocol."""
    aimm = Path(sys.executable).parent / "aimm"
    env = {
        "HOME": os.environ["HOME"],
        "AIMM_HOME": os.environ["AIMM_HOME"],
        "PATH": os.environ.get("PATH", ""),
        "AIMM_LOG_LEVEL": "DEBUG",  # logs go to stderr, never to stdout
    }
    params = StdioServerParameters(command=str(aimm), args=["mcp", "-r", str(base), "-v"], env=env)
    async with Client(params, mode="legacy") as client:
        names = {t.name for t in (await client.list_tools()).tools}
        assert {"list_sections", "update_section", "save", "list_evaluations"} <= names
        assert "search_now" not in names
        listed = await call(client, "list_sections")
        assert listed["file"] == str(base)
        assert "sk-very-secret" not in str(listed)
    assert base.read_text() == BASE
    # the log file is next to the base config
    assert (base.parent / "ai-marketplace-monitor.log").exists()


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_aimm_mcp_http_runs_the_monitor_with_the_server(base: Path) -> None:
    """``aimm mcp --http``: /mcp behind the token, and a clean stop on SIGINT."""
    port = _free_port()
    aimm = Path(sys.executable).parent / "aimm"
    env = {**os.environ, "COLUMNS": "200"}
    base.write_text("[monitor]\n")
    process = subprocess.Popen(
        [str(aimm), "mcp", "--http", "-r", str(base), "--port", str(port)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    url = f"http://127.0.0.1:{port}/mcp"
    token_file = Path(os.environ["AIMM_HOME"]) / "mcp-token"
    try:
        deadline = time.time() + 30
        while True:
            try:
                refused = httpx2.post(url, json=INITIALIZE, headers=ACCEPT, timeout=1)
                break
            except httpx2.TransportError:
                if time.time() > deadline or process.poll() is not None:
                    raise
                time.sleep(0.2)
        assert refused.status_code == 401
        token = token_file.read_text().strip()
        opened = httpx2.post(
            url, json=INITIALIZE, headers={**ACCEPT, "Authorization": f"Bearer {token}"}, timeout=5
        )
        assert opened.status_code == 200 and "mcp-session-id" in opened.headers
    finally:
        process.send_signal(signal.SIGINT)
        output, _ = process.communicate(timeout=30)
    assert process.returncode == 0, output
    assert f"The MCP server is at {url}" in output and str(token_file) in output
    assert token not in output and "Traceback" not in output
