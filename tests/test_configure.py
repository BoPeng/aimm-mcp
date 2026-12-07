"""The configure tools over MCP (stdio mode's server, through the SDK's in-memory client)."""

from __future__ import annotations

from pathlib import Path

import pytest
from aimm_configure import TOOLS
from aimm_configure.files import HIDDEN
from mcp_types import Tool

from .conftest import BASE, TENANT, Asked, LookupAI, PingChannel, call, connect, stdio_server

ITEM = {"search_phrases": ["iphone 13"], "max_price": 300}
MODES = ["legacy", "auto"]  # the handshake protocol, and the 2026-07-28 one


async def test_the_tools_and_their_schemas(base: Path) -> None:
    async with connect(stdio_server(base)) as client:
        assert "never confirm on your own" in (client.instructions or "")
        tools = {t.name: t for t in (await client.list_tools()).tools}
    names = set(tools)
    assert {n for n in TOOLS if n != "finish"} <= names and "finish" not in names
    assert {"list_evaluations", "get_listing", "preview_digest"} <= names
    # the plugins' tools, named for MCP clients
    assert {"lookup_list_models", "ping_send_test"} <= names
    assert all(c.isalnum() or c in "_-" for n in names for c in n)
    # stdio mode has no monitor tools, and no tenant argument
    assert "search_now" not in names and "monitor_status" not in names
    assert all("tenant" not in t.input_schema["properties"] for t in tools.values())
    # descriptions and arguments come from aimm-configure's TOOLS
    update = tools["update_section"]
    assert update.description == TOOLS["update_section"][0]
    assert update.input_schema["required"] == ["section"]
    assert "object" in str(update.input_schema["properties"]["values"])
    assert tools["guide"].input_schema["properties"]["kind"]["description"] == (
        TOOLS["guide"][1]["kind"]
    )
    assert "confirmed" in tools["save"].input_schema["properties"]
    assert "confirmed" in tools["ping_send_test"].input_schema["properties"]
    assert "confirmed" not in tools["lookup_list_models"].input_schema["properties"]
    # read tools are read-only; saving, and a tool that acts, are not
    assert hint(tools["list_sections"]) is True
    assert hint(tools["list_evaluations"]) is True
    assert hint(tools["save"]) is False
    assert hint(tools["ping_send_test"]) is False
    assert hint(tools["lookup_list_models"]) is True


def hint(tool: Tool) -> bool | None:
    assert tool.annotations is not None
    return tool.annotations.read_only_hint


@pytest.mark.parametrize("mode", MODES)
async def test_save_returns_the_diff_until_confirmed(base: Path, mode: str) -> None:
    async with connect(stdio_server(base), mode) as client:
        listed = await call(client, "list_sections")
        assert listed["file"] == str(base) and listed["editing"] == "the base config"
        assert "sk-very-secret" not in str(listed)
        guide = await call(client, "guide", kind="item")
        assert any(o["name"] == "search_phrases" for o in guide["options"])
        drafted = await call(client, "update_section", section="item.phone", values=ITEM)
        assert drafted["ok"], drafted
        assert base.read_text() == BASE  # nothing written yet
        # confirmed before the user saw the diff: not used
        early = await call(client, "save", confirmed=True)
        assert early["confirm_required"] and "confirmed was not used" in early["note"]
        assert base.read_text() == BASE
        shown = await call(client, "save")
        assert shown["confirm_required"] and not shown["saved"]
        assert '+search_phrases = ["iphone 13"]' in shown["diff"]
        assert "sk-very-secret" not in shown["diff"]
        saved = await call(client, "save", confirmed=True)
        assert saved["saved"], saved
        assert '[item.phone]\nsearch_phrases = ["iphone 13"]\nmax_price = 300\n' in (
            base.read_text()
        )
        assert base.read_text().startswith(BASE)  # comments and sections kept
        assert (await call(client, "check"))["valid"]


async def test_a_changed_draft_needs_its_diff_shown_again(base: Path) -> None:
    async with connect(stdio_server(base)) as client:
        await call(client, "update_section", section="item.phone", values=ITEM)
        await call(client, "save")
        await call(client, "update_section", section="item.phone", values={"max_price": 250})
        again = await call(client, "save", confirmed=True)
        assert again["confirm_required"] and "max_price = 250" in again["diff"]
        assert base.read_text() == BASE


@pytest.mark.parametrize("mode", MODES)
async def test_with_elicitation_the_user_is_asked_with_the_diff(base: Path, mode: str) -> None:
    asked = Asked("decline", "no", "yes")
    async with connect(stdio_server(base), mode, asked) as client:
        await call(client, "update_section", section="item.phone", values=ITEM)
        # confirmed true does not skip the question
        declined = await call(client, "save", confirmed=True)
        assert declined["declined"] and base.read_text() == BASE
        assert "+max_price = 300" in asked.messages[0]
        assert str(base) in asked.messages[0]
        unticked = await call(client, "save")
        assert unticked["declined"] and base.read_text() == BASE
        saved = await call(client, "save")
        assert saved["saved"], saved
        assert "[item.phone]" in base.read_text()
    assert asked.answers == []


async def test_a_tenants_file_over_the_base(base: Path, alice: Path) -> None:
    async with connect(stdio_server(base, alice)) as client:
        listed = await call(client, "list_sections")
        assert listed["file"] == str(alice)
        assert listed["this_file_may_set"] == ["item", "user", "marketplace"]
        # a locked key, a secret, a kind the base does not allow
        locked = await client.call_tool(
            "update_section", {"section": "marketplace.demo", "values": {"category": "x"}}
        )
        assert locked.is_error and "locks" in str(locked.content)
        assert (await call(client, "check"))["valid"]
        secret = await client.call_tool(
            "update_section",
            {"section": "item.bike", "values": {"api_key": "${KEY}"}},
        )
        assert secret.is_error and "secret" in str(secret.content)
        kind = await client.call_tool(
            "update_section", {"section": "ai.mine", "values": {"provider": "demo"}}
        )
        assert kind.is_error and "may not set" in str(kind.content)
        # what it may set
        assert (
            await call(client, "update_section", section="item.bike", values={"max_price": 90})
        )["ok"]
        await call(client, "save")
        assert (await call(client, "save", confirmed=True))["saved"]
    assert "max_price = 90" in alice.read_text()
    assert base.read_text() == BASE  # the base is never written


async def test_a_plugin_tool_through_mcp(base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOOKUP_KEY", "lk-very-secret-value")
    base.write_text(BASE + '\n[ai.local]\nprovider = "lookup"\napi_key = "${LOOKUP_KEY}"\n')
    async with connect(stdio_server(base)) as client:
        models = await call(client, "lookup_list_models", section="ai.local", match="ll")
        assert models["models"] == ["llama3.2"]
        # the tool had the key; the client does not see it
        assert LookupAI.calls[0]["api_key"] == "lk-very-secret-value"
        assert models["api_key"] == HIDDEN and "lk-very-secret" not in str(models)
        unknown = await client.call_tool("lookup_list_models", {"section": "ai.nosuch"})
        assert unknown.is_error and "There is no [ai.nosuch] section" in str(unknown.content)


async def test_a_plugin_tool_that_acts_asks_first(base: Path, alice: Path) -> None:
    async with connect(stdio_server(base, alice)) as client:
        early = await call(client, "ping_send_test", confirmed=True)
        assert early["confirm_required"] and PingChannel.pings == []
        assert early["question"] == "Send a test message to your address?"
        sent = await call(client, "ping_send_test", confirmed=True)
        assert sent["sent_to"] == "alice"
        assert PingChannel.pings == ["alice"]
        # asked again for the next one
        assert (await call(client, "ping_send_test", confirmed=True))["confirm_required"]
    asked = Asked("decline", "yes")
    async with connect(stdio_server(base, alice), "auto", asked) as client:
        assert (await call(client, "ping_send_test"))["declined"]
        assert (await call(client, "ping_send_test"))["sent_to"] == "alice"
    assert asked.messages == ["Send a test message to your address?"] * 2
    assert len(PingChannel.pings) == 2


async def test_a_file_changed_on_disk(base: Path) -> None:
    async with connect(stdio_server(base)) as client:
        await call(client, "list_sections")
        # edited by hand, with nothing drafted: the tools see it
        base.write_text(BASE + '\n[item.tv]\nsearch_phrases = "tv"\n')
        listed = await call(client, "list_sections")
        assert "item.tv" in [s["section"] for s in listed["sections"]]
        # edited by hand while a change is drafted: save refuses to overwrite it
        await call(client, "update_section", section="item.phone", values=ITEM)
        base.write_text(BASE + '\n[item.radio]\nsearch_phrases = "radio"\n')
        refused = await client.call_tool("save", {"confirmed": True})
        assert refused.is_error and "changed on disk" in str(refused.content)
        assert "[item.phone]" not in base.read_text()
        await call(client, "discard")
        listed = await call(client, "list_sections")
        assert "item.radio" in [s["section"] for s in listed["sections"]]


async def test_errors_are_tool_errors(base: Path) -> None:
    async with connect(stdio_server(base)) as client:
        found = await client.call_tool("show_section", {"section": "nosuch.x"})
        assert found.is_error and "There are no [nosuch] sections" in str(found.content)
        found = await client.call_tool("guide", {})
        assert found.is_error  # kind is required


def test_the_tenant_files_are_left_alone(alice: Path) -> None:
    assert alice.read_text() == TENANT
