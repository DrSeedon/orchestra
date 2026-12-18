"""Focused quota charts fit above details, including a week of 5h windows."""

import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import expect

from tests.test_frontend import _goto_dashboard, dashboard_browser  # noqa: F401
from tests.test_t344_quota_lines_browser import _bucket, _lane, _payload

SHOTS = Path(__file__).resolve().parents[1] / ".orchestra" / "tasks" / "V-1331"
POOLS = (
    ("gemini", "antigravity_gemini", "agy_gemini", "Gemini", 60, "01_gemini.png"),
    ("3p", "antigravity_3p", "agy_3p", "Claude/3P", 70, "02_3p.png"),
    ("codex", "codex", "sol", "Codex", 100, "03_codex.png"),
    ("claude", "anthropic", "claude", "Claude", 100, "04_claude.png"),
)


def _mock_usage(page, *, now=None, configure=None):
    now = now or datetime.now(timezone.utc).replace(second=0, microsecond=0)
    payload = _payload(generated_at=now.isoformat(), rule_history=[])
    rule = payload["rule"]
    rule.update(antigravity_default_hard_stop_pct=95,
                antigravity_gemini_worker_5h_cap_pct=60)
    usage = {"antigravity": {}, "antigravity_5h": {}, "orchestra": {},
             "openrouter": {"available": True, "daily": {"count": 2, "limit": 1000},
                            "minute": {"count": 0, "limit": 20}}}
    # Keep data beyond the visible week and a 3.5h outage inside one 5h window.
    rows = []
    for lag in range(180 * 60, -1, -15):
        if 79 * 60 < lag < 82.5 * 60:
            continue
        if lag == 15:
            lag = 20  # A single delayed measurement should still join the solid line.
        rows.append({"ts": (now - timedelta(minutes=lag)).isoformat(), "providers": {}})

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
            samples = [(now - timedelta(minutes=lag), item["utilization"] - lag / 15)
                       for lag in (30, 20, 0)]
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
        reset = datetime.fromisoformat(short["resets_at"])
        for row in rows:
            at = datetime.fromisoformat(row["ts"])
            cycles_back = (int((reset - at).total_seconds()) - 1) // (5 * 3600)
            starts = reset - timedelta(hours=5 * (cycles_back + 1))
            progress = (at - starts).total_seconds() / (5 * 3600)
            peak = (42 + (cycles_back * 17 + cap) % 46) * (0.65 if starts.hour < 5 else 1)
            used = round(peak * progress ** 0.85, 1)
            if cycles_back == 0:
                used = round(short["utilization"] * (progress / short["progress"]) ** 0.85, 1)
            row["providers"][bucket_id] = {
                "label": label,
                "windows": [{**short, "starts_at": starts.isoformat(),
                             "resets_at": (starts + timedelta(hours=5)).isoformat(),
                             "utilization": used}, weekly],
            }

    usage["grok"] = {"primary": window("primary", 10080, 5040, 25)}
    corp_short = window("five_hour", 300, 140, 34)
    corp_weekly = window("seven_day", 10080, 4800, 28)
    usage["isolated_claude_configured"] = True
    usage["isolated_claude"] = {
        "profile_id": "corp-claude", "display_name": "Claude Corp", "badge": "Corp",
        "five_hour": corp_short, "seven_day": corp_weekly,
    }
    corp_reset = datetime.fromisoformat(corp_short["resets_at"])
    for row in rows:
        at = datetime.fromisoformat(row["ts"])
        cycles_back = (int((corp_reset - at).total_seconds()) - 1) // (5 * 3600)
        starts = corp_reset - timedelta(hours=5 * (cycles_back + 1))
        progress = (at - starts).total_seconds() / (5 * 3600)
        used = round(max(0.0, min(100.0, 34 * max(0.0, progress))), 1)
        row["providers"]["isolated_claude"] = {
            "label": "Claude Corp",
            "windows": [
                {**corp_short, "starts_at": starts.isoformat(),
                 "resets_at": (starts + timedelta(hours=5)).isoformat(),
                 "utilization": used},
                corp_weekly,
            ],
        }
    # A grid row carried into the outage is still the earlier observation.
    carry_ts = (now - timedelta(hours=82.5)).isoformat()
    carry = next(row for row in rows if row["ts"] == carry_ts)
    rows.append({**carry, "ts": (now - timedelta(hours=81.5)).isoformat(), "sample_ts": carry_ts})
    rows.sort(key=lambda row: row["ts"])
    responses = {"/api/usage": usage, "/api/usage/quota-map": payload}
    profile_rows = configure(usage, now, rows) if configure else None

    def serve_usage(route):
        request = urlsplit(route.request.url)
        path = request.path
        if path == "/api/usage/history":
            hours = int(parse_qs(request.query).get("hours", ["24"])[0])
            cutoff = (now - timedelta(hours=hours)).isoformat()
            history = {"step_minutes": 15, "oldest_ts": rows[0]["ts"],
                       "rows": [row for row in rows if row["ts"] >= cutoff]}
            if profile_rows is not None:
                history["profile_rows"] = [row for row in profile_rows if row["ts"] >= cutoff]
            route.fulfill(json=history)
        elif path in responses:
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
                || text.right > Math.min(right, svg.right) + 2
                || text.top < Math.max(top, svg.top) - 2
                || text.bottom > Math.min(bottom, svg.bottom) + 2);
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
        threshold = short.locator(f'[data-ql-5h-threshold="{cap}"]')
        expect(threshold).to_be_attached()
        assert threshold.get_attribute("y1") == threshold.get_attribute("y2")
        left, right = (float(threshold.get_attribute(attr)) for attr in ("x1", "x2"))
        path = short.locator("path[data-ql-5h-history]")
        expect(path).to_be_visible()
        assert path.evaluate("el => getComputedStyle(el).strokeDasharray") == "none"
        expect(short.locator("circle[data-ql-5h-history]")).to_have_count(0)
        segments = [
            [float(point.split(",")[0]) for point in segment.split(" L")]
            for segment in path.get_attribute("d").split("M")[1:]
        ]
        assert len(segments) == 2  # Continuous across all 33 5h resets; broken only at the 3.5h outage.
        assert segments[0][0] == pytest.approx(left, abs=0.01)
        assert segments[-1][-1] == pytest.approx(right, abs=0.01)
        # Connected across 20-min steps and 5h resets; broken only across the 3.5h outage.
        for segment in segments:
            assert len(segment) > 1
            assert all(0 < (b - a) * 168 / (right - left) <= 0.34
                       for a, b in zip(segment, segment[1:]))
        gaps = [(b[0] - a[-1]) * 168 / (right - left) for a, b in zip(segments, segments[1:])]
        assert gaps == pytest.approx([3.5], abs=0.004)
        expect(short.locator(".ql-point-label")).to_have_text("75%" if focus == "3p" else "45%")
        expect(short.locator(".ql-stop-caption")).to_have_text(
            f"стоп {cap}%" if cap < 100 else "лимит провайдера 100%"
        )
        expect(short.locator("rect.ql-night").first).to_be_attached()
        day_labels = short.get_by_text(re.compile(r"^(пн|вт|ср|чт|пт|сб|вс) \d{1,2}$"))
        expect(day_labels).to_have_count(7)
        pace = short.locator("[data-ql-5h-pace]")
        expect(pace).to_have_count(34)
        ramp = pace.nth(1)
        assert ramp.evaluate("el => getComputedStyle(el).strokeDasharray") != "none"
        ramp_width = float(ramp.get_attribute("x2")) - float(ramp.get_attribute("x1"))
        assert ramp_width * 168 / (right - left) == pytest.approx(5)
        assert float(ramp.get_attribute("y1")) > float(ramp.get_attribute("y2"))
        expect(timeline.locator(f'[data-ql-timeline-history="{bucket}"]')).to_be_visible()
        expect(timeline.locator(f'[data-ql-timeline-threshold="{lane}"]').first).to_be_attached()
        expect(fill.locator(f'[data-ql-threshold="{lane}"]')).to_be_attached()
        for chart in (timeline, fill):
            expect(chart.locator("[data-ql-stop-label]").first).to_be_visible()

        geometry = _assert_fits(popover, width, height)
        assert geometry["scroll"] == geometry["client"]
        time_box, fill_box = timeline.bounding_box(), fill.bounding_box()
        assert time_box["y"] == fill_box["y"] > short.bounding_box()["y"]
        assert time_box["x"] + time_box["width"] < fill_box["x"]
        if os.environ.get("V1331_SHOTS") == "1":
            print(f"{focus} {width}×{height}: {geometry}")
            if (width, height) == (1440, 900):
                SHOTS.mkdir(parents=True, exist_ok=True)
                page.screenshot(path=str(SHOTS / shot))
        assert not errors, errors
    finally:
        page.close()


@pytest.mark.browser
@pytest.mark.parametrize("focus", ["grok", "isolated-claude", "gate"])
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
