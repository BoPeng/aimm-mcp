"""Fixtures: the core's demo providers, plugin tools, temp config files and an MCP client."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator, ClassVar, Dict, List

import pytest
from ai_marketplace_monitor.ai import supported_ai_backends
from ai_marketplace_monitor.channels import supported_channels
from ai_marketplace_monitor.testing import DemoAI, DemoChannel, install_demo_providers
from mcp import Client
from mcp_types import CallToolResult, ElicitResult

from aimm_mcp.backends import FileBackend
from aimm_mcp.server import AimmServer

BASE = """\
# the base config
[monitor]
tenant_sections = ["item", "user", "marketplace"]
locked_keys = ["marketplace.demo.category"]

[marketplace.demo]
# where to search
search_city = "houston"

[ai.demo]
api_key = "sk-very-secret-key-1234"

[notification.ping]
demo_token = "${PING_TOKEN}"
"""

TENANT = """\
[item.bike]
search_phrases = "bike"

[user]
demo_chat = "alice"
"""


class LookupAI(DemoAI):
    """An AI service whose tool looks something up (and sees the section's key)."""

    calls: ClassVar[List[Dict[str, Any]]] = []

    @classmethod
    def configure_tools(cls, provider: str) -> List[Dict[str, Any]]:
        def list_models(section: Dict[str, Any], match: str = "") -> Dict[str, Any]:
            LookupAI.calls.append(dict(section))
            return {
                "models": [m for m in ("llama3.2", "qwen3") if match in m],
                "api_key": section.get("api_key"),
            }

        return [
            {
                "name": "list_models",
                "help": "The models of the server.",
                "args": {"match": "(optional) part of a name"},
                "run": list_models,
            }
        ]


class PingChannel(DemoChannel):
    """A channel whose tool sends a message, so aimm asks the user first."""

    pings: ClassVar[List[str]] = []

    @classmethod
    def configure_tools(cls, provider: str) -> List[Dict[str, Any]]:
        def send_test(section: Dict[str, Any]) -> Dict[str, Any]:
            PingChannel.pings.append(str(section.get("demo_chat")))
            return {"sent_to": section.get("demo_chat")}

        return [
            {
                "name": "send_test",
                "help": "Send a test message.",
                "run": send_test,
                "confirm": "Send a test message to your address?",
            }
        ]


@pytest.fixture(autouse=True)
def providers(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    install_demo_providers(monkeypatch)
    monkeypatch.setitem(supported_ai_backends, "lookup", LookupAI)
    monkeypatch.setitem(supported_channels, "ping", PingChannel)
    monkeypatch.setattr(LookupAI, "calls", [])
    monkeypatch.setattr(PingChannel, "pings", [])
    # never the real home or ~/.ai-marketplace-monitor
    monkeypatch.setenv("HOME", str(tmp_path / "user"))
    monkeypatch.setenv("AIMM_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("PING_TOKEN", "pt-secret-value")
    monkeypatch.delenv("AIMM_LOG_LEVEL", raising=False)


@pytest.fixture
def base(tmp_path: Path) -> Path:
    path = tmp_path / "config" / "config.toml"
    path.parent.mkdir()
    path.write_text(BASE)
    return path


@pytest.fixture
def alice(base: Path) -> Path:
    path = base.parent / "alice.toml"
    path.write_text(TENANT)
    return path


def stdio_server(base: Path, file: Path | None = None) -> AimmServer:
    """The server ``aimm mcp [FILE]`` serves, in this process."""
    return AimmServer(FileBackend(base, file), file=file)


class Asked:
    """An elicitation callback that answers from a list, and records what it was asked."""

    def __init__(self, *answers: str) -> None:
        # "yes", "no" (accepted, unticked), "decline" or "cancel"
        self.answers = list(answers)
        self.messages: List[str] = []

    async def __call__(self, context: Any, params: Any) -> ElicitResult:
        self.messages.append(params.message)
        answer = self.answers.pop(0)
        if answer == "decline":
            return ElicitResult(action="decline")
        if answer == "cancel":
            return ElicitResult(action="cancel")
        return ElicitResult(action="accept", content={"confirm": answer == "yes"})


@asynccontextmanager
async def connect(
    server: AimmServer, mode: str = "legacy", asked: Asked | None = None
) -> AsyncIterator[Client]:
    """An in-memory client of the server; ``asked`` answers elicitations (none: unsupported)."""
    try:
        async with Client(server.mcp, mode=mode, elicitation_callback=asked) as client:
            yield client
    finally:
        server.close()


def data(found: CallToolResult) -> Dict[str, Any]:
    """The data of a tool's result (its JSON text)."""
    text = found.content[0].text  # type: ignore[union-attr]
    value = json.loads(text)
    assert value == found.structured_content
    return value


async def call(client: Client, tool: str, **args: Any) -> Dict[str, Any]:
    return data(await client.call_tool(tool, args))
