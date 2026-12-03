"""V-1328: three focused quota charts above details, with no overflow."""

import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect

from tests.test_frontend import _goto_dashboard, dashboard_browser  # noqa: F401
from tests.test_t344_quota_lines_browser import _bucket, _lane, _payload

SHOTS = Path(__file__).resolve().parents[1] / ".orchestra" / "tasks" / "V-1328"
POOLS = (
    ("gemini", "antigravity_gemini", "agy_gemini", "Gemini", 60, "01_gemini.png"),
    ("3p", "antigravity_3p", "agy_3p", "Claude/3P", 70, "02_3p.png"),
    ("codex", "codex", "sol", "Codex", 100, "03_codex.png"),
    ("claude", "anthropic", "claude", "Claude", 100, "04_claude.png"),
)


def _mock_usage(page):
    now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    payload = _payload(generated_at=now.isoformat(), rule_history=[])
    rule = payload["rule"]
    rule.update(antigravity_default_hard_stop_pct=95,
                antigravity_gemini_worker_5h_cap_pct=60)
    usage = {"antigravity": {}, "antigravity_5h": {}, "orchestra": {},
             "openrouter": {"available": True, "daily": {"count": 2, "limit": 1000},
                            "minute": {"count": 0, "limit": 20}}}
    rows = [{"ts": (now - timedelta(minutes=lag)).isoformat(), "providers": {}}
            for lag in (30, 25, 20, 15, 10, 5, 0)]

    def window(key, minutes, reset_in, utilization):
        starts = now + timedelta(minutes=reset_in - minutes)
        return {
            "id": key, "label": "5h" if minutes == 300 else "7d",
            "window_minutes": minutes, "starts_at": starts.isoformat(),
            "resets_at": (now + timedelta(minutes=reset_in)).isoformat(),
            "reset_in_seconds": reset_in * 60, "progress": 1 - reset_in / minutes,
            "utilization": utilization,
        }

    def trace(bucket_id, label, lane, item):
        reset = datetime.fromisoformat(item["resets_at"]).timestamp()
        start = datetime.fromisoformat(item["starts_at"]).timestamp()
        points = []
        timeline = []
        if item["window_minutes"] == 10080:
            samples = [(now - timedelta(hours=lag), used)
                       for lag, used in zip((84, 72, 60, 48, 36, 24, 12, 0), (1, 4, 9, 15, 20, 28, 33, 40))]
        else:
            samples = [(datetime.fromisoformat(row["ts"]), item["utilization"] - (len(rows) - i - 1) * 2)
                       for i, row in enumerate(rows)]
        for at, used in samples:
            ts = at.timestamp()
            points.append({"ts": at.isoformat(), "progress": (ts - start) / (reset - start),
                           "utilization": used})
            timeline.append({"ts": ts, "resets_at": reset, "utilization": used,
                             "window_minutes": item["window_minutes"]})
        bucket = _bucket(bucket_id, label, item["utilization"], item["progress"], [lane])
        bucket.update(window=item, observed_at=now.timestamp(),
                      trace={"points": points}, timeline={"points": timeline})
        return bucket

    for focus, bucket_id, lane, label, cap, _ in POOLS:
        is_agy = bucket_id.startswith("antigravity_")
        if is_agy:
            short_key, weekly_key = f"{focus}-5h", f"{focus}-weekly"
            rule["gated_lanes"].append(lane)
            if focus == "3p":
                rule["lane_hard_stop_pct"][lane] = cap
        else:
            short_key, weekly_key = (("primary", "secondary") if focus == "codex"
                                     else ("five_hour", "seven_day"))
        short = window(short_key, 300, 120, 75 if focus == "3p" else 45)
        weekly = window(weekly_key, 10080, 5040, 40)
        week_bucket = trace(bucket_id, label, _lane(lane, label, True, False), weekly)
        payload["buckets"] = [b for b in payload["buckets"] if b["bucket"] != bucket_id]
        payload["buckets"].append(week_bucket)
        if is_agy:
            short_lane = _lane(f"{lane}_5h", label, False, short["utilization"] >= cap,
                               release_in_seconds=short["reset_in_seconds"])
            short_lane.update(hard_limit_pct=cap, headroom_pp=cap - short["utilization"])
            short_bucket = trace(f"{bucket_id}_5h", label, short_lane, short)
            short_bucket["history_provider"] = bucket_id
            payload["buckets"].append(short_bucket)
            for group, item in (("antigravity", weekly), ("antigravity_5h", short)):
                usage[group][item["id"]] = {
                    "remaining_fraction": 1 - item["utilization"] / 100,
                    "reset_time": item["resets_at"],
                }
        else:
            week_bucket["reference_windows"] = [short]
            usage[bucket_id] = {short_key: short, weekly_key: weekly}
        for i, row in enumerate(rows):
            delta = (len(rows) - i - 1) * 2
            row["providers"][bucket_id] = {
                "label": label,
                "windows": [{**item, "utilization": item["utilization"] - delta}
                            for item in (short, weekly)],
            }

    usage["grok"] = {"primary": window("primary", 10080, 5040, 25)}
    history = {"step_minutes": 5, "oldest_ts": rows[0]["ts"], "rows": rows}
    responses = {"/api/usage": usage, "/api/usage/quota-map": payload,
                 "/api/usage/history": history}

    def serve_usage(route):
        path = urlsplit(route.request.url).path
        if path in responses:
            route.fulfill(json=responses[path])
        else:
            route.fallback()

    page.route("**/api/usage**", serve_usage)


def _assert_fits(popover, width, height):
    geometry = popover.evaluate("""el => {
        const {left, top, right, bottom} = el.getBoundingClientRect();
        const clippedLabels = [...el.querySelectorAll('svg text')].filter(label => {
            const text = label.getBoundingClientRect();
            const svg = label.ownerSVGElement.getBoundingClientRect();
            return text.width && (text.left < Math.max(left, svg.left) - 2
                || text.right > Math.min(right, svg.right) + 2);
        }).map(label => label.textContent);
        const overflow = [el, ...el.querySelectorAll('*')].filter(node =>
            node instanceof HTMLElement && node.clientWidth && node.clientHeight
            && (node.scrollWidth > node.clientWidth + 2 || node.scrollHeight > node.clientHeight + 2)
            && (node === el || /auto|scroll|hidden|clip/.test(
                getComputedStyle(node).overflowX + ' ' + getComputedStyle(node).overflowY)))
            .map(node => node.className || node.tagName);
        return {left, top, right, bottom, clippedLabels, overflow,
            scroll: [el.scrollWidth, el.scrollHeight], client: [el.clientWidth, el.clientHeight]};
    }""")
    assert 0 <= geometry["left"] < geometry["right"] <= width, geometry
    assert 0 <= geometry["top"] < geometry["bottom"] <= height, geometry
    for scroll, client in zip(geometry["scroll"], geometry["client"]):
        assert scroll <= client + 2, geometry
    assert not geometry["overflow"], geometry
    assert not geometry["clippedLabels"], geometry
    return geometry


@pytest.mark.browser
@pytest.mark.parametrize("width,height", [(1440, 900), (1280, 800)])
@pytest.mark.parametrize("focus,bucket,lane,label,cap,shot", POOLS, ids=[p[0] for p in POOLS])
def test_provider_quota_popover(dashboard_browser, width, height, focus, bucket, lane,
                                label, cap, shot):  # noqa: F811
    page = dashboard_browser.new_page(viewport={"width": width, "height": height})
    try:
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        _mock_usage(page)
        _goto_dashboard(page, "ru")
        page.wait_for_function("(id) => window.QuotaPanel?.providerPanelHtml(id)", arg=focus)
        key = (f'data-antigravity-bucket="{focus}-weekly"' if bucket.startswith("antigravity_")
               else f'data-usage-compact-provider="{focus}"')
        page.locator(f"#usage-bar [{key}]").first.click()
        popover = page.locator(f'#usage-popover[data-focus="{focus}"]')
        expect(popover).to_be_visible()
        expect(popover.locator("[data-usage-history]")).to_have_count(0)
        panel = popover.locator(f'[data-ql-chip-panel="{focus}"]')
        expect(panel.locator("svg")).to_have_count(3)
        details = popover.locator("[data-usage-details]")
        expect(details).to_be_visible()
        expect(popover).to_contain_text(label)
        if focus == "3p":
            expect(details).to_contain_text("5 ч стоп")

        short = panel.locator("svg[data-ql-5h]")
        timeline = panel.locator("svg[data-ql-timeline]")
        fill = panel.locator("svg[data-ql-chart]")
        for chart in (short, timeline, fill):
            expect(chart).to_be_visible()
            assert chart.bounding_box()["y"] < details.bounding_box()["y"]
        expect(short.locator("line[data-ql-5h-history]").first).to_be_visible()
        pace = short.locator("[data-ql-5h-pace]")
        expect(pace).to_be_attached()
        assert pace.evaluate("el => getComputedStyle(el).strokeDasharray") != "none"
        expect(short.locator(f'[data-ql-5h-threshold="{cap}"]')).to_be_attached()
        expect(timeline.locator(f'[data-ql-timeline-history="{bucket}"]')).to_be_visible()
        expect(timeline.locator(f'[data-ql-timeline-threshold="{lane}"]').first).to_be_attached()
        expect(fill.locator(f'[data-ql-threshold="{lane}"]')).to_be_attached()
        for chart in (timeline, fill):
            expect(chart.locator("[data-ql-stop-label]").first).to_be_visible()

        geometry = _assert_fits(popover, width, height)
        if os.environ.get("V1328_SHOTS") == "1":
            print(f"{focus} {width}×{height}: {geometry}")
            if (width, height) == (1440, 900):
                SHOTS.mkdir(parents=True, exist_ok=True)
                page.screenshot(path=str(SHOTS / shot))
        assert not errors, errors
    finally:
        page.close()


@pytest.mark.browser
@pytest.mark.parametrize("focus", ["grok", "openrouter", "gate"])
def test_other_usage_popovers_fit(dashboard_browser, focus):  # noqa: F811
    page = dashboard_browser.new_page(viewport={"width": 1280, "height": 800})
    try:
        _mock_usage(page)
        _goto_dashboard(page, "ru")
        page.locator(f'#usage-bar [data-usage-compact-provider="{focus}"]').first.click()
        popover = page.locator("#quota-lines.ql-popover-open" if focus == "gate"
                               else f'#usage-popover[data-focus="{focus}"]')
        expect(popover).to_be_visible()
        _assert_fits(popover, 1280, 800)
    finally:
        page.close()


@pytest.mark.browser
def test_open_popover_recovers_when_quota_map_returns(dashboard_browser):  # noqa: F811
    page = dashboard_browser.new_page(viewport={"width": 1280, "height": 800})
    try:
        _mock_usage(page)
        quota_map = "**/api/usage/quota-map"
        page.route(quota_map, lambda route: route.fulfill(json={"data_available": False}))
        _goto_dashboard(page, "en")
        page.locator('#usage-bar [data-usage-compact-provider="codex"]').first.click()
        popover = page.locator('#usage-popover[data-focus="codex"]')
        expect(popover.locator(".ql-focused-empty")).to_have_count(3)
        expect(popover.locator("[data-usage-details]")).to_contain_text("no data")
        page.wait_for_function("() => !_usageFetchPromise")
        page.unroute(quota_map)
        page.evaluate("() => QuotaPanel.fetch()")
        expect(popover.locator("svg.ql-chart")).to_have_count(3)
        _assert_fits(popover, 1280, 800)
    finally:
        page.close()
