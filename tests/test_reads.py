"""The read tools, on a store with evaluations recorded through the core (stdio mode)."""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any, Dict, Iterator

import pytest
from ai_marketplace_monitor.cli import DATABASE_NAME
from ai_marketplace_monitor.evaluations import (
    EXCLUDED,
    NOTIFIED,
    REJECTED,
    EvaluationRecord,
    record_evaluation,
    update_evaluation,
)
from ai_marketplace_monitor.store import Store, open_storage, supported_stores
from ai_marketplace_monitor.testing import MemoryStore, demo_listing
from ai_marketplace_monitor.utils import Counter, CounterItem

from aimm_mcp.reads import parse_since

from .conftest import call, connect, stdio_server

NOW = time.time()


@pytest.fixture
def store(base: Path) -> Iterator[Store]:
    """aimm's database next to the base config, with what three searches decided."""
    found = open_storage(None, defaults={"path": str(base.parent / DATABASE_NAME)})
    for tenant, offset in (("default", 0), ("alice", 1)):
        scope = found.scope(tenant)
        decisions = [
            ("1", "Carbon road bike", NOTIFIED, 5, "A great deal.", 600),
            ("2", "Rusty bike", REJECTED, 2, "Too worn.", 7200),
            ("3", "Bike rack", EXCLUDED, None, "", 3 * 86400),
        ]
        for listing_id, title, stage, rating, comment, age in decisions:
            listing = demo_listing(listing_id, title, price=f"${100 + offset}")
            record_evaluation(
                scope,
                EvaluationRecord.from_listing(
                    listing,
                    item="bike",
                    stage=stage,
                    rating=rating,
                    ai_comment=comment,
                    reason="keyword rack" if stage == EXCLUDED else "",
                    now=NOW - age,
                ),
            )
        # the price of the notified listing dropped since
        update_evaluation(scope, "demo", "1", "bike", price="$80", now=NOW - 60)
        Counter(scope).increment(CounterItem.SEARCH_PERFORMED, "bike", 3)
    yield found
    found.close()


async def test_list_evaluations(base: Path, store: Store) -> None:
    async with connect(stdio_server(base)) as client:
        found = await call(client, "list_evaluations")
        assert found["total"] == 3 and found["items"] == ["bike"]
        assert [r["title"] for r in found["records"]] == [
            "Carbon road bike",
            "Rusty bike",
            "Bike rack",
        ]
        record = found["records"][0]
        assert record["tenant"] == "default" and record["rating"] == 5
        assert record["ai_comment"] == "A great deal." and record["price"] == "$80"
        assert "T" in record["time"]  # an ISO time
        rejected = await call(client, "list_evaluations", stage="rejected")
        assert [r["id"] for r in rejected["records"]] == ["2"]
        recent = await call(client, "list_evaluations", since="1d", sort="rating")
        assert [r["id"] for r in recent["records"]] == ["1", "2"]
        assert (await call(client, "list_evaluations", min_rating=3))["total"] == 1
        assert (await call(client, "list_evaluations", text="rusty"))["total"] == 1
        limited = await call(client, "list_evaluations", limit=1)
        assert len(limited["records"]) == 1 and "first 1 of 3" in limited["note"]
        bad = await client.call_tool("list_evaluations", {"stage": "sold"})
        assert bad.is_error and "stage must be one of" in str(bad.content)
        bad = await client.call_tool("list_evaluations", {"since": "yesterday-ish"})
        assert bad.is_error and "is not a time" in str(bad.content)


async def test_a_tenant_reads_its_own(base: Path, alice: Path, store: Store) -> None:
    async with connect(stdio_server(base, alice)) as client:
        found = await call(client, "list_evaluations")
        assert {r["tenant"] for r in found["records"]} == {"alice"}
        assert found["records"][1]["price"] == "$101"


async def test_get_listing_with_its_price_history(base: Path, store: Store) -> None:
    async with connect(stdio_server(base)) as client:
        found = await call(client, "get_listing", marketplace="demo", id="1")
        [entry] = found["found"]
        assert entry["stage"] == NOTIFIED and entry["item"] == "bike"
        history = entry["price_history"]
        assert history["price"] == "$80" and history["previous_price"] == "$100"
        assert history["price_changed"] is not None
        # by URL, and for an item
        by_url = await call(
            client,
            "get_listing",
            marketplace="demo",
            id="https://demo.example/item/2",
            item="bike",
        )
        assert by_url["found"][0]["title"] == "Rusty bike"
        missing = await call(client, "get_listing", marketplace="demo", id="99")
        assert missing["found"] == [] and "no evaluation" in missing["message"]


async def test_preview_digest(base: Path, store: Store) -> None:
    async with connect(stdio_server(base)) as client:
        digest = await call(client, "preview_digest")
        assert digest["matches"] == 1 and "nothing was sent" in digest["note"]
        assert "Carbon road bike" in digest["text"] and "Rusty bike" in digest["text"]
        assert "Bike rack" not in digest["text"]  # three days ago
        longer = await call(client, "preview_digest", since="4d")
        assert longer["evaluated"] == 3


async def test_before_aimm_ran_there_is_nothing_to_read(base: Path) -> None:
    async with connect(stdio_server(base)) as client:
        found = await call(client, "list_evaluations")
        assert found["total"] == 0 and "no listings yet" in found["note"]
        assert "nothing to digest" in (await call(client, "preview_digest"))["message"]
    # and no database was made
    assert not (base.parent / DATABASE_NAME).exists()


def test_parse_since() -> None:
    assert parse_since("2h", now=10_000) == 10_000 - 7200
    assert parse_since("7d", now=1_000_000) == 1_000_000 - 7 * 86400
    assert parse_since("1700000000") == 1_700_000_000
    assert parse_since(None) is None
    assert parse_since("2026-10-19") == pytest.approx(
        time.mktime(time.strptime("2026-10-19", "%Y-%m-%d"))
    )
    with pytest.raises(ValueError, match="not a time"):
        parse_since("soon")


class EnvironmentStore(MemoryStore):
    """A store the environment sets up, as a database plugin would be."""

    @classmethod
    def environment_options(cls) -> Dict[str, Any] | None:
        return {} if os.environ.get("AIMM_TEST_STORE") else None


async def test_the_store_is_the_one_the_engine_would_use(
    base: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(supported_stores, "fromenv", EnvironmentStore)
    monkeypatch.setenv("AIMM_TEST_STORE", "1")
    server = stdio_server(base)
    [view] = server.backend.tenants().values()
    assert isinstance(view.store.store, EnvironmentStore)
    assert not (base.parent / DATABASE_NAME).exists()
    server.close()
