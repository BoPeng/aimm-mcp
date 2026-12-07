"""The monitor tools (HTTP mode): status, pausing, searching, checking a listing, the log.

They run in the engine's asyncio loop. ``search_now`` only moves a scheduled search forward,
and ``check_listing`` runs the pipeline through the engine (``engine.pipeline.check_listing``,
as ``aimm check`` does), so neither drives a marketplace's browser from the MCP request.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Dict, List

from ai_marketplace_monitor.cli import versions
from ai_marketplace_monitor.engine import Engine, check_listing

from .logs import LogSource, clean
from .reads import parse_since

__all__ = ["check", "logs", "status"]

DEFAULT_LOG_LIMIT = 100
MAX_LOG_LIMIT = 1000


def _iso(value: float | None) -> str | None:
    return None if value is None else datetime.fromtimestamp(value).isoformat(timespec="seconds")


def tenant_status(engine: Engine, name: str) -> Dict[str, Any]:
    tenant = engine.tenants.get(name)
    error = engine.errors.get(name)
    status: Dict[str, Any] = {
        "name": name,
        "running": tenant is not None,
        "paused": tenant is not None and tenant.control.is_paused(),
    }
    if error:
        status["error"] = clean(error[1])
    if tenant is None:
        return status
    runs = []
    for timer in engine.schedule.timers(name):
        due = engine.schedule.due_time(timer.key)
        runs.append({"timer": timer.name, "kind": timer.kind, "next_run": _iso(due)})
    runs.sort(key=lambda r: (r["next_run"] is None, r["next_run"] or ""))
    status.update(
        items=list(tenant.config.item_targets),
        marketplaces=list(tenant.marketplaces),
        user=tenant.user is not None,
        next_runs=runs,
    )
    return status


def status(engine: Engine) -> Dict[str, Any]:
    """Paused or not, each tenant's items, marketplaces and next runs, errors, versions."""
    names = dict.fromkeys(engine.tenants)
    names.update(dict.fromkeys(n for n in engine.errors if n != "base"))
    base_error = engine.errors.get("base")
    result: Dict[str, Any] = {
        "paused": engine.control.is_paused(),
        "tenants": [tenant_status(engine, n) for n in names],
        "versions": dict(versions()),
    }
    if base_error:
        result["base_config_error"] = clean(base_error[1])
    return result


async def check(engine: Engine, tenant_name: str, url: str, item: str | None) -> Dict[str, Any]:
    """What aimm would decide about a listing for an item, as ``aimm check`` says."""
    tenant = engine.tenants[tenant_name]
    items = list(tenant.config.item_targets)
    if item is None:
        if len(items) != 1:
            raise ValueError(f"Name the item to check it for: one of {', '.join(items)}.")
        item = items[0]
    if item not in tenant.config.item_targets:
        raise ValueError(f"There is no item {item}; the items are {', '.join(items)}.")
    found = [
        (name, handle)
        for name, handle in tenant.marketplaces.items()
        if name in tenant.config.item_targets[item] and handle.instance.listing_id(url)
    ]
    if not found:
        raise ValueError(f"{url} is not a listing of a marketplace {item} is searched in.")
    name, handle = found[0]
    listing_url = handle.instance.listing_url(handle.instance.listing_id(url))
    result = await check_listing(engine, tenant, listing_url, item, name)
    listing = result.listing
    rating = result.rating
    return {
        "tenant": tenant_name,
        "item": item,
        "marketplace": name,
        "listing": {
            "url": listing_url,
            "id": listing.id,
            "title": listing.title,
            "price": listing.price,
            "location": listing.location,
            "seller": listing.seller,
            "condition": listing.condition,
            "description": listing.description[:2000],
        },
        "from_cache": result.from_cache,
        "excluded": result.excluded,
        "rating": {
            "score": rating.score,
            "conclusion": rating.conclusion,
            "comment": rating.comment,
            "by": rating.name,
        },
        "threshold": result.threshold,
        "decision": result.decision,
        "note": "Nothing was recorded or sent.",
    }


def logs(
    source: LogSource,
    since: Any = None,
    level: str | None = None,
    limit: int | None = None,
    tenant: str | None = None,
) -> Dict[str, Any]:
    """The recent log records, oldest first."""
    min_level = 0
    if level:
        found = logging.getLevelName(level.strip().upper())
        if not isinstance(found, int):
            raise ValueError("level is one of DEBUG, INFO, WARNING, ERROR, CRITICAL.")
        min_level = found
    start = parse_since(since)
    limit = DEFAULT_LOG_LIMIT if limit is None else max(1, min(int(limit), MAX_LOG_LIMIT))
    records = [
        r
        for r in source.snapshot(min_level=min_level, tenant=tenant)
        if start is None or r.get("time", 0) >= start
    ]
    shown: List[Dict[str, Any]] = []
    for r in records[-limit:]:
        entry = {
            "time": _iso(r.get("time")),
            "level": r.get("level"),
            "tenant": r.get("tenant"),
            "message": clean(str(r.get("message", ""))),
        }
        if r.get("exc_text"):
            entry["exception"] = clean(str(r["exc_text"]))
        shown.append(entry)
    return {"records": shown, "total": len(records)}
