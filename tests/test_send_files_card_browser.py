"""Real dashboard navigation, downloads, history replay, and compact card expansion."""

import json
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import expect

from tests.test_frontend import _open_tool_correlation_page, dashboard_browser  # noqa: F401

pytestmark = pytest.mark.browser
DECK = "/project/.orchestra/private/demo/deck.html"
CARD = '#chat [data-tool-raw-name="mcp__orchestra__send_files"]'


def _call(paths):
    args = {"paths": paths, "caption": "Demo files"}
    return dict(id=11, type="tool", tool_use_id="album", content="mcp__orchestra__send_files: " + json.dumps(args))


def _emit(page, row):
    page.evaluate("row => addChatEntry(row.type, row.content, null, null, row)", row)


def _assert_actions(page, paths):
    card = page.locator(CARD)
    expect(card).to_be_visible()
    expect(card).to_contain_text("Demo files")
    rows = card.locator(".sf-file-item")
    expect(rows).to_have_count(len(paths))
    for i, path in enumerate(paths):
        row = rows.nth(i)
        expect(row).to_contain_text(path)
        expect(row.get_by_role("button", name="🔗 Open")).to_be_visible()
        expect(row.get_by_role("button", name="📥 Download", exact=True)).to_be_visible()
    expect(card.locator(".sf-actions button")).to_have_count(int(len(paths) > 1))


@pytest.mark.parametrize("album", [False, True], ids=["single", "album"])
def test_private_html_actions_before_and_after_result_and_history(dashboard_browser, tmp_path, album):
    # Chromium downloads bypass Playwright route interception. Serve real bytes under an allowed root.
    target = tmp_path / DECK.lstrip("/")
    target.parent.mkdir(parents=True)
    target.write_text("<h1>Demo deck</h1>", encoding="utf-8")
    paths = ["/tmp/demo/report.pdf", str(target)] if album else [str(target)]
    page = _open_tool_correlation_page(dashboard_browser, False)
    call = _call(paths)
    receipt = dict(id=12, type="tool_result", tool_use_id="album", content=f"Files accepted; state=QUEUED; {len(paths)} files.")
    try:
        _emit(page, call)
        for phase in ("pending", "queued", "history", "history_without_result"):
            if phase == "queued":
                _emit(page, receipt)
            elif phase.startswith("history"):
                page.evaluate("""rows => {
                    document.querySelector('#chat').replaceChildren();
                    _renderHistory('demo', rows);
                }""", [call, receipt] if phase == "history" else [call])

            _assert_actions(page, paths)
            card = page.locator(CARD)
            expect(card).to_contain_text("✅" if phase in ("queued", "history") else "📎")
            row = card.locator(".sf-file-item").last
            with page.context.expect_page() as opened:
                row.get_by_role("button", name="🔗 Open").click()
            tab = opened.value
            try:
                expect(tab.locator("h1")).to_have_text("Demo deck")
                assert tab.evaluate("window.opener === null")
                url = urlsplit(tab.url)
                assert url.path == "/api/files/raw"
                assert parse_qs(url.query) == {"path": [str(target)]}
            finally:
                tab.close()
            with page.expect_download() as downloaded:
                row.get_by_role("button", name="📥 Download", exact=True).click()
            download = downloaded.value
            assert parse_qs(urlsplit(download.url).query) == {"path": [str(target)], "download": ["1"]}
            assert download.suggested_filename == "deck.html"
            assert download.path().read_bytes() == target.read_bytes()
    finally:
        page.close()


@pytest.mark.parametrize("compact", [False, True])
def test_send_files_next_to_collapsed_activity_and_after_error(dashboard_browser, compact):
    page = _open_tool_correlation_page(dashboard_browser, compact)
    paths = [DECK] if not compact else [DECK, "/tmp/demo/report.pdf", "/tmp/demo/notes.docx", "/tmp/demo/data.csv"]
    try:
        _emit(page, dict(id=10, type="tool", tool_use_id="read", content='Read: {"file_path":"/tmp/demo/data.csv"}'))
        _emit(page, _call(paths))
        group = page.locator("#chat > .t3-activity-group")
        expect(group.locator(".t3-activity-toggle")).to_have_attribute("aria-expanded", "false")
        line = page.locator('#chat [data-compact-tool][data-tool-use-id="album"]')
        if compact:
            line.click()
        _assert_actions(page, paths)
        if compact:
            line.click()
        _emit(page, dict(id=12, type="tool_result", tool_use_id="album", tool_is_error=True, content="Rejected"))
        if compact:
            line.click()
        _assert_actions(page, paths)
        expect(page.locator(CARD)).to_contain_text("❌")
        group.locator(".t3-activity-toggle").click()
        _assert_actions(page, paths)
        if not compact:
            page.evaluate("""call => {
                document.querySelector('#chat').replaceChildren();
                _renderHistory('demo', [call]);
            }""", _call(paths))
            _assert_actions(page, paths)
    finally:
        page.close()
