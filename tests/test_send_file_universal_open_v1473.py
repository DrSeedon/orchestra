"""Playwright E2E and contract tests for V-1473: universal send_file / send_files Open & clickable filenames."""

from __future__ import annotations

import json
import re
import zipfile
from pathlib import Path

from playwright.sync_api import Browser, Page, expect

from tests.test_file_preview_formats import (
    _build_synthetic_docx,
    _build_synthetic_pptx,
    _build_synthetic_xlsx,
)
from tests.test_frontend import (  # noqa: F401
    _goto_dashboard,
    dashboard_browser,
)

ROOT = Path(__file__).resolve().parents[1]


def _make_static_route(body: str, mime: str):
    def _handler(route):
        route.fulfill(status=200, content_type=mime, body=body)

    return _handler


def _route_worktree_assets(page: Page) -> None:
    assets = [
        ("**/static/js/app.js*", "app/static/js/app.js", "application/javascript"),
        ("**/static/js/chat.js*", "app/static/js/chat.js", "application/javascript"),
        ("**/static/js/file-preview-renderers.js*", "app/static/js/file-preview-renderers.js", "application/javascript"),
        ("**/static/js/i18n.js*", "app/static/js/i18n.js", "application/javascript"),
        ("**/static/js/utils.js*", "app/static/js/utils.js", "application/javascript"),
        ("**/static/css/style.css*", "app/static/css/style.css", "text/css"),
    ]
    for pattern, rel_path, mime in assets:
        body = (ROOT / rel_path).read_text(encoding="utf-8")
        page.route(pattern, _make_static_route(body, mime))


def _open_send_file_page(browser: Browser, *, language: str = "ru") -> tuple[Page, list[str], list[str]]:
    page = browser.new_page(viewport={"width": 1360, "height": 860})
    console_errors: list[str] = []
    page_errors: list[str] = []
    page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)
    page.on("pageerror", lambda err: page_errors.append(str(err)))

    _route_worktree_assets(page)
    _goto_dashboard(page, language)
    page.wait_for_function(
        "() => typeof addChatEntry === 'function' && typeof openFilePreview === 'function' "
        "&& typeof _isSendFilePreviewable === 'function'",
        timeout=10000,
    )
    page.evaluate(
        """() => {
            Object.defineProperty(document, 'hidden', {configurable: true, value: true});
            document.dispatchEvent(new Event('visibilitychange'));
            selectedAgent = null;
            if (eventSource) { eventSource.close(); eventSource = null; }
        }"""
    )
    page.wait_for_function(
        "() => !_pollCanRun() && !refreshInProgress "
        "&& _pollTimers.size === 0 && _pollInFlight.size === 0",
        timeout=10000,
    )
    return page, console_errors, page_errors


def _build_synthetic_ipynb(path: Path) -> None:
    nb = {
        "nbformat": 4,
        "nbformat_minor": 5,
        "metadata": {
            "kernelspec": {"display_name": "Python 3", "language": "python", "name": "python3"},
            "language_info": {"name": "python"},
        },
        "cells": [
            {
                "cell_type": "markdown",
                "metadata": {},
                "source": ["# Clustering Summary\n", "Synthetic notebook verification cell."],
            },
            {
                "cell_type": "code",
                "execution_count": 1,
                "metadata": {},
                "source": ["scores = [0.42, 0.58]\n", "print('silhouette:', max(scores))\n"],
                "outputs": [
                    {
                        "output_type": "stream",
                        "name": "stdout",
                        "text": ["silhouette: 0.58\n"],
                    }
                ],
            },
        ],
    }
    path.write_text(json.dumps(nb, ensure_ascii=False, indent=2), encoding="utf-8")


def _build_synthetic_pdf(path: Path) -> None:
    # Minimal valid single-page PDF document.
    pdf_bytes = (
        b"%PDF-1.4\n"
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n"
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n"
        b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 300 144] /Contents 4 0 R >> endobj\n"
        b"4 0 obj << /Length 44 >> stream\n"
        b"BT /F1 12 Tf 24 72 Td (Synthetic PDF) Tj ET\n"
        b"endstream endobj\n"
        b"xref\n0 5\n"
        b"0000000000 65535 f \n"
        b"0000000009 00000 n \n"
        b"0000000058 00000 n \n"
        b"0000000115 00000 n \n"
        b"0000000201 00000 n \n"
        b"trailer << /Size 5 /Root 1 0 R >>\n"
        b"startxref\n295\n%%EOF\n"
    )
    path.write_bytes(pdf_bytes)


def _emit_send_files(page: Page, paths: list[str], tool_use_id: str) -> None:
    page.evaluate(
        """({paths, toolUseId}) => {
            addChatEntry(
                'tool',
                'mcp__orchestra__send_files: ' + JSON.stringify({paths, caption: 'deliverables'}),
                null,
                null,
                {tool_use_id: toolUseId},
            );
            addChatEntry(
                'tool_result',
                `Files accepted; event_id=e; state=QUEUED; ${paths.length} files.`,
                null,
                null,
                {tool_use_id: toolUseId},
            );
        }""",
        {"paths": paths, "toolUseId": tool_use_id},
    )


def _emit_send_file(page: Page, path: str, tool_use_id: str) -> None:
    page.evaluate(
        """({path, toolUseId}) => {
            addChatEntry(
                'tool',
                'mcp__orchestra__send_file: ' + JSON.stringify({path, caption: 'single file'}),
                null,
                null,
                {tool_use_id: toolUseId},
            );
            addChatEntry(
                'tool_result',
                'File accepted; event_id=e; state=QUEUED.',
                null,
                null,
                {tool_use_id: toolUseId},
            );
        }""",
        {"path": path, "toolUseId": tool_use_id},
    )


def test_is_send_file_previewable_format_matrix(dashboard_browser: Browser):
    page, console_errors, page_errors = _open_send_file_page(dashboard_browser, language="en")
    try:
        previewable_samples = [
            # Documents, presentations, spreadsheets, notebooks
            "/tmp/deck.pptx", "/tmp/DECK.PPTX", "/tmp/doc.docx", "/tmp/sheet.xlsx",
            "/tmp/macro.xlsm", "/tmp/analysis.ipynb", "/tmp/report.pdf",
            # Archives, packages, books
            "/tmp/archive.zip", "/tmp/release.aab", "/tmp/app.apk",
            "/tmp/pkg-1.0.whl", "/tmp/lib.jar", "/tmp/book.epub",
            # Data, config, markup, docs
            "/tmp/table.csv", "/tmp/table.tsv", "/tmp/data.json", "/tmp/events.jsonl",
            "/tmp/stream.ndjson", "/tmp/notes.md", "/tmp/readme.markdown", "/tmp/plain.txt",
            "/tmp/run.log", "/tmp/cfg.yaml", "/tmp/cfg.yml", "/tmp/pyproject.toml",
            "/tmp/feed.xml", "/tmp/settings.ini", "/tmp/app.cfg", "/tmp/nginx.conf",
            "/tmp/.env.example", "/tmp/icon.svg", "/tmp/page.html", "/tmp/page.htm",
            # Media
            "/tmp/shot.png", "/tmp/photo.jpg", "/tmp/photo.jpeg", "/tmp/anim.gif",
            "/tmp/pic.webp", "/tmp/raw.bmp", "/tmp/fav.ico", "/tmp/clip.mp4",
            "/tmp/clip.webm", "/tmp/clip.mov", "/tmp/clip.m4v", "/tmp/audio.mp3",
            "/tmp/voice.ogg", "/tmp/voice.oga", "/tmp/sound.wav", "/tmp/track.m4a",
            "/tmp/voice.opus", "/tmp/lossless.flac",
            # Source code & scripts
            "/tmp/main.py", "/tmp/index.js", "/tmp/mod.mjs", "/tmp/mod.cjs",
            "/tmp/app.ts", "/tmp/ui.tsx", "/tmp/ui.jsx", "/tmp/style.css",
            "/tmp/theme.scss", "/tmp/vars.less", "/tmp/run.sh", "/tmp/init.bash",
            "/tmp/env.zsh", "/tmp/query.sql", "/tmp/Player.cs", "/tmp/core.cpp",
            "/tmp/core.cc", "/tmp/core.c", "/tmp/core.h", "/tmp/core.hpp",
            "/tmp/server.go", "/tmp/lib.rs", "/tmp/Main.java", "/tmp/App.kt",
            "/tmp/View.swift", "/tmp/task.rb", "/tmp/index.php", "/tmp/model.r",
            "/tmp/game.lua", "/tmp/deploy.ps1", "/tmp/build.bat", "/tmp/app.dockerfile",
            "/tmp/Dockerfile", "/tmp/Makefile", "/tmp/main.tf", "/tmp/api.proto",
            "/tmp/schema.graphql", "/tmp/fix.diff", "/tmp/fix.patch",
        ]
        non_previewable_samples = [
            "/tmp/installer.exe",
            "/tmp/payload.bin",
            "/tmp/libnative.so",
            "/tmp/plugin.dll",
            "/tmp/disk.iso",
            "/tmp/cache.pyc",
            "",
        ]

        result = page.evaluate(
            """({pos, neg}) => ({
                falseNegatives: pos.filter(p => !_isSendFilePreviewable(p)),
                falsePositives: neg.filter(p => _isSendFilePreviewable(p)),
            })""",
            {"pos": previewable_samples, "neg": non_previewable_samples},
        )
        assert result["falseNegatives"] == []
        assert result["falsePositives"] == []
        assert console_errors == []
        assert page_errors == []
    finally:
        page.close()


def test_send_files_universal_open_and_clickable_filenames(
    dashboard_browser: Browser,
    tmp_path: Path,
):
    html_path = tmp_path / "report.html"
    html_path.write_text("<!doctype html><html><body><h1>Interactive Report</h1></body></html>", encoding="utf-8")
    ipynb_path = tmp_path / "clustering.ipynb"
    _build_synthetic_ipynb(ipynb_path)
    pptx_path = tmp_path / "presentation.pptx"
    _build_synthetic_pptx(pptx_path)
    xlsx_path = tmp_path / "metrics.xlsx"
    _build_synthetic_xlsx(xlsx_path)
    docx_path = tmp_path / "summary.docx"
    _build_synthetic_docx(docx_path)
    pdf_path = tmp_path / "brief.pdf"
    _build_synthetic_pdf(pdf_path)
    py_path = tmp_path / "script.py"
    py_path.write_text("def compute_clusters(k: int) -> int:\n    return k * 2\n", encoding="utf-8")
    zip_path = tmp_path / "bundle.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("readme.txt", "Archive entry content")
    exe_path = tmp_path / "tool.exe"
    exe_path.write_bytes(b"MZ\x90\x00\x03\x00\x00\x00")

    paths = [
        str(html_path),
        str(ipynb_path),
        str(pptx_path),
        str(xlsx_path),
        str(docx_path),
        str(pdf_path),
        str(py_path),
        str(exe_path),
    ]

    page, console_errors, page_errors = _open_send_file_page(dashboard_browser, language="ru")
    try:
        _emit_send_files(page, paths, "send-files-v1473")

        card = page.locator('[data-tool-raw-name="mcp__orchestra__send_files"]')
        rows = card.locator(".sf-file-item")
        expect(rows).to_have_count(len(paths))

        # First 7 rows are previewable: each has clickable filename + Open + Download (2 buttons).
        for idx in range(7):
            row = rows.nth(idx)
            expect(row.locator("a.sf-file-name-link")).to_have_count(1)
            expect(row.locator("button")).to_have_count(2)
            expect(row.get_by_role("button", name=re.compile("Открыть"))).to_have_count(1)
            expect(row.get_by_role("button", name=re.compile("Скачать"))).to_have_count(1)

        # Last row (.exe) is not previewable: plain div filename + Download only (1 button).
        exe_row = rows.nth(7)
        expect(exe_row.locator("a.sf-file-name-link")).to_have_count(0)
        expect(exe_row.locator(".sf-file-name")).to_have_text("tool.exe")
        expect(exe_row.locator("button")).to_have_count(1)
        expect(exe_row.get_by_role("button", name=re.compile("Скачать"))).to_have_count(1)

        modal = page.locator("#file-preview-modal")
        content = page.locator("#file-preview-content")

        # 1. Click filename link on .pptx -> renders ordered slides inside #file-preview-modal
        rows.nth(2).locator("a.sf-file-name-link").click()
        expect(modal).to_be_visible()
        expect(content.locator(".fp-slide-card")).to_have_count(2, timeout=10000)
        expect(content.locator(".fp-slide-card").nth(0)).to_contain_text("Opening Agenda")
        expect(content.locator(".fp-slide-card").nth(1)).to_contain_text("Metrics Breakdown")
        expect(page.locator("#file-preview-open")).to_be_hidden()
        expect(page.locator("#file-preview-download")).to_be_visible()
        page.locator("#file-preview-close").click()
        expect(modal).to_be_hidden()

        # 2. Click filename link on .ipynb -> renders notebook markdown + code + stdout output
        rows.nth(1).locator("a.sf-file-name-link").click()
        expect(modal).to_be_visible()
        expect(content.locator(".fp-nb-cell")).to_have_count(2, timeout=10000)
        expect(content).to_contain_text("Clustering Summary")
        expect(content).to_contain_text("silhouette: 0.58")
        page.locator("#file-preview-close").click()
        expect(modal).to_be_hidden()

        # 3. Click filename link on .xlsx -> renders spreadsheet table
        rows.nth(3).locator("a.sf-file-name-link").click()
        expect(modal).to_be_visible()
        expect(content.locator(".fp-data-table")).to_be_visible(timeout=10000)
        expect(content.locator(".fp-data-table tbody")).to_contain_text("Sparse Col C")
        page.locator("#file-preview-close").click()
        expect(modal).to_be_hidden()

        # 4. Click filename link on .docx -> renders document paragraphs & table
        rows.nth(4).locator("a.sf-file-name-link").click()
        expect(modal).to_be_visible()
        expect(content.locator(".fp-docx-doc")).to_be_visible(timeout=10000)
        expect(content.locator(".fp-docx-doc h1")).to_have_text("Project Proposal")
        page.locator("#file-preview-close").click()
        expect(modal).to_be_hidden()

        # 5. Click filename link on .pdf -> renders PDF iframe + keeps modal new-tab Open button
        rows.nth(5).locator("a.sf-file-name-link").click()
        expect(modal).to_be_visible()
        expect(content.locator("iframe")).to_have_count(1, timeout=10000)
        expect(page.locator("#file-preview-open")).to_be_visible()
        page.locator("#file-preview-close").click()
        expect(modal).to_be_hidden()

        # 6. Click filename link on .html -> renders sandboxed HTML preview + keeps modal new-tab Open button
        rows.nth(0).locator("a.sf-file-name-link").click()
        expect(modal).to_be_visible()
        html_frame = content.locator("iframe.fp-html-frame")
        expect(html_frame).to_have_count(1, timeout=10000)
        expect(html_frame).to_have_attribute("sandbox", "allow-scripts")
        expect(page.locator("#file-preview-open")).to_be_visible()
        page.locator("#file-preview-close").click()
        expect(modal).to_be_hidden()

        # 6b. Click 🔗 Open button on send_files .html -> opens raw URL in new tab (_blank, noopener), never modal
        opened_batch = page.evaluate(
            """() => {
                const calls = [];
                const origOpen = window.open;
                window.open = (url, target, features) => { calls.push({url, target, features}); return null; };
                try {
                    const row = document.querySelectorAll('.sf-file-item')[0];
                    const openBtn = Array.from(row.querySelectorAll('button')).find(b => b.textContent.includes('Открыть'));
                    openBtn.click();
                } finally {
                    window.open = origOpen;
                }
                return calls;
            }"""
        )
        assert len(opened_batch) == 1
        assert "/api/files/raw?path=" in opened_batch[0]["url"]
        assert "report.html" in opened_batch[0]["url"]
        assert "download=1" not in opened_batch[0]["url"]
        assert opened_batch[0]["target"] == "_blank"
        assert opened_batch[0]["features"] == "noopener"
        expect(modal).to_be_hidden()

        # 7. Click filename link on .py -> renders line-numbered syntax-highlighted code
        rows.nth(6).locator("a.sf-file-name-link").click()
        expect(modal).to_be_visible()
        expect(content.locator(".fp-code-lines")).to_contain_text("compute_clusters", timeout=10000)
        page.locator("#file-preview-close").click()
        expect(modal).to_be_hidden()

        # 8. Download button strictly downloads (download=1) and never opens #file-preview-modal
        downloaded = page.evaluate(
            """() => {
                const calls = [];
                const origClick = HTMLAnchorElement.prototype.click;
                HTMLAnchorElement.prototype.click = function() {
                    calls.push({href: this.getAttribute('href'), download: this.getAttribute('download')});
                };
                try {
                    const row = document.querySelectorAll('.sf-file-item')[2];
                    const dlBtn = Array.from(row.querySelectorAll('button')).find(b => b.textContent.includes('Скачать'));
                    dlBtn.click();
                } finally {
                    HTMLAnchorElement.prototype.click = origClick;
                }
                return calls;
            }"""
        )
        assert len(downloaded) == 1
        assert "download=1" in downloaded[0]["href"]
        assert downloaded[0]["download"] == "presentation.pptx"
        expect(modal).to_be_hidden()

        # 9. Verify .zip also opens in modal via clickable filename in send_files
        _emit_send_files(page, [str(zip_path)], "send-files-zip-v1473")
        zip_card = page.locator('[data-tool-raw-name="mcp__orchestra__send_files"]').nth(1)
        zip_card.locator(".sf-file-item").first.locator("a.sf-file-name-link").click()
        expect(modal).to_be_visible()
        expect(content.locator(".fp-zip-table tbody tr")).to_have_count(1, timeout=10000)
        page.locator("#file-preview-close").click()

        assert console_errors == []
        assert page_errors == []
    finally:
        page.close()


def test_single_send_file_universal_open_clickable_filename_and_fallback(
    dashboard_browser: Browser,
    tmp_path: Path,
):
    pptx_path = tmp_path / "single-deck.pptx"
    _build_synthetic_pptx(pptx_path)
    exe_path = tmp_path / "single-bin.exe"
    exe_path.write_bytes(b"MZ\x90\x00")

    page, console_errors, page_errors = _open_send_file_page(dashboard_browser, language="ru")
    try:
        _emit_send_file(page, str(pptx_path), "send-file-pptx-v1473")
        _emit_send_file(page, str(exe_path), "send-file-exe-v1473")

        cards = page.locator('[data-tool-raw-name="mcp__orchestra__send_file"]')
        expect(cards).to_have_count(2)

        pptx_card = cards.nth(0)
        expect(pptx_card.locator("a.sf-file-name-link")).to_have_count(1)
        expect(pptx_card.locator("a.sf-file-name-link")).to_have_text("single-deck.pptx")
        expect(pptx_card.get_by_role("button", name=re.compile("Открыть"))).to_have_count(1)
        expect(pptx_card.get_by_role("button", name=re.compile("Скачать"))).to_have_count(1)

        exe_card = cards.nth(1)
        expect(exe_card.locator("a.sf-file-name-link")).to_have_count(0)
        expect(exe_card.locator(".sf-file-name")).to_have_text("single-bin.exe")
        expect(exe_card.get_by_role("button", name=re.compile("Открыть"))).to_have_count(0)
        expect(exe_card.get_by_role("button", name=re.compile("Скачать"))).to_have_count(1)

        modal = page.locator("#file-preview-modal")
        content = page.locator("#file-preview-content")

        # Click 🔗 Open button on single send_file -> opens new tab (_blank, noopener), never modal
        opened_single = page.evaluate(
            """() => {
                const calls = [];
                const origOpen = window.open;
                window.open = (url, target, features) => { calls.push({url, target, features}); return null; };
                try {
                    const card = document.querySelector('[data-tool-raw-name="mcp__orchestra__send_file"]');
                    const openBtn = Array.from(card.querySelectorAll('button')).find(b => b.textContent.includes('Открыть'));
                    openBtn.click();
                } finally {
                    window.open = origOpen;
                }
                return calls;
            }"""
        )
        assert len(opened_single) == 1
        assert "/api/files/raw?path=" in opened_single[0]["url"]
        assert "single-deck.pptx" in opened_single[0]["url"]
        assert "download=1" not in opened_single[0]["url"]
        assert opened_single[0]["target"] == "_blank"
        assert opened_single[0]["features"] == "noopener"
        expect(modal).to_be_hidden()

        # Click filename link on single send_file .pptx -> still opens modal preview
        pptx_card.locator("a.sf-file-name-link").click()
        expect(modal).to_be_visible()
        expect(content.locator(".fp-slide-card")).to_have_count(2, timeout=10000)
        expect(content.locator(".fp-slide-card").nth(0)).to_contain_text("Opening Agenda")
        page.locator("#file-preview-close").click()
        expect(modal).to_be_hidden()

        # Graceful fallback when openFilePreview is unavailable on filename link click
        opened_urls = page.evaluate(
            """() => {
                const calls = [];
                const origOpen = window.open;
                const origPreview = window.openFilePreview;
                window.open = (url, target, features) => { calls.push({url, target, features}); return null; };
                window.openFilePreview = undefined;
                try {
                    const card = document.querySelector('[data-tool-raw-name="mcp__orchestra__send_file"]');
                    card.querySelector('a.sf-file-name-link').click();
                } finally {
                    window.open = origOpen;
                    window.openFilePreview = origPreview;
                }
                return calls;
            }"""
        )
        assert len(opened_urls) == 1
        assert "/api/files/raw?path=" in opened_urls[0]["url"]
        assert "download=1" not in opened_urls[0]["url"]
        assert opened_urls[0]["target"] == "_blank"
        assert opened_urls[0]["features"] == "noopener"

        assert console_errors == []
        assert page_errors == []
    finally:
        page.close()
