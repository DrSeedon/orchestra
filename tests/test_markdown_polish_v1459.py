"""Playwright tests for V-1459: Chat Markdown heading hierarchy/spacing & multi-line .rich-badge wrapping."""

from __future__ import annotations

import os
from pathlib import Path

from playwright.sync_api import Browser, Page, expect

from tests.test_frontend import (  # noqa: F401
    _open_tool_correlation_page,
    dashboard_browser,
)

ROOT = Path(__file__).resolve().parents[1]
CAPTURE_PATH = os.environ.get("V1459_CAPTURE_PATH", "")


def _open_markdown_polish_page(browser: Browser) -> tuple[Page, list[str], list[str]]:
    page = _open_tool_correlation_page(browser, compact_mode=False, language="ru")
    page.set_viewport_size({"width": 820, "height": 600})
    console_errors: list[str] = []
    page_errors: list[str] = []
    page.on(
        "console",
        lambda msg: console_errors.append(msg.text) if msg.type == "error" else None,
    )
    page.on("pageerror", lambda err: page_errors.append(str(err)))

    css_body = (ROOT / "app/static/css/style.css").read_text(encoding="utf-8")
    page.route(
        "**/static/css/style.css*",
        lambda route: route.fulfill(status=200, content_type="text/css", body=css_body),
    )
    # Reload style.css from the worktree in-place (preserving CSS cascade order before tailwind.css).
    page.evaluate(
        """() => {
            const oldLink = document.querySelector('link[href*="/static/css/style.css"]');
            const nextLink = document.createElement('link');
            nextLink.rel = 'stylesheet';
            nextLink.href = '/static/css/style.css?v1459test=1';
            if (oldLink && oldLink.parentNode) {
                oldLink.parentNode.insertBefore(nextLink, oldLink);
                oldLink.remove();
            } else {
                document.head.prepend(nextLink);
            }
        }"""
    )
    page.wait_for_function(
        """() => {
            const link = document.querySelector('link[href*="v1459test=1"]');
            return Boolean(link && link.sheet);
        }""",
        timeout=5000,
    )
    page.wait_for_function("() => Boolean(window.OrchestraAmbientThemes)", timeout=10000)
    page.evaluate(
        """() => {
            document.body.classList.add('sidebar-collapsed');
            window.OrchestraAmbientThemes.setTheme('snow');
        }"""
    )
    page.wait_for_timeout(120)
    return page, console_errors, page_errors


def test_v1459_chat_headings_after_callout_and_multiline_rich_badge(
    dashboard_browser: Browser,
):
    page, console_errors, page_errors = _open_markdown_polish_page(dashboard_browser)
    try:
        synthetic_md = "\n".join(
            [
                "> [!ok] Artifact uploaded (`id=1042`)",
                "> Synced **`report_bundle.ipynb`** (`336 KB`, `sha256: a1b2c3d4e5f6…` :ok[match=True]), status **Ready for review**.",
                "",
                "### Remaining checks across modules (current snapshot)",
                "- **Module A** (`.docx`) and **Module F** (`134` lines, `1` helper) — :ok[Clean] with no extra wrappers, both `ready`.",
                "- **Module B (`533` lines, `21` helpers), Module D (`605` lines, `27` helpers, `tidy_summary`), Module E (`655` lines, `29` helpers: `step_one`, `step_two`, `step_three`, `step_four`, `step_five`)** — :warn[This is a multi-word warning badge that wraps across two lines] (all three came from the same template revision and should stay aligned with the base syllabus).",
                "",
                "# Primary Heading",
                "## Secondary Heading",
                "### Tertiary Heading",
                "#### Quaternary Heading",
                "",
                "**Recommendation:** Keep `Modules B, D, E` unchanged unless requested directly.",
            ]
        )

        page.evaluate(
            """(md) => {
                const chat = document.getElementById('chat');
                if (chat) chat.innerHTML = '';
                addChatEntry('text', md, '2026-12-12T09:13:56Z', null, {id: 145901});
            }""",
            synthetic_md,
        )

        bubble = page.locator("#chat .chat-bot.markdown-body").last
        expect(bubble).to_be_visible()

        metrics = page.evaluate(
            """() => {
                const bubble = document.querySelector('#chat .chat-bot.markdown-body:last-of-type')
                    || [...document.querySelectorAll('#chat .chat-bot.markdown-body')].at(-1);
                const callout = bubble.querySelector('.rich-callout');
                const h3 = bubble.querySelector('h3');
                const h1 = bubble.querySelector('h1');
                const h2 = bubble.querySelector('h2');
                const h4 = bubble.querySelector('h4');
                const warnBadge = bubble.querySelector('.rich-badge.rich-warn');
                const okShortBadge = [...bubble.querySelectorAll('.rich-badge.rich-ok')]
                    .find(el => el.textContent.trim() === 'Clean');

                const bodyStyle = getComputedStyle(bubble);
                const h1Style = getComputedStyle(h1);
                const h2Style = getComputedStyle(h2);
                const h3Style = getComputedStyle(h3);
                const h4Style = getComputedStyle(h4);
                const warnStyle = getComputedStyle(warnBadge);

                const calloutRect = callout.getBoundingClientRect();
                const h3Rect = h3.getBoundingClientRect();
                const warnRects = [...warnBadge.getClientRects()].map(r => ({
                    top: r.top, bottom: r.bottom, left: r.left, right: r.right, height: r.height,
                }));
                const okShortRects = [...okShortBadge.getClientRects()].map(r => ({
                    top: r.top, bottom: r.bottom, height: r.height,
                }));

                return {
                    h3Tag: h3.tagName,
                    bodyFontSize: parseFloat(bodyStyle.fontSize),
                    bodyLineHeight: parseFloat(bodyStyle.lineHeight),
                    h1FontSize: parseFloat(h1Style.fontSize),
                    h2FontSize: parseFloat(h2Style.fontSize),
                    h3FontSize: parseFloat(h3Style.fontSize),
                    h4FontSize: parseFloat(h4Style.fontSize),
                    h1FontWeight: Number(h1Style.fontWeight),
                    h2FontWeight: Number(h2Style.fontWeight),
                    h3FontWeight: Number(h3Style.fontWeight),
                    h4FontWeight: Number(h4Style.fontWeight),
                    calloutToH3Gap: h3Rect.top - calloutRect.bottom,
                    warnBoxDecorationBreak: warnStyle.boxDecorationBreak || '',
                    warnWebkitBoxDecorationBreak: warnStyle.webkitBoxDecorationBreak || '',
                    warnRects,
                    okShortRects,
                };
            }"""
        )

        # 1. Headings rendered as semantic elements with bold typography & clear hierarchy
        assert metrics["h3Tag"] == "H3"
        assert metrics["h3FontWeight"] >= 600, f"Expected bold h3, got {metrics['h3FontWeight']}"
        assert metrics["h1FontWeight"] >= 600
        assert metrics["h2FontWeight"] >= 600
        assert metrics["h4FontWeight"] >= 600
        assert metrics["h3FontSize"] > metrics["bodyFontSize"], (
            f"Expected h3 fontSize ({metrics['h3FontSize']}) > body ({metrics['bodyFontSize']})"
        )
        assert (
            metrics["h1FontSize"]
            > metrics["h2FontSize"]
            > metrics["h3FontSize"]
            > metrics["h4FontSize"]
        ), f"Expected descending heading scale, got {metrics}"
        assert metrics["calloutToH3Gap"] >= 10, (
            f"h3 is glued to .rich-callout: gap={metrics['calloutToH3Gap']:.2f}px"
        )

        # 2. Multi-line .rich-badge cleanly clones border/radius and has zero vertical line collision
        clone_values = {
            metrics["warnBoxDecorationBreak"],
            metrics["warnWebkitBoxDecorationBreak"],
        }
        assert "clone" in clone_values, (
            f"Expected box-decoration-break: clone, got {clone_values}"
        )
        warn_rects = metrics["warnRects"]
        assert len(warn_rects) >= 2, (
            f"Expected long warning badge to wrap across >=2 lines at 820px viewport, got {warn_rects}"
        )
        for prev_rect, next_rect in zip(warn_rects, warn_rects[1:]):
            gap = next_rect["top"] - prev_rect["bottom"]
            assert gap >= 0, (
                f"Wrapped .rich-badge lines collide vertically: gap={gap:.2f}px ({prev_rect} vs {next_rect})"
            )

        # Short badge stays a clean single-line inline pill
        assert len(metrics["okShortRects"]) == 1

        # Optional visual verification screenshot (only when V1459_CAPTURE_PATH is set)
        if CAPTURE_PATH:
            bubble.scroll_into_view_if_needed()
            page.wait_for_timeout(80)
            bubble.screenshot(path=CAPTURE_PATH)

        assert console_errors == [], f"Console errors: {console_errors}"
        assert page_errors == [], f"Page errors: {page_errors}"
    finally:
        page.close()
