import asyncio
import datetime as dt
import hashlib
from itertools import count
from pathlib import Path
from urllib.parse import unquote, urlsplit

import pytest
import pytest_asyncio

from app import charts, limits_card as card

NOW = dt.datetime(2026, 8, 14, 8, 0, tzinfo=dt.timezone.utc)
OWNER_SCOPE = ("http-card", "owner", "account-a")


class MockBrowser:
    def __init__(self):
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.release.set()
        self.screenshots = []
        self.failures = 0
        self.connected = False

    def is_connected(self):
        return self.connected

    async def close(self):
        self.connected = False

    async def new_page(self, *, viewport):
        browser = self

        class Page:
            def set_default_timeout(self, timeout):
                assert timeout == card.RENDER_TIMEOUT_MS

            async def goto(self, uri):
                self.source = Path(unquote(urlsplit(uri).path)).read_bytes()

            async def screenshot(self, *, full_page, path=None):
                assert full_page
                browser.screenshots.append(self.source)
                browser.started.set()
                await browser.release.wait()
                if browser.failures:
                    browser.failures -= 1
                    raise TimeoutError("synthetic screenshot failure")
                png = b"PNG" + hashlib.sha256(self.source + str(viewport).encode()).digest()
                if path is not None:
                    Path(path).write_bytes(png)
                return png

            async def close(self):
                pass

        return Page()


@pytest_asyncio.fixture
async def renderer(monkeypatch, tmp_path):
    import playwright.async_api

    browser = MockBrowser()

    class Playwright:
        chromium = None

        async def start(self):
            self.chromium = self
            return self

        async def launch(self):
            browser.connected = True
            return browser

        async def stop(self):
            pass

    paths = count()
    root = tmp_path / "charts"
    root.mkdir()
    monkeypatch.setattr(playwright.async_api, "async_playwright", Playwright)
    monkeypatch.setattr(charts, "new_chart_path", lambda: root / f"{next(paths)}.png")
    monkeypatch.setattr(charts, "CHART_DIR", root)
    try:
        yield browser, root
    finally:
        browser.release.set()
        await card.shutdown_renderer()


def usage(reset=120):
    return {"codex": {"primary": {
        "utilization": 32, "window_minutes": 300,
        "resets_at": (NOW + dt.timedelta(minutes=reset)).isoformat(),
    }}}


async def render(*, scope=OWNER_SCOPE, now=NOW, reset=120):
    token = card.limits_card_cache_scope.set(scope)
    try:
        return Path(await card.render_limits_card(usage(reset), now=now, history={}))
    finally:
        card.limits_card_cache_scope.reset(token)


@pytest.mark.asyncio
async def test_exact_png_hits_keep_independent_paths_and_preserve_unscoped_output(renderer):
    browser, root = renderer
    first = await render()
    first_png = first.read_bytes()
    assert first_png.startswith(b"PNG")
    first.unlink()
    second = await render(now=NOW + dt.timedelta(seconds=1))
    assert second != first
    assert second.read_bytes() == first_png
    assert len(browser.screenshots) == 1

    unscoped = await render(scope=None)
    assert unscoped.read_bytes() == first_png
    assert second.read_bytes() == first_png
    assert len(browser.screenshots) == 2
    assert list(root.glob("*.html")) == []


@pytest.mark.asyncio
async def test_clock_reset_and_scope_isolation(renderer, monkeypatch):
    browser, _ = renderer
    original = (await render()).read_bytes()
    for scope in (
        ("other-site", "owner", "account-a"),
        ("http-card", "other-permission", "account-a"),
        ("http-card", "owner", "account-b"),
    ):
        assert (await render(scope=scope)).read_bytes() == original
    assert len(browser.screenshots) == 4
    assert (await render(now=NOW + dt.timedelta(minutes=1))).read_bytes() != original
    assert (await render(reset=121)).read_bytes() != original
    monkeypatch.setattr(card, "CARD_WIDTH", card.CARD_WIDTH + 1)
    assert (await render()).read_bytes() != original
    monkeypatch.setattr(card, "_PNG_RENDER_REVISION", card._PNG_RENDER_REVISION + 1)
    await render()
    assert len(browser.screenshots) == 8


@pytest.mark.asyncio
async def test_inline_assets_and_new_browser_invalidate_completed_pngs(renderer, monkeypatch):
    browser, _ = renderer
    before = (await render()).read_bytes()
    monkeypatch.setitem(card.P, "ink", "#ffffff")
    after = (await render()).read_bytes()
    assert before != after
    assert (await render()).read_bytes() == after
    browser.connected = False
    assert (await render()).read_bytes() == after
    assert len(browser.screenshots) == 3


@pytest.mark.asyncio
async def test_each_call_reads_history_and_renders_changed_history(renderer, monkeypatch):
    from app.routes import system

    browser, _ = renderer
    values = iter((12, 12, 15))

    def read_history(hours):
        assert hours == card.HISTORY_HOURS
        point = dict(usage()["codex"]["primary"], id="primary", utilization=next(values))
        return {"rows": [{
            "ts": (NOW - dt.timedelta(minutes=5)).isoformat(),
            "providers": {"codex": {"windows": [point]}},
        }]}

    monkeypatch.setattr(system, "usage_history_data", read_history)
    token = card.limits_card_cache_scope.set(OWNER_SCOPE)
    try:
        paths = [Path(await card.render_limits_card(usage(), now=NOW)) for _ in range(3)]
    finally:
        card.limits_card_cache_scope.reset(token)
    first, second, third = (path.read_bytes() for path in paths)
    assert first == second != third
    assert len(browser.screenshots) == 2
    assert list(values) == []


@pytest.mark.asyncio
@pytest.mark.timeout(5)
async def test_concurrent_followers_share_work_after_cancellation(renderer):
    browser, root = renderer
    browser.release.clear()
    leader = asyncio.create_task(render())
    await browser.started.wait()
    cancelled = asyncio.create_task(render())
    survivors = [asyncio.create_task(render()) for _ in range(3)]
    await asyncio.sleep(0)
    leader.cancel()
    cancelled.cancel()
    assert all(isinstance(result, asyncio.CancelledError)
               for result in await asyncio.gather(leader, cancelled, return_exceptions=True))
    late = asyncio.create_task(render())
    browser.release.set()
    paths = await asyncio.gather(*survivors, late)
    assert len(set(paths)) == 4
    assert len({path.read_bytes() for path in paths}) == 1
    assert len(browser.screenshots) == 1
    assert len(list(root.glob("*.png"))) == 4
    assert list(root.glob("*.html")) == []


@pytest.mark.asyncio
@pytest.mark.timeout(5)
async def test_post_cancel_request_can_join_a_flight_without_other_waiters(renderer):
    browser, root = renderer
    browser.release.clear()
    leader = asyncio.create_task(render())
    await browser.started.wait()
    leader.cancel()
    await asyncio.gather(leader, return_exceptions=True)
    late = asyncio.create_task(render())
    await asyncio.sleep(0)
    browser.release.set()
    assert (await late).read_bytes().startswith(b"PNG")
    assert len(browser.screenshots) == 1
    assert len(list(root.glob("*.png"))) == 1


@pytest.mark.asyncio
@pytest.mark.timeout(5)
async def test_failed_flight_reaches_all_callers_and_next_request_retries(renderer):
    browser, root = renderer
    browser.release.clear()
    browser.failures = 2
    leader = asyncio.create_task(render())
    await browser.started.wait()
    follower = asyncio.create_task(render())
    await asyncio.sleep(0)
    browser.release.set()
    results = await asyncio.gather(leader, follower, return_exceptions=True)
    assert all(isinstance(result, TimeoutError) for result in results)
    assert len(browser.screenshots) == 2
    assert list(root.iterdir()) == []
    assert (await render()).read_bytes().startswith(b"PNG")
    assert len(browser.screenshots) == 3


@pytest.mark.asyncio
@pytest.mark.timeout(5)
async def test_shutdown_drains_pending_leader_and_invalidates_completed_bytes(renderer):
    browser, _ = renderer
    browser.release.clear()
    leader = asyncio.create_task(render())
    await browser.started.wait()
    leader.cancel()
    await asyncio.gather(leader, return_exceptions=True)
    shutdown = asyncio.create_task(card.shutdown_renderer())
    await asyncio.sleep(0)
    assert not shutdown.done()

    browser.release.set()
    await shutdown
    assert not browser.connected
    assert (await render()).read_bytes().startswith(b"PNG")
    assert len(browser.screenshots) == 2


@pytest.mark.asyncio
@pytest.mark.timeout(5)
async def test_late_startup_cannot_reopen_renderer_after_another_loop_shuts_down(
    renderer, monkeypatch,
):
    import playwright.async_api

    _, root = renderer
    ready = asyncio.Event()
    release = asyncio.Event()
    stopped = asyncio.Event()

    class StartingPlaywright:
        async def start(self):
            ready.set()
            await release.wait()
            return self

        async def stop(self):
            stopped.set()

    monkeypatch.setattr(playwright.async_api, "async_playwright", StartingPlaywright)
    leader = asyncio.create_task(render())
    await ready.wait()
    try:
        await asyncio.to_thread(lambda: asyncio.run(card.shutdown_renderer()))
    finally:
        release.set()
    with pytest.raises(RuntimeError, match="renderer stopped"):
        await leader
    assert stopped.is_set()
    assert card._renderer_playwright is None
    assert list(root.iterdir()) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", ["entries", "bytes"])
async def test_completed_cache_evicts_least_recently_used(renderer, monkeypatch, limit):
    browser, _ = renderer
    if limit == "entries":
        monkeypatch.setattr(card, "_PNG_CACHE_ENTRIES", 2)
    else:
        source = card.build_html(card.collect(usage(), now=NOW, history={})).encode()
        monkeypatch.setattr(card, "_PNG_CACHE_BYTES", 2 * (len(source) + 35))
    for reset in (120, 121, 120, 122, 120, 121):
        await render(reset=reset)
    assert len(browser.screenshots) == 4
    assert browser.screenshots[1] == browser.screenshots[3]


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", ["html", "png"])
async def test_oversized_render_still_returns_unique_files(renderer, monkeypatch, limit):
    browser, _ = renderer
    setting = "_PNG_CACHE_MAX_HTML_BYTES" if limit == "html" else "_PNG_CACHE_BYTES"
    value = 1 if limit == "html" else len(card.build_html(card.collect(usage(), now=NOW)).encode())
    monkeypatch.setattr(card, setting, value)
    first, second = await render(), await render()
    assert first != second
    assert first.read_bytes() == second.read_bytes()
    assert len(browser.screenshots) == 2


@pytest.mark.asyncio
@pytest.mark.timeout(5)
async def test_in_flight_cap_keeps_pending_leader_and_renders_excess_keys(renderer, monkeypatch):
    browser, _ = renderer
    monkeypatch.setattr(card, "_PNG_IN_FLIGHT", 1)
    browser.release.clear()
    leader = asyncio.create_task(render())
    await browser.started.wait()
    jobs = [leader] + [asyncio.create_task(render(reset=reset)) for reset in (121, 121, 120)]
    await asyncio.sleep(0)
    assert len(browser.screenshots) == 1
    browser.release.set()
    paths = await asyncio.gather(*jobs)
    pngs = [path.read_bytes() for path in paths]
    assert pngs[0] == pngs[3] != pngs[1] == pngs[2]
    assert len(set(paths)) == 4
    assert len(browser.screenshots) == 3
