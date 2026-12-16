"""Owner-only Hub dashboard snapshot, independent of the admission capacity cache."""

from __future__ import annotations

import asyncio
import re
import sqlite3
import time
from contextlib import closing
from pathlib import Path

import httpx

from app import db
from app.hub_pool import PROVIDERS
from app.hub_relay import relay_base_url
from app.secret_mask import mask_secrets

_lock = asyncio.Lock()
_snapshot: dict | None = None
_expires = 0.0

# Only compact identifiers, plan names and window descriptors are public. Free-form
# relay errors can contain account names, request dumps or paths even after masking.
_PRIVATE = re.compile(
    r"token|cookie|secret|password|credential|bearer|api[_-]?key|authorization|"
    r"\b(?:sk-|gh[pousr]_|github_pat_|ya29\.|AIza|eyJ[A-Za-z0-9_-]+\.|basic\s|user\b|email\b)|"
    r"%[0-9a-f]{2}", re.I
)


def _text(value: object) -> str | None:
    if (isinstance(value, str) and re.fullmatch(r"[\w .:+()&%-]{1,100}", value)
            and not _PRIVATE.search(value)):
        return value.strip() or None
    return None


def _error(value: object) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    masked = mask_secrets(value)
    if masked != value or _PRIVATE.search(masked) or re.search(r"[@/\\=]", masked):
        return "Unavailable"
    return _text(masked[:100]) or "Unavailable"


def _number(value: object) -> float | None:
    if type(value) in (float, int) and abs(value) <= 1e308:
        return float(value)
    return None


def _spend() -> dict:
    # turn_usage timestamps can be ISO 8601 with 'T' or SQLite UTC with a space.
    # Bound the indexed ts range first, then compare normalized instants.
    day = {"turns": 0, "cost_usd": 0.0}
    week = day.copy()
    models, projects = {}, {}
    try:
        uri = Path(db.DB_PATH).absolute().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=2)) as conn:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(turn_usage)")}
            # Hub subscription history may contain API-equivalent estimates.
            # Older schemas without billing labels retain their recorded amounts.
            billed = (
                "CASE WHEN billing_mode IN ('free', 'subscription') THEN 0.0 ELSE cost_usd END"
                if "billing_mode" in columns else "cost_usd"
            )
            rows = conn.execute(f"""
                SELECT model, scope, COUNT(*), TOTAL({billed}),
                       COUNT(*) FILTER (WHERE datetime(ts) >= datetime('now', '-24 hours')),
                       TOTAL({billed}) FILTER (WHERE datetime(ts) >= datetime('now', '-24 hours'))
                FROM turn_usage
                WHERE ts >= date('now', '-7 days') AND datetime(ts) >= datetime('now', '-7 days')
                  AND model LIKE 'hub-%'
                GROUP BY model, scope
            """).fetchall()
    except sqlite3.Error:
        rows = []

    for model, scope, turns, cost, turns_day, cost_day in rows:
        day["turns"] += turns_day
        day["cost_usd"] += _number(cost_day) or 0.0
        week["turns"] += turns
        week["cost_usd"] += _number(cost) or 0.0
        project = Path(scope).name if isinstance(scope, str) else ""
        for groups, key, name in ((models, "model", model), (projects, "project", project)):
            name = _text(name) or "—"
            item = groups.setdefault(name, {key: name, "turns": 0, "cost_usd": 0.0})
            item["turns"] += turns
            item["cost_usd"] += _number(cost) or 0.0

    def ranked(groups, key):
        return sorted(groups.values(), key=lambda row: (-row["cost_usd"], -row["turns"], row[key]))

    return {"last_24h": day, "last_7d": week, "by_model_7d": ranked(models, "model"),
            "by_project_7d": ranked(projects, "project")}


def _objects(items: object) -> list[dict]:
    return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []


def _provider(name: str, block: dict) -> dict:
    active_id = _text(block.get("active_id"))
    slots = []
    for account in _objects(block.get("ids")):
        ident = _text(account.get("id"))
        if not ident:
            continue
        slots.append({
            "id": ident,
            "active": ident == active_id,
            "plan": _text(account.get("plan")),
            "error": _error(account.get("error")),
            "rejected": account.get("rejected") is True,
            "cooldown_until": _text(account.get("cooldown_until")),
            "windows": [{
                "label": _text(window.get("label")),
                "kind": _text(window.get("kind")),
                "used_pct": _number(window.get("used_pct")),
                "resets_at": _text(window.get("resets_at")),
                "window_minutes": _number(window.get("window_minutes")),
            } for window in _objects(account.get("windows"))],
        })
    return {"provider": name, "active_id": active_id, "slots": slots}


async def _pools() -> dict:
    unavailable = {"available": False, "reason": "unreachable", "providers": {}}
    try:
        async with httpx.AsyncClient(trust_env=False, timeout=5) as client:
            response = await client.get(f"{relay_base_url()}/relay/limits")
        if response.status_code != 200:
            return unavailable
        raw = response.json()
    except (httpx.HTTPError, httpx.InvalidURL, OSError, ValueError, RecursionError):
        return unavailable
    blocks = raw.get("providers") if isinstance(raw, dict) else None
    if not isinstance(blocks, dict):
        return unavailable
    providers = {name: _provider(name, blocks[name]) for name in PROVIDERS
                 if isinstance(blocks.get(name), dict)}
    return {"available": True, "providers": providers} if providers else unavailable


async def get_hub_usage() -> dict:
    global _snapshot, _expires
    async with _lock:
        if _snapshot is None or time.monotonic() >= _expires:
            spend, pools = await asyncio.gather(asyncio.to_thread(_spend), _pools())
            _snapshot = {"spend": spend, "pools": pools}
            _expires = time.monotonic() + (45 if pools["available"] else 20)
        return _snapshot
