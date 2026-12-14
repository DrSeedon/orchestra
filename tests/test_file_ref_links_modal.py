"""Playwright tests for V-1433: clickable file:/// links & File Preview Modal UX."""

from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import Browser, Page, expect

from tests.test_frontend import (  # noqa: F401
    _goto_dashboard,
    dashboard_browser,
)

ROOT = Path(__file__).resolve().parents[1]

OWNER_VERDICT_PATH = (
    "/home/exampleuser/projects/relay-hub/docs/audits/"
    "gd-skills-eval-2026-12-11/MASTER_VERDICT.md"
)
OWNER_SCREENSHOT_MD = (
    "> [!ok] **Все `15/15` проверок практик завершены и заархивированы — "
    f"итоговая сводка сохранена в [MASTER_VERDICT.md](file://{OWNER_VERDICT_PATH}).**"
)


def _make_static_route(body: str, mime: str):
    def _handler(route):
        route.fulfill(status=200, content_type=mime, body=body)
    return _handler


def _route_worktree_assets(page: Page) -> None:
    """Serve touched static assets directly from this worktree."""
    assets = [
        ("**/static/js/utils.js*", "app/static/js/utils.js", "application/javascript"),
        ("**/static/js/chat.js*", "app/static/js/chat.js", "application/javascript"),
        ("**/static/js/app.js*", "app/static/js/app.js", "application/javascript"),
        ("**/static/js/i18n.js*", "app/static/js/i18n.js", "application/javascript"),
        ("**/static/css/style.css*", "app/static/css/style.css", "text/css"),
    ]
    for pattern, rel_path, mime in assets:
        body = (ROOT / rel_path).read_text(encoding="utf-8")
        page.route(pattern, _make_static_route(body, mime))


def _open_modal_test_page(
    browser: Browser,
    file_contents: dict[str, str],
    fetched_paths: list[str],
    *,
    language: str = "ru",
) -> Page:
    page = browser.new_page()
    _route_worktree_assets(page)

    def _handle_content(route):
        qs = parse_qs(urlsplit(route.request.url).query)
        req_path = (qs.get("path") or [""])[0]
        fetched_paths.append(req_path)
        if req_path in file_contents:
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({"content": file_contents[req_path]}),
            )
        else:
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({"error": f"not found: {req_path}"}),
            )

    page.route("**/api/files/content*", _handle_content)
    page.route(
        "**/api/files/raw*",
        lambda route: route.fulfill(status=200, content_type="text/plain", body="raw"),
    )
    _goto_dashboard(page, language)
    page.wait_for_function(
        "() => typeof addChatEntry === 'function' "
        "&& typeof openFilePreview === 'function' "
        "&& typeof parseFileUri === 'function'",
        timeout=10000,
    )
    # Stop background polling cleanly so refreshAll cannot wipe #chat mid-test.
    page.evaluate(
        """() => {
            Object.defineProperty(document, 'hidden', {configurable: true, value: true});
            document.dispatchEvent(new Event('visibilitychange'));
        }"""
    )
    page.wait_for_function(
        "() => !_pollCanRun() && !refreshInProgress "
        "&& _pollTimers.size === 0 && _pollInFlight.size === 0",
        timeout=10000,
    )
    page.evaluate(
        """() => {
            selectedAgent = null;
            if (eventSource) { eventSource.close(); eventSource = null; }
            document.getElementById('chat').innerHTML = '';
        }"""
    )
    return page


def test_owner_screenshot_callout_link_modal_raw_toggle_copy_and_nested_links(
    dashboard_browser: Browser,
):
    fetched: list[str] = []
    verdict_md = "\n".join(
        [
            "# Master Verdict",
            "",
            "> [!info] **Итог аудита** — 15/15 пройдено",
            "",
            "Смотри [sub.py](file:///tmp/sub.py#L3-L5) и [details.md](./details.md).",
        ]
    )
    details_md = "# Details\n\nДополнительные подробности по проверке."
    sub_py = "\n".join(
        [
            "def line_one():",
            "    x = 1",
            "    y = 2  # highlight start",
            "    z = x + y",
            "    return z  # highlight end",
            "# line six",
        ]
    )
    page = _open_modal_test_page(
        dashboard_browser,
        {
            OWNER_VERDICT_PATH: verdict_md,
            "/home/exampleuser/projects/relay-hub/docs/audits/gd-skills-eval-2026-12-11/details.md": details_md,
            "/tmp/sub.py": sub_py,
        },
        fetched,
    )
    try:
        before_url = page.url
        page.evaluate(
            """(md) => {
                window.__copiedText = null;
                Object.defineProperty(navigator, 'clipboard', {
                    configurable: true,
                    value: {
                        writeText(txt) {
                            window.__copiedText = txt;
                            return Promise.resolve();
                        },
                    },
                });
                addChatEntry('text', md, '2026-12-11T11:37:00Z', null, {id: 143301});
            }""",
            OWNER_SCREENSHOT_MD,
        )

        callout = page.locator("#chat .rich-callout.rich-ok").last
        expect(callout).to_be_visible()
        callout_text = callout.inner_text()
        assert "[MASTER_VERDICT.md](file:///" not in callout_text
        assert "file:///" not in callout_text

        link = callout.locator("a.file-ref-link")
        expect(link).to_have_count(1)
        expect(link).to_have_attribute("href", "#")
        expect(link).to_have_attribute("data-file-path", OWNER_VERDICT_PATH)
        expect(link).to_have_text("MASTER_VERDICT.md")
        assert page.locator('#chat a[href^="file:"]').count() == 0

        # Clicking opens modal without navigating away.
        link.click()
        modal = page.locator("#file-preview-modal")
        expect(modal).to_be_visible()
        assert page.url == before_url
        assert fetched[-1] == OWNER_VERDICT_PATH
        expect(page.locator("#file-preview-path")).to_have_text(OWNER_VERDICT_PATH)
        expect(page.locator("#file-preview-content h1")).to_have_text("Master Verdict")
        expect(page.locator("#file-preview-content .rich-callout.rich-info")).to_be_visible()

        # Copy path button copies the exact clean path.
        copy_btn = page.locator("#file-preview-copy-path")
        expect(copy_btn).to_be_visible()
        copy_btn.click()
        page.wait_for_function("() => window.__copiedText !== null")
        assert page.evaluate("window.__copiedText") == OWNER_VERDICT_PATH

        # Raw / Rendered toggle works for .md files.
        toggle_btn = page.locator("#file-preview-toggle-raw")
        expect(toggle_btn).to_be_visible()
        expect(toggle_btn).to_have_attribute("aria-pressed", "false")
        toggle_btn.click()
        expect(toggle_btn).to_have_attribute("aria-pressed", "true")
        expect(page.locator("#file-preview-content .fp-code-lines .fp-line")).to_have_count(5)
        expect(page.locator("#file-preview-content .fp-line-num").first).to_have_text("1")

        # Toggle back to rendered Markdown.
        toggle_btn.click()
        expect(toggle_btn).to_have_attribute("aria-pressed", "false")
        expect(page.locator("#file-preview-content h1")).to_have_text("Master Verdict")

        # Clicking a relative link inside the modal resolves against current file's directory.
        page.locator('#file-preview-content a[href="./details.md"]').click()
        expect(page.locator("#file-preview-content h1")).to_have_text("Details")
        assert fetched[-1].endswith("/gd-skills-eval-2026-12-11/details.md")

        # Close modal, re-open MASTER_VERDICT.md, and click nested file:/// link with #L3-L5.
        page.keyboard.press("Escape")
        expect(modal).to_be_hidden()
        link.click()
        expect(page.locator("#file-preview-content h1")).to_have_text("Master Verdict")
        nested = page.locator('#file-preview-content a.file-ref-link[data-file-path="/tmp/sub.py"]')
        expect(nested).to_have_count(1)
        expect(nested).to_have_attribute("data-file-lines", "L3-L5")
        nested.click()

        # Verify code preview highlights lines 3..5 and did NOT pass #L3-L5 to API.
        expect(page.locator("#file-preview-path")).to_have_text("/tmp/sub.py")
        expect(page.locator("#file-preview-lines")).to_be_visible()
        expect(page.locator("#file-preview-lines")).to_have_text("L3-L5")
        expect(page.locator("#file-preview-toggle-raw")).to_be_hidden()

        hl_lines = page.locator("#file-preview-content .fp-line.fp-line-hl")
        expect(hl_lines).to_have_count(3)
        assert fetched[-1] == "/tmp/sub.py"
        hl_nums = hl_lines.evaluate_all("els => els.map(e => e.dataset.line)")
        assert hl_nums == ["3", "4", "5"]
        assert page.locator('#file-preview-content .fp-line[data-line="2"].fp-line-hl').count() == 0
        assert page.locator('#file-preview-content .fp-line[data-line="6"].fp-line-hl').count() == 0
    finally:
        page.close()


def test_file_links_in_paragraphs_lists_tables_bold_badges_callouts_bare_and_code_untouched(
    dashboard_browser: Browser,
):
    fetched: list[str] = []
    page = _open_modal_test_page(
        dashboard_browser,
        {"/tmp/bare.py": "a = 1\nb = 2\nc = 3\n"},
        fetched,
    )
    try:
        md = "\n".join(
            [
                "Параграф: [para.py](file:///tmp/para.py) и **[bold.py](file:///tmp/bold.py#L4)**.",
                "",
                "- Список: [list.md](file:///tmp/list.md#L10-L20)",
                "- Бейдж: :ok[готов [badge.md](file:///tmp/badge.md)]",
                "",
                "| Файл | Статус |",
                "| --- | --- |",
                "| [table.js](file:///tmp/table.js#L7) | OK |",
                "",
                "> [!warn] Заголовок с [title.py](file:///tmp/title.py)",
                "> Тело с [body.py](file:///tmp/body.py#L10-L20) и голой ссылкой (file:///tmp/bare.py#L1-L2, см. также file:///tmp/bare2.py;).",
                "",
                "Инлайн-код `file:///tmp/inline_code.py` не трогаем.",
                "",
                "```bash",
                "echo file:///tmp/fenced_code.py#L1-L5",
                "```",
            ]
        )
        page.evaluate(
            "(md) => addChatEntry('text', md, '2026-12-11T11:38:00Z', null, {id: 143302})",
            md,
        )

        bubble = page.locator("#chat > .chat-bot").last
        paths = bubble.locator("a.file-ref-link").evaluate_all(
            "els => els.map(e => ({path: e.dataset.filePath, lines: e.dataset.fileLines || '', href: e.getAttribute('href')}))"
        )
        by_path = {item["path"]: item for item in paths}

        for expected_path, expected_lines in [
            ("/tmp/para.py", ""),
            ("/tmp/bold.py", "L4"),
            ("/tmp/list.md", "L10-L20"),
            ("/tmp/badge.md", ""),
            ("/tmp/table.js", "L7"),
            ("/tmp/title.py", ""),
            ("/tmp/body.py", "L10-L20"),
            ("/tmp/bare.py", "L1-L2"),
            ("/tmp/bare2.py", ""),
        ]:
            assert expected_path in by_path, f"Missing {expected_path} in {paths}"
            assert by_path[expected_path]["lines"] == expected_lines
            assert by_path[expected_path]["href"] == "#"

        # Fenced code and inline code must NOT be converted into .file-ref-link.
        assert "/tmp/inline_code.py" not in by_path
        assert "/tmp/fenced_code.py" not in by_path
        assert bubble.locator("pre a.file-ref-link").count() == 0
        assert bubble.locator("code a.file-ref-link").count() == 0
        assert bubble.locator('a[href^="file:"]').count() == 0

        # Trailing punctuation stripped cleanly on bare file:/// links.
        body_text = bubble.locator(".rich-callout-body").inner_text()
        assert "/tmp/bare.py" in body_text
        assert ";)." in body_text

        # Clicking bare autolinked file:/// opens modal with clean path & lines.
        bubble.locator('a.file-ref-link[data-file-path="/tmp/bare.py"]').click()
        expect(page.locator("#file-preview-modal")).to_be_visible()
        assert fetched[-1] == "/tmp/bare.py"
        expect(page.locator("#file-preview-lines")).to_have_text("L1-L2")
        expect(page.locator("#file-preview-content .fp-line.fp-line-hl")).to_have_count(2)
    finally:
        page.close()


def test_xss_safety_and_modal_close_paths(dashboard_browser: Browser):
    fetched: list[str] = []
    page = _open_modal_test_page(
        dashboard_browser,
        {"/tmp/safe.py": "print('ok')\n"},
        fetched,
    )
    try:
        malicious_md = "\n".join(
            [
                '> [!err] [evil](file:///tmp/a"onclick="window.__xss=1) [xss](javascript:window.__xss=2) [ok](file:///tmp/safe.py)',
                "",
                '[evil2](file:///tmp/b"onclick="window.__xss=3) [xss2](javascript:window.__xss=4)',
                '<a href="file:///tmp/c" onclick="window.__xss=5">raw</a>',
                '<a href="file:///tmp/%00null">nullbyte</a>',
            ]
        )
        page.evaluate(
            """(md) => {
                window.__xss = 0;
                addChatEntry('text', md, '2026-12-11T11:39:00Z', null, {id: 143303});
            }""",
            malicious_md,
        )

        bubble = page.locator("#chat > .chat-bot").last
        assert bubble.locator('a[href^="file:"]').count() == 0
        assert bubble.locator('a[href^="javascript:"]').count() == 0
        assert bubble.locator("[onclick]").count() == 0
        assert bubble.locator("[onerror]").count() == 0
        assert page.evaluate("window.__xss") == 0

        # Clicking evil link must not run JS (close modal if a file-ref click opens it).
        evil_links = bubble.locator("a")
        for idx in range(evil_links.count()):
            text = evil_links.nth(idx).inner_text().strip()
            if text in {"evil", "evil2", "raw"}:
                evil_links.nth(idx).click()
                if page.locator("#file-preview-modal").is_visible():
                    page.keyboard.press("Escape")
                    expect(page.locator("#file-preview-modal")).to_be_hidden()
        assert page.evaluate("window.__xss") == 0

        # Verify file-ref-link renders cleanly across all three dashboard themes.
        safe_link = bubble.locator('a.file-ref-link[data-file-path="/tmp/safe.py"]')
        for theme in ("winter-town", "winter-pines", "classic"):
            page.evaluate("(t) => { document.documentElement.dataset.theme = t; }", theme)
            box = safe_link.bounding_box()
            assert box and box["width"] > 20 and box["height"] > 12, f"Bad box in {theme}: {box}"

        # Close via Escape key.
        safe_link.click()
        modal = page.locator("#file-preview-modal")
        expect(modal).to_be_visible()
        page.keyboard.press("Escape")
        expect(modal).to_be_hidden()

        # Close via close button.
        safe_link.click()
        expect(modal).to_be_visible()
        page.locator("#file-preview-close").click()
        expect(modal).to_be_hidden()

        # Close via backdrop click outside the modal card.
        safe_link.click()
        expect(modal).to_be_visible()
        page.mouse.click(5, 5)
        expect(modal).to_be_hidden()
    finally:
        page.close()
