"""``aimm mcp --config FILE``: the tools edit your file; config.toml under it is only read."""

from __future__ import annotations

from pathlib import Path

import pytest
from aimm_core.cli import parser

from aimm_mcp.backends import FileBackend
from aimm_mcp.server import AimmServer, Session

BASE = "[user]\n"


@pytest.fixture
def files(tmp_path: Path) -> Path:
    (tmp_path / "config.toml").write_text(BASE)
    (tmp_path / "mine.toml").write_text("")
    return tmp_path


async def test_the_tools_edit_your_file(files: Path) -> None:
    base, mine = files / "config.toml", files / "mine.toml"
    backend = FileBackend(base, layer=mine)
    server = AimmServer(backend)
    try:
        # the account is named after the file, and so is its database
        assert backend.tenant == "mine"
        assert server.target(None) == (mine, base) == server.target("mine")
        with pytest.raises(ValueError, match="one account"):
            server.target("alice")
        tools = server.config_tools(Session(), None)
        assert tools.layer and tools.base_path == base
        assert tools.update_section("item.bike", {"search_phrases": "bike"})["ok"]
        assert (await tools.save(confirmed=True))["saved"]
        assert "[item.bike]" in mine.read_text() and base.read_text() == BASE
    finally:
        server.close()


def test_the_command_takes_your_file() -> None:
    args = parser().parse_args(["mcp", "--config", "mine.toml"])
    assert args.layer == Path("mine.toml") and args.path is None
