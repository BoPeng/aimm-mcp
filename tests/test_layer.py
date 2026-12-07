"""``aimm mcp --config FILE``: the tools edit your file; config.toml under it is only read."""

from __future__ import annotations

from pathlib import Path

import pytest
from aimm_core.cli import parser
from aimm_core.evaluations import EvaluationRecord, iter_evaluations, record_evaluation
from aimm_core.store import open_storage, storage_section
from aimm_core.testing import demo_listing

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


@pytest.mark.parametrize("in_base", ["", '[storage.sqlite]\npath = "shared.db"\n'])
def test_your_files_storage_and_settings_are_read(files: Path, in_base: str) -> None:
    (files / "config.toml").write_text(BASE + in_base)
    (files / "mine.toml").write_text(
        '[storage.sqlite]\npath = "custom.db"\n[monitor]\nevaluation_history_days = 7\n'
    )
    # where aimm run, with your file over the base, keeps them
    store = open_storage(storage_section("sqlite", {"path": str(files / "custom.db")}))
    record = EvaluationRecord.from_listing(demo_listing("1"), item="bike", stage="notified")
    record_evaluation(store.scope("mine"), record)
    store.close()
    backend = FileBackend(files / "config.toml", layer=files / "mine.toml")
    try:
        view = backend.tenants()["mine"]
        assert [r.id for r in iter_evaluations(view.store)] == ["1"]
        assert view.days == 7
    finally:
        backend.close()


def test_the_command_takes_your_file() -> None:
    args = parser().parse_args(["mcp", "--config", "mine.toml"])
    assert args.layer == Path("mine.toml") and args.path is None
