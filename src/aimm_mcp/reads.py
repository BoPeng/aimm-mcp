"""The read tools: what aimm decided about the listings it evaluated, and the digest.

They read the tenants' evaluations in the store (``iter_evaluations``) and compose the digest
(``compose_digest``) without sending it, so they work without a running monitor.
"""

from __future__ import annotations

import re
import time
from datetime import datetime
from typing import Any, Dict, Iterable, List, Mapping

from ai_marketplace_monitor.digest import compose_digest, render_full_digest
from ai_marketplace_monitor.evaluations import (
    EXCLUDED,
    NOTIFIED,
    REJECTED,
    EvaluationRecord,
    iter_evaluations,
)
from ai_marketplace_monitor.marketplaces import supported_marketplaces

from .backends import TenantView

__all__ = [
    "MAX_LIMIT",
    "STAGES",
    "get_listing",
    "list_evaluations",
    "parse_since",
    "preview_digest",
]

STAGES = (EXCLUDED, REJECTED, NOTIFIED)
SORT_KEYS = ("time", "rating")
DEFAULT_LIMIT = 50
MAX_LIMIT = 500
_RELATIVE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([smhdw])\s*$", re.IGNORECASE)
_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 7 * 86400}
# fields of a record that are times (epoch seconds), shown as local ISO times too
_TIMES = ("time", "last_seen", "price_changed", "state_changed", "checked")


def parse_since(value: Any, now: float | None = None) -> float | None:
    """Epoch seconds of ``since``; raises ValueError.

    ``since`` is a duration back from now ("24h", "7d", "30m"), an ISO date or time
    ("2026-10-19", "2026-10-19T08:00"), or epoch seconds.
    """
    if value is None or value == "":
        return None
    now = time.time() if now is None else now
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    text = str(value).strip()
    matched = _RELATIVE.match(text)
    if matched:
        return now - float(matched.group(1)) * _UNITS[matched.group(2).lower()]
    try:
        return float(text)
    except ValueError:
        pass
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        raise ValueError(
            f"since {text!r} is not a time: give e.g. '24h', '7d', '2026-10-19' or "
            "'2026-10-19T08:00'."
        ) from None


def _iso(value: float) -> str | None:
    return datetime.fromtimestamp(value).isoformat(timespec="seconds") if value else None


def plain_record(record: EvaluationRecord, tenant: str) -> Dict[str, Any]:
    """A record as a tool returns it: its fields, with its times as local ISO times."""
    data = record.to_dict()
    for name in _TIMES:
        data[name] = _iso(data[name])
    return {"tenant": tenant, **data}


def _records(tenants: Mapping[str, TenantView], since: float | None) -> List[Any]:
    found = []
    for name, view in tenants.items():
        for record in iter_evaluations(view.store, since=since, days=view.days):
            found.append((name, record))
    return found


def _searchable(record: EvaluationRecord) -> str:
    keys = ("title", "seller", "location", "reason", "ai_comment", "price")
    return " ".join(str(getattr(record, k) or "") for k in keys).lower()


def _select(
    found: Iterable[Any],
    item: str | None,
    stage: str | None,
    min_rating: int | None,
    text: str | None,
    sort: str,
) -> List[Any]:
    needle = (text or "").strip().lower()
    matched = [
        (tenant, r)
        for tenant, r in found
        if (item is None or r.item == item)
        and (stage is None or r.stage == stage)
        and (min_rating is None or (r.rating is not None and r.rating >= min_rating))
        and (not needle or needle in _searchable(r))
    ]
    # newest first; by rating: rated before unrated, best first, newest first among equals
    matched.sort(key=lambda x: x[1].time, reverse=True)
    if sort == "rating":
        matched.sort(key=lambda x: x[1].rating or 0, reverse=True)
        matched.sort(key=lambda x: x[1].rating is None)
    return matched


def list_evaluations(
    tenants: Mapping[str, TenantView],
    *,
    item: str | None = None,
    stage: str | None = None,
    min_rating: int | None = None,
    since: Any = None,
    text: str | None = None,
    sort: str = "time",
    limit: int | None = None,
) -> Dict[str, Any]:
    if stage is not None and stage not in STAGES:
        raise ValueError(f"stage must be one of {', '.join(STAGES)}.")
    if sort not in SORT_KEYS:
        raise ValueError(f"sort must be one of {', '.join(SORT_KEYS)}.")
    if min_rating is not None and not 1 <= min_rating <= 5:
        raise ValueError("min_rating is a rating from 1 to 5.")
    limit = DEFAULT_LIMIT if limit is None else max(1, min(int(limit), MAX_LIMIT))
    found = _records(tenants, parse_since(since))
    matched = _select(found, item, stage, min_rating, text, sort)
    result: Dict[str, Any] = {
        "total": len(matched),
        "records": [plain_record(r, tenant) for tenant, r in matched[:limit]],
        "items": sorted({r.item for _, r in found}),
    }
    if len(matched) > limit:
        result["note"] = f"The first {limit} of {len(matched)}: narrow the search, or raise limit."
    if not tenants:
        result["note"] = "aimm has evaluated no listings yet: it has not run, or found nothing."
    return result


def get_listing(
    tenants: Mapping[str, TenantView],
    marketplace: str,
    listing_id: str,
    item: str | None = None,
) -> Dict[str, Any]:
    """The evaluations of one listing (for each item, and tenant), with its price history."""
    cls = supported_marketplaces.get(marketplace)
    if cls is not None and "/" in listing_id:
        # a URL of the listing
        listing_id = cls.listing_id(listing_id) or listing_id
    found = []
    for name, view in tenants.items():
        for record in iter_evaluations(view.store, item=item, days=view.days):
            if record.marketplace == marketplace and record.id == listing_id:
                entry = plain_record(record, name)
                entry["price_history"] = {
                    "price": record.price,
                    "previous_price": record.previous_price or None,
                    "price_changed": _iso(record.price_changed),
                    "state": record.state,
                    "state_changed": _iso(record.state_changed),
                    "last_seen": _iso(record.last_seen),
                    "status_checked": _iso(record.checked),
                }
                found.append(entry)
    if not found:
        return {
            "found": [],
            "message": f"aimm has no evaluation of listing {listing_id} of {marketplace}"
            + (f" for {item}" if item else "")
            + " (marketplace is the marketplace type of list_evaluations' records).",
        }
    return {"found": found}


def preview_digest(view: TenantView, since: Any = None) -> Dict[str, Any]:
    """The digest the tenant's user would get (by default of the last 24 hours), not sent."""
    start = parse_since(since)
    digest = compose_digest(view.store, since=start, days=view.days, separate=view.separate)
    return {
        "tenant": view.name,
        "title": digest.title,
        "period": digest.period,
        "matches": len(digest.total.notified),
        "evaluated": digest.total.evaluated,
        "text": render_full_digest(digest),
        "note": "A preview: nothing was sent.",
    }
