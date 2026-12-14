"""Owner-only Hub snapshot and its three dashboard entry points (V-1504)."""

import asyncio
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
import threading
import time

from fastapi import FastAPI
import httpx
import pytest
from playwright.sync_api import expect

from app import db, hub_usage
from app.routes import system
from tests.test_frontend import _goto_dashboard, dashboard_browser  # noqa: F401
from tests.test_usage_analytics_frontend import _payload as _analytics_payload
from tests.test_v1328_quota_popover import _mock_usage

PROVIDERS = ("Antigravity", "Claude", "Codex", "Grok")
SHOTS = Path(__file__).resolve().parents[1] / ".orchestra/tasks/V-1504"


def _limits():
    reset = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
    private = dict(email="identity@example.invalid", access_token="discard-me", cookie="discard-me",
                   secret_key="discard-me", extra_field="discard-me", user="discard-me")
    slot = dict(private, id="slot-2", label="discard-me", plan="Max", windows=[
        dict(private, kind="five_hour", label="5h", used_pct=42, resets_at=reset, window_minutes=300),
        dict(private, kind="weekly", label="7d", used_pct=68, resets_at=reset, window_minutes=10080),
    ])
    inactive = dict(private, id="slot-1", error="access_token=discard-me", cooldown_until=reset,
                    rejected=True, windows=[])
    return {"providers": {name.lower(): dict(private, active_id="slot-2", ids=[inactive, slot])
                          for name in PROVIDERS}}


@pytest.fixture
def hub_api(monkeypatch):
    monkeypatch.setattr(system, "is_owner_mode", lambda: True)
    monkeypatch.setattr(hub_usage, "_snapshot", None)
    monkeypatch.setattr(hub_usage, "_lock", asyncio.Lock())
    monkeypatch.setattr(hub_usage, "_expires", 0)
    monkeypatch.setenv("T3_VPS_RELAY_BASE", "http://relay.invalid/")
    app = FastAPI()
    app.include_router(system.router)
    client = httpx.AsyncClient
    calls = []
    response = [httpx.Response(200, json=_limits())]

    def relay(request):
        calls.append(str(request.url))
        if isinstance(response[0], Exception):
            raise response[0]
        return response[0]

    def fake_client(**options):
        assert options == {"trust_env": False, "timeout": 5}
        return client(transport=httpx.MockTransport(relay), **options)

    monkeypatch.setattr(httpx, "AsyncClient", fake_client)

    async def get():
        async with client(transport=httpx.ASGITransport(app=app), base_url="http://test") as browser:
            return await browser.get("/api/usage/hub")

    return get, calls, response


def _seed():
    with closing(sqlite3.connect(db.DB_PATH)) as conn:
        conn.execute("CREATE TABLE turn_usage(ts TEXT, model TEXT, scope TEXT, cost_usd REAL)")
        conn.executemany("INSERT INTO turn_usage VALUES (datetime('now', ?), ?, ?, ?)", [
            ("-2 hours", "hub-gpt-6.3-astra", "/home/demo/orchestra/", 1.25),
            ("-4 hours", "hub-gpt-6.3-astra", "/home/other/orchestra", 2),
            ("-25 hours", "hub-gpt-6.3-astra", "/home/demo/studio-project", 0.25),
            ("-6 days", "hub-gemini-4-neon", "/home/demo/studio-project", 4),
            ("-8 days", "hub-gemini-4-neon", "/home/demo/old", 100),
            ("-1 hour", "gpt-6.3-astra", "/home/demo/local", 50),
        ])
        conn.execute("UPDATE turn_usage SET ts=replace(ts, ' ', 'T') || '+00:00' WHERE cost_usd=0.25")
        conn.commit()


@pytest.mark.asyncio
async def test_hub_owner_cache_and_off_loop_aggregation(hub_api, monkeypatch):
    get, calls, _ = hub_api
    _seed()
    threads = []
    original = hub_usage._spend

    def observed_spend():
        threads.append(threading.get_ident())
        return original()

    monkeypatch.setattr(hub_usage, "_spend", observed_spend)
    first, second = await asyncio.gather(get(), get())
    assert first.status_code == second.status_code == 200
    assert len(threads) == 1 and threads[0] != threading.get_ident()
    assert first.json() == second.json()
    assert first.json()["spend"] == {
        "last_24h": {"turns": 2, "cost_usd": 3.25},
        "last_7d": {"turns": 4, "cost_usd": 7.5},
        "by_model_7d": [{"model": "hub-gemini-4-neon", "turns": 1, "cost_usd": 4.0},
                        {"model": "hub-gpt-6.3-astra", "turns": 3, "cost_usd": 3.5}],
        "by_project_7d": [{"project": "studio-project", "turns": 2, "cost_usd": 4.25},
                          {"project": "orchestra", "turns": 2, "cost_usd": 3.25}],
    }
    assert "/home/" not in first.text
    assert 43 < hub_usage._expires - time.monotonic() <= 45
    assert (await get()).json() == first.json()
    monkeypatch.setattr(system, "is_owner_mode", lambda: False)
    assert (await get()).status_code == 404
    assert calls == ["http://relay.invalid/relay/limits"]


@pytest.mark.asyncio
async def test_hub_whitelist_and_missing_table(hub_api):
    get, _, response = hub_api
    raw = _limits()
    raw["providers"]["unexpected"] = {"user": "discard-me"}
    slots = raw["providers"]["claude"]["ids"]
    slots.append({"id": "identity@example.invalid", "plan": "discard-me"})
    slots[0].update(error="identity@example.invalid /home/demo/private", plan="/home/demo/private",
                    windows=[{"used_pct": float("inf"), "window_minutes": True, "label": "a@b.c"}])
    response[0] = httpx.Response(200, content=json.dumps(raw))
    result = await get()
    assert not db.DB_PATH.exists()
    assert result.json()["spend"]["last_7d"] == {"turns": 0, "cost_usd": 0}
    for secret in ("email", "access_token", "cookie", "secret_key", "extra_field", "discard-me",
                   "identity", "@", "/home/", '"user"'):
        assert secret not in result.text
    providers = result.json()["pools"]["providers"]
    assert set(providers) == {name.lower() for name in PROVIDERS}
    for name, provider in providers.items():
        assert set(provider) == {"provider", "active_id", "slots"}
        assert provider["provider"] == name
        assert provider["active_id"] == "slot-2"
        inactive, active = provider["slots"]
        assert inactive["active"] is False and inactive["rejected"] and inactive["error"]
        assert active["active"] is True and active["id"] == "slot-2"
        assert set(active) == {"id", "active", "plan", "error", "rejected", "cooldown_until", "windows"}
        assert active["windows"] == [
            {key: w[key] for key in ("label", "kind", "used_pct", "resets_at", "window_minutes")}
            for w in slots[1]["windows"]]
    assert all(value is None for value in providers["claude"]["slots"][0]["windows"][0].values())


@pytest.mark.asyncio
@pytest.mark.parametrize("empty_table", [False, True])
async def test_empty_hub_history_keeps_live_pools(hub_api, empty_table):
    get, _, _ = hub_api
    with closing(sqlite3.connect(db.DB_PATH)) as conn:
        if empty_table:
            conn.execute("CREATE TABLE turn_usage(ts TEXT, model TEXT, scope TEXT, cost_usd REAL)")
    result = (await get()).json()
    assert result["spend"] == {
        "last_24h": {"turns": 0, "cost_usd": 0.0}, "last_7d": {"turns": 0, "cost_usd": 0.0},
        "by_model_7d": [], "by_project_7d": [],
    }
    assert result["pools"]["available"]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [httpx.ConnectError("offline"), httpx.Response(503),
                                     httpx.Response(200, text="bad json"), httpx.Response(200, json=[])])
async def test_hub_fail_soft_and_recovery(hub_api, failure):
    get, calls, response = hub_api
    _seed()
    response[0] = failure
    result = await get()
    assert result.status_code == 200 and result.json()["spend"]["last_7d"]["turns"] == 4
    assert result.json()["pools"] == {"available": False, "providers": {}, "reason": "unreachable"}
    assert 15 < hub_usage._expires - time.monotonic() <= 30
    response[0] = httpx.Response(200, json=_limits())
    assert not (await get()).json()["pools"]["available"]
    hub_usage._expires = 0
    assert (await get()).json()["pools"]["available"] and len(calls) == 2


def _payload():
    raw = _limits()
    providers = {k: hub_usage._provider(k, v) for k, v in raw["providers"].items()}
    amounts = {"cost_usd": 12.5, "turns": 19}
    return {"spend": {
        "last_24h": {"cost_usd": 5.25, "turns": 8}, "last_7d": {"cost_usd": 50, "turns": 76},
        "by_model_7d": [dict(amounts, model=model) for model in
                        ("hub-gemini-4-neon", "hub-claude-opus-5-5", "hub-gpt-6.3-astra", "hub-gpt-6.2-sol")],
        "by_project_7d": [dict(amounts, project=name) for name in ("orchestra", "studio-project", "hub-relay", "demo")],
    }, "pools": {"available": True, "providers": providers}}


@pytest.fixture
def hub_page(dashboard_browser, request):  # noqa: F811
    mobile = request.param == 390
    page = dashboard_browser.new_page(viewport={"width": request.param, "height": 844 if mobile else 900},
                                      is_mobile=mobile, has_touch=mobile, reduced_motion="reduce")
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.on("console", lambda msg: errors.append(msg.text) if msg.type == "error" else None)
    page.set_default_timeout(6000)
    _mock_usage(page)
    page.route("**/api/usage/analytics?*", lambda route: route.fulfill(json=_analytics_payload()))
    page.route("**/api/usage/hub-pool", lambda route: route.fulfill(json={"available": False}))
    page.route("**/api/usage/hub", lambda route: route.fulfill(json=_payload()))
    _goto_dashboard(page, "ru")
    page.wait_for_function("() => window.openUsageOverview && document.querySelector('#usage-freshness')")
    yield page
    page.close()
    assert not errors


def _check_panel(page, selector, name):
    root = page.locator(selector)
    panel = root.locator(".hub-usage")
    expect(panel.locator(".hub-kpi")).to_have_count(2)
    for value in ("24ч", "7д", "$5,25", "$50,00", "ходов: 76", "hub-gpt-6.3-astra", "orchestra"):
        expect(panel).to_contain_text(value)
    expect(panel.locator(".hub-rank .hub-meter")).to_have_count(8)
    for name_key in PROVIDERS:
        card = panel.locator(f'[data-hub-provider="{name_key.lower()}"]')
        expect(card).to_contain_text(name_key)
        expect(card.locator(".hub-active")).to_contain_text("slot-2")
        expect(card.locator(".hub-active")).to_contain_text("Max")
        expect(card.locator(".hub-active")).to_contain_text("42%")
        expect(card.locator(".hub-active")).to_contain_text("↻")
        expect(card.locator(".hub-warning")).to_have_count(3)
    assert root.evaluate("""el => {
        const r = el.getBoundingClientRect();
        return r.left >= 0 && r.top >= 0 && r.bottom <= innerHeight && r.right <= innerWidth
            && document.documentElement.scrollWidth <= innerWidth && el.scrollWidth <= el.clientWidth
            && [...el.querySelectorAll('.hub-usage, .hub-usage *')].every(e => e.scrollWidth <= e.clientWidth);
    }""")
    if os.getenv("V1504_SHOTS"):
        SHOTS.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=SHOTS / f"{name}.png")


@pytest.mark.browser
@pytest.mark.parametrize("hub_page", [1440], indirect=True)
def test_desktop_overview_and_analytics(hub_page):
    page = hub_page
    bar = page.locator("#usage-bar")
    expect(bar.locator('[data-usage-compact-provider="hub"]')).to_have_count(0)
    before = bar.bounding_box()
    page.evaluate("openUsageOverview()")
    popover = page.locator("#usage-popover")
    popover.get_by_role("tab", name="Хаб").click()
    _check_panel(page, "#usage-popover", "desktop")
    assert before == bar.bounding_box()
    page.keyboard.press("ArrowLeft")
    expect(popover.locator("#usage-sparkline-slot")).to_be_visible()
    page.keyboard.press("Escape")
    page.locator("#usage-freshness").click()
    expect(popover.get_by_role("tab", name="Квоты")).to_be_visible()
    page.keyboard.press("Escape")
    requests = []
    page.on("request", lambda req: requests.append(req.url) if "/api/usage/analytics?" in req.url else None)
    page.evaluate("openAnalyticsModal()")
    page.wait_for_function("() => Boolean(_analyticsPayload)")
    page.locator("#analytics-view-tabs").get_by_role("tab", name="Хаб").click()
    _check_panel(page, "#analytics-modal", "analytics")
    page.locator('[data-analytics-view="overview"]').click()
    expect(page.locator("#analytics-body .hub-usage")).to_have_count(0)
    assert len(requests) == 1


@pytest.mark.browser
@pytest.mark.parametrize("hub_page", [390], indirect=True)
def test_mobile_hub_sheet(hub_page):
    page = hub_page
    page.locator("#mobile-quotas-open").tap()
    sheet = page.locator("#mobile-quotas")
    sheet.get_by_role("tab", name="Хаб").tap()
    expect(page.locator("#usage-bar")).to_be_hidden()
    _check_panel(page, "#mobile-quotas", "mobile")
    sheet.locator('[data-hub-provider="grok"]').scroll_into_view_if_needed()
    expect(sheet.locator('[data-hub-provider="grok"]')).to_be_in_viewport()
    sheet.get_by_role("tab", name="Квоты").tap()
    expect(page.locator("#usage-bar")).to_be_visible()
    sheet.get_by_role("tab", name="Хаб").tap()
    page.keyboard.press("Escape")
    page.set_viewport_size({"width": 1440, "height": 900})
    expect(page.locator("#usage-bar")).to_be_visible()
    expect(page.locator("#mobile-hub-usage")).to_be_hidden()


@pytest.mark.browser
@pytest.mark.parametrize("hub_page", [1440], indirect=True)
@pytest.mark.parametrize("failure", [404, 500, None])
def test_hub_unavailable_and_retry(hub_page, failure):
    page = hub_page

    def fail(route):
        if failure is None:
            route.abort()
        else:
            route.fulfill(status=failure, json={})

    page.route("**/api/usage/hub", fail, times=1)
    page.evaluate("openUsageOverview()")
    popover = page.locator("#usage-popover")
    popover.get_by_role("tab", name="Хаб").click()
    expect(popover).to_contain_text("Данные Хаба недоступны")
    popover.get_by_role("tab", name="Квоты").click()
    payload = dict(_payload(), pools={"available": False, "providers": {}})
    page.route("**/api/usage/hub", lambda route: route.fulfill(json=payload), times=1)
    popover.get_by_role("tab", name="Хаб").click()
    expect(popover).to_contain_text("Пулы Хаба временно недоступны")
    expect(popover).to_contain_text("hub-gemini-4-neon")
