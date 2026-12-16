"""Playwright tests for V-1434: universal zero-restart File Preview Modal renderers."""

from __future__ import annotations

import base64
import json
import os
import shutil
import struct
import zipfile
import zlib
from pathlib import Path
from xml.sax.saxutils import escape, quoteattr

from playwright.sync_api import Browser, Page, expect

from tests.test_frontend import (  # noqa: F401
    _goto_dashboard,
    dashboard_browser,
)

ROOT = Path(__file__).resolve().parents[1]
WORKBOOK_SHEETS = ("Позиции", "Условия", "Риски", "Характеристики ТЗ", "Документы", "Выжимка")
SYNTHETIC_WORKBOOK_ID = "0008123456700000042"

# Valid 8x6 solid teal PNG generated deterministically without external deps.
def _make_png_bytes(width: int = 8, height: int = 6, rgb: tuple[int, int, int] = (45, 212, 191)) -> bytes:
    def _chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    raw_rows = b"".join(b"\x00" + bytes(rgb) * width for _ in range(height))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", zlib.compress(raw_rows))
        + _chunk(b"IEND", b"")
    )


def _make_static_route(body: str, mime: str):
    def _handler(route):
        route.fulfill(status=200, content_type=mime, body=body)
    return _handler


def _route_worktree_assets(page: Page) -> None:
    """Serve branch static assets directly from this worktree."""
    assets = [
        ("**/static/js/app.js*", "app/static/js/app.js", "application/javascript"),
        ("**/static/js/file-preview-renderers.js*", "app/static/js/file-preview-renderers.js", "application/javascript"),
        ("**/static/js/i18n.js*", "app/static/js/i18n.js", "application/javascript"),
        ("**/static/js/utils.js*", "app/static/js/utils.js", "application/javascript"),
        ("**/static/css/style.css*", "app/static/css/style.css", "text/css"),
    ]
    for pattern, rel_path, mime in assets:
        body = (ROOT / rel_path).read_text(encoding="utf-8")
        page.route(pattern, _make_static_route(body, mime))


def _open_preview_page(
    browser: Browser,
    *,
    language: str = "ru",
    viewport: dict[str, int] | None = None,
) -> Page:
    page = browser.new_page(viewport=viewport or {"width": 1360, "height": 860})
    _route_worktree_assets(page)
    _goto_dashboard(page, language)
    page.wait_for_function(
        "() => typeof openFilePreview === 'function' && typeof closeFilePreview === 'function'",
        timeout=10000,
    )
    # Pause background polling cleanly so refreshAll cannot disturb the modal.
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
    return page


def _build_synthetic_xlsx(path: Path) -> None:
    """Create an .xlsx with sharedStrings, serial date, sparse col C2, merge A1:B1, and XSS."""
    xss = "<img src=x onerror=window.__xss=1>"
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "xl/workbook.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            '<sheets><sheet name="Summary" sheetId="1" r:id="rId1"/></sheets>'
            "</workbook>",
        )
        zf.writestr(
            "xl/_rels/workbook.xml.rels",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
            '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/sharedStrings" Target="sharedStrings.xml"/>'
            '<Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
            "</Relationships>",
        )
        zf.writestr(
            "xl/sharedStrings.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" count="4" uniqueCount="4">'
            "<si><t>Header Span</t></si>"
            "<si><t>Date</t></si>"
            f"<si><t>{xss.replace('<', '&lt;').replace('>', '&gt;')}</t></si>"
            "<si><t>Sparse Col C</t></si>"
            "</sst>",
        )
        zf.writestr(
            "xl/styles.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<cellXfs count="2">'
            '<xf numFmtId="0" fontId="0" fillId="0" borderId="0"/>'
            '<xf numFmtId="14" fontId="0" fillId="0" borderId="0" applyNumberFormat="1"/>'
            "</cellXfs>"
            "</styleSheet>",
        )
        zf.writestr(
            "xl/worksheets/sheet1.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            "<sheetData>"
            '<row r="1">'
            '<c r="A1" t="s"><v>0</v></c>'
            '<c r="C1" t="s"><v>1</v></c>'
            "</row>"
            '<row r="2">'
            '<c r="A2" t="s"><v>2</v></c>'
            '<c r="C2" s="1"><v>45658</v></c>'
            "</row>"
            '<row r="3">'
            '<c r="C3" t="s"><v>3</v></c>'
            "</row>"
            "</sheetData>"
            '<mergeCells count="1"><mergeCell ref="A1:B1"/></mergeCells>'
            "</worksheet>",
        )


def _build_synthetic_docx(path: Path) -> None:
    """Create a .docx with Heading1, bold/italic, table, embedded PNG, and XSS payload."""
    png = _make_png_bytes(16, 12, (99, 102, 241))
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("word/media/pic1.png", png)
        zf.writestr(
            "word/_rels/document.xml.rels",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rIdImg1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="media/pic1.png"/>'
            "</Relationships>",
        )
        zf.writestr(
            "word/document.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
            'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
            "<w:body>"
            "<w:p><w:pPr><w:pStyle w:val=\"Heading1\"/></w:pPr>"
            "<w:r><w:t>Project Proposal</w:t></w:r></w:p>"
            "<w:p>"
            "<w:r><w:rPr><w:b/></w:rPr><w:t>BoldText</w:t></w:r>"
            "<w:r><w:t xml:space=\"preserve\"> and </w:t></w:r>"
            "<w:r><w:rPr><w:i/></w:rPr><w:t>ItalicText</w:t></w:r>"
            "<w:r><w:t xml:space=\"preserve\"> &lt;script&gt;window.__xss=2&lt;/script&gt;</w:t></w:r>"
            "</w:p>"
            "<w:p><w:r><w:drawing><a:blip r:embed=\"rIdImg1\"/></w:drawing></w:r></w:p>"
            "<w:tbl>"
            "<w:tr><w:tc><w:p><w:r><w:t>ColA</w:t></w:r></w:p></w:tc>"
            "<w:tc><w:p><w:r><w:t>ColB</w:t></w:r></w:p></w:tc></w:tr>"
            "<w:tr><w:tc><w:p><w:r><w:t>Val1</w:t></w:r></w:p></w:tc>"
            "<w:tc><w:p><w:r><w:t>Val2</w:t></w:r></w:p></w:tc></w:tr>"
            "</w:tbl>"
            "</w:body></w:document>",
        )


def _build_synthetic_pptx(path: Path) -> None:
    """Create a 2-slide .pptx where presentation.xml orders slide2 BEFORE slide1."""
    png = _make_png_bytes(20, 14, (245, 158, 11))
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("ppt/media/chart.png", png)
        zf.writestr(
            "ppt/presentation.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<p:presentation xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            "<p:sldIdLst>"
            '<p:sldId id="256" r:id="rIdFirst"/>'
            '<p:sldId id="257" r:id="rIdSecond"/>'
            "</p:sldIdLst>"
            "</p:presentation>",
        )
        zf.writestr(
            "ppt/_rels/presentation.xml.rels",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rIdFirst" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide" Target="slides/slide2.xml"/>'
            '<Relationship Id="rIdSecond" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide" Target="slides/slide1.xml"/>'
            "</Relationships>",
        )
        zf.writestr(
            "ppt/slides/_rels/slide2.xml.rels",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rIdPic" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="../media/chart.png"/>'
            "</Relationships>",
        )
        # Slide 2 is ordered FIRST in presentation.xml
        zf.writestr(
            "ppt/slides/slide2.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
            'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            "<p:cSld><p:spTree>"
            "<p:sp><p:nvSpPr><p:nvPr><p:ph type=\"title\"/></p:nvPr></p:nvSpPr>"
            "<p:txBody><a:p><a:r><a:t>Opening Agenda</a:t></a:r></a:p></p:txBody></p:sp>"
            "<p:sp><p:txBody>"
            "<a:p><a:pPr lvl=\"1\"><a:buChar char=\"•\"/></a:pPr><a:r><a:t>First Bullet Point</a:t></a:r></a:p>"
            "</p:txBody></p:sp>"
            "<p:pic><p:blipFill><a:blip r:embed=\"rIdPic\"/></p:blipFill></p:pic>"
            "</p:spTree></p:cSld></p:sld>",
        )
        # Slide 1 is ordered SECOND in presentation.xml and contains a table
        zf.writestr(
            "ppt/slides/slide1.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
            'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
            "<p:cSld><p:spTree>"
            "<p:sp><p:nvSpPr><p:nvPr><p:ph type=\"title\"/></p:nvPr></p:nvSpPr>"
            "<p:txBody><a:p><a:r><a:t>Metrics Breakdown</a:t></a:r></a:p></p:txBody></p:sp>"
            "<p:graphicFrame><a:graphic><a:graphicData><a:tbl>"
            "<a:tr><a:tc><a:txBody><a:p><a:r><a:t>KPI</a:t></a:r></a:p></a:txBody></a:tc>"
            "<a:tc><a:txBody><a:p><a:r><a:t>Target</a:t></a:r></a:p></a:txBody></a:tc></a:tr>"
            "<a:tr><a:tc><a:txBody><a:p><a:r><a:t>ROAS</a:t></a:r></a:p></a:txBody></a:tc>"
            "<a:tc><a:txBody><a:p><a:r><a:t>150%</a:t></a:r></a:p></a:txBody></a:tc></a:tr>"
            "</a:tbl></a:graphicData></a:graphic></p:graphicFrame>"
            "</p:spTree></p:cSld></p:sld>",
        )


def _build_multisheet_xlsx(path: Path) -> None:
    spreadsheet = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    document_rels = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    package_rels = "http://schemas.openxmlformats.org/package/2006/relationships"
    content_types = "http://schemas.openxmlformats.org/package/2006/content-types"
    excel_part = "application/vnd.openxmlformats-officedocument.spreadsheetml"
    rows_by_sheet = (
        ["Наименование", "Ключница, тип 1", "Скамейка для раздевалок"],
        ["Идентификатор", SYNTHETIC_WORKBOOK_ID],
        ["Риск", "Проверить срок поставки"],
        ["Характеристика", "Сварная рама", *[f"Параметр {i}" for i in range(1, 61)]],
        ["Документ", "Техническое описание"],
        ["Вывод", "Сверить характеристики"],
    )
    sheets, relationships, overrides = [], [], []
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as workbook:
        for index, (name, rows) in enumerate(zip(WORKBOOK_SHEETS, rows_by_sheet, strict=True), 1):
            target = f"worksheets/sheet{index}.xml"
            sheets.append(f'<sheet name={quoteattr(name)} sheetId="{index}" r:id="rId{index}"/>')
            relationships.append(
                f'<Relationship Id="rId{index}" Type="{document_rels}/worksheet" Target="{target}"/>'
            )
            overrides.append(f'<Override PartName="/xl/{target}" ContentType="{excel_part}.worksheet+xml"/>')
            sheet_rows = "".join(
                f'<row r="{row}"><c r="A{row}" t="inlineStr"><is><t>{escape(value)}</t></is></c></row>'
                for row, value in enumerate(rows, 1)
            )
            workbook.writestr(f"xl/{target}", f'<worksheet xmlns="{spreadsheet}"><sheetData>{sheet_rows}</sheetData></worksheet>')
        workbook.writestr("[Content_Types].xml", (
            f'<Types xmlns="{content_types}">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            f'<Override PartName="/xl/workbook.xml" ContentType="{excel_part}.sheet.main+xml"/>'
            f'{"".join(overrides)}</Types>'
        ))
        workbook.writestr("_rels/.rels", (
            f'<Relationships xmlns="{package_rels}">'
            f'<Relationship Id="rId1" Type="{document_rels}/officeDocument" Target="xl/workbook.xml"/>'
            '</Relationships>'
        ))
        workbook.writestr("xl/workbook.xml", (
            f'<workbook xmlns="{spreadsheet}" xmlns:r="{document_rels}"><sheets>{"".join(sheets)}</sheets></workbook>'
        ))
        workbook.writestr("xl/_rels/workbook.xml.rels", (
            f'<Relationships xmlns="{package_rels}">{"".join(relationships)}</Relationships>'
        ))


def test_six_sheet_xlsx_preview_and_screenshot(dashboard_browser: Browser, tmp_path: Path):
    """Use a generated workbook in CI or explicitly opt in to the original real-workbook checks."""
    workbook = tmp_path / "workbook.xlsx"
    live_path = os.environ.get("ORCHESTRA_TEST_PREVIEW_XLSX")
    if live_path is not None:
        source = Path(live_path).expanduser().resolve()
        assert source.is_file(), f"ORCHESTRA_TEST_PREVIEW_XLSX workbook missing: {source}"
        # Stage only the requested file in the existing isolated preview root.
        shutil.copyfile(source, workbook)
        expected_id = "0372500014026000091"
    else:
        _build_multisheet_xlsx(workbook)
        expected_id = SYNTHETIC_WORKBOOK_ID
    page = _open_preview_page(dashboard_browser, language="ru", viewport={"width": 1400, "height": 900})
    try:
        # Lazy loading: zero bytes loaded before first openFilePreview call.
        assert page.evaluate("() => typeof window.FilePreviewRenderers === 'undefined'")

        page.evaluate("(p) => openFilePreview(p)", str(workbook))
        modal = page.locator("#file-preview-modal")
        expect(modal).to_be_visible()

        tabs = page.locator("#file-preview-content .fp-sheet-tab")
        expect(tabs).to_have_count(6, timeout=10000)

        content_text = page.locator("#file-preview-content").inner_text()
        assert "binary file" not in content_text.lower()

        tab_names = tabs.evaluate_all("els => els.map(e => e.textContent.trim())")
        assert tab_names == list(WORKBOOK_SHEETS)

        expect(page.locator("#file-preview-content .fp-data-table")).to_contain_text("Ключница, тип 1")
        expect(page.locator("#file-preview-content .fp-data-table")).to_contain_text("Скамейка для раздевалок")

        screenshot = tmp_path / ("explicit-workbook.png" if live_path is not None else "synthetic-workbook.png")
        page.screenshot(path=str(screenshot))
        assert screenshot.is_file() and screenshot.stat().st_size > 10_000

        tabs.nth(1).click()
        expect(page.locator("#file-preview-content .fp-data-table").get_by_text(expected_id, exact=True)).to_be_visible()

        # Switch to sheet 4 ("Характеристики ТЗ") and verify search filter narrows rows
        tabs.nth(3).click()
        expect(page.locator("#file-preview-content .fp-data-table tbody")).to_be_visible()
        rows_before = page.locator("#file-preview-content .fp-data-table tbody tr").count()
        assert rows_before > 50

        search = page.locator("#file-preview-content .fp-search-input")
        search.fill("Сварная")
        rows_after = page.locator("#file-preview-content .fp-data-table tbody tr").count()
        assert 0 < rows_after < rows_before
        expect(page.locator("#file-preview-content .fp-data-table tbody")).to_contain_text("Сварная")

        page.evaluate("closeFilePreview()")
        expect(modal).to_be_hidden()
    finally:
        page.close()


def test_ooxml_and_archive_formats_with_xss_protection(
    dashboard_browser: Browser,
    tmp_path: Path,
):
    xlsx_path = tmp_path / "synthetic.xlsx"
    docx_path = tmp_path / "proposal.docx"
    pptx_path = tmp_path / "deck.pptx"
    zip_path = tmp_path / "bundle.zip"

    _build_synthetic_xlsx(xlsx_path)
    _build_synthetic_docx(docx_path)
    _build_synthetic_pptx(pptx_path)

    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("notes/hello.txt", "Stored hello line\nSecond line", compress_type=zipfile.ZIP_STORED)
        zf.writestr("src/app.py", "def greet():\n    return 'hi'\n", compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("assets/pixel.png", _make_png_bytes(12, 10), compress_type=zipfile.ZIP_DEFLATED)

    page = _open_preview_page(dashboard_browser, language="ru")
    try:
        # 1. Synthetic .xlsx (sharedStrings + Excel serial date + sparse col + merge + XSS)
        page.evaluate("(p) => openFilePreview(p)", str(xlsx_path))
        expect(page.locator("#file-preview-content .fp-data-table")).to_be_visible(timeout=10000)
        expect(page.locator("#file-preview-content .fp-data-table thead th").first).to_have_attribute("colspan", "2")
        expect(page.locator("#file-preview-content .fp-data-table tbody")).to_contain_text("2025-01-01")
        expect(page.locator("#file-preview-content .fp-data-table tbody")).to_contain_text("Sparse Col C")
        expect(page.locator("#file-preview-content .fp-data-table tbody")).to_contain_text("<img src=x onerror=window.__xss=1>")
        assert page.evaluate("() => window.__xss === undefined")

        # 2. .docx (Heading1, bold/italic, table, embedded PNG, XSS escaped)
        page.evaluate("(p) => openFilePreview(p)", str(docx_path))
        doc = page.locator("#file-preview-content .fp-docx-doc")
        expect(doc).to_be_visible(timeout=10000)
        expect(doc.locator("h1")).to_have_text("Project Proposal")
        expect(doc.locator("strong")).to_have_text("BoldText")
        expect(doc.locator("em")).to_have_text("ItalicText")
        expect(doc.locator(".fp-docx-table")).to_contain_text("Val2")
        expect(doc).to_contain_text("<script>window.__xss=2</script>")
        docx_img = doc.locator("img.fp-docx-img")
        expect(docx_img).to_have_count(1)
        page.wait_for_function(
            "() => { const img = document.querySelector('#file-preview-content img.fp-docx-img'); return img && img.complete && img.naturalWidth === 16; }",
            timeout=5000,
        )
        assert page.evaluate("() => window.__xss === undefined")

        # 3. .pptx (2 ordered slide cards respecting presentation.xml order, bullets, table, image)
        page.evaluate("(p) => openFilePreview(p)", str(pptx_path))
        cards = page.locator("#file-preview-content .fp-slide-card")
        expect(cards).to_have_count(2, timeout=10000)
        expect(cards.nth(0).locator(".fp-slide-badge")).to_have_text("#1 / 2")
        expect(cards.nth(0)).to_contain_text("Opening Agenda")
        expect(cards.nth(0)).to_contain_text("First Bullet Point")
        expect(cards.nth(0).locator("img.fp-pptx-img")).to_have_count(1)
        expect(cards.nth(1).locator(".fp-slide-badge")).to_have_text("#2 / 2")
        expect(cards.nth(1)).to_contain_text("Metrics Breakdown")
        expect(cards.nth(1).locator(".fp-docx-table")).to_contain_text("150%")

        # 4. .zip explorer (listing -> click text -> Back to archive -> click PNG)
        page.evaluate("(p) => openFilePreview(p)", str(zip_path))
        expect(page.locator("#file-preview-content .fp-zip-table tbody tr")).to_have_count(3, timeout=10000)
        page.locator('#file-preview-content tr[data-entry-path="notes/hello.txt"]').click()
        expect(page.locator("#file-preview-content .fp-code-lines")).to_contain_text("Stored hello line")
        page.locator("#file-preview-content .fp-zip-back-btn").click()
        expect(page.locator("#file-preview-content .fp-zip-table tbody tr")).to_have_count(3)
        page.locator('#file-preview-content tr[data-entry-path="assets/pixel.png"]').click()
        expect(page.locator("#file-preview-content img.fp-preview-img")).to_have_count(1)

        # Verify tracked blob URLs get cleared cleanly on closeFilePreview()
        page.evaluate("closeFilePreview()")
        assert page.evaluate("() => _filePreviewState.blobUrls.length") == 0
    finally:
        page.close()


def test_structured_text_notebooks_and_native_media_formats(
    dashboard_browser: Browser,
    tmp_path: Path,
):
    csv_path = tmp_path / "semicolon.csv"
    csv_path.write_text(
        'Name;Note;Score\n'
        'Alice;"Line 1\nLine 2 with ""quotes""";95\n'
        'Bob;<img src=x onerror=window.__xss=3>;80\n',
        encoding="utf-8",
    )

    tsv_path = tmp_path / "rows.tsv"
    tsv_path.write_text("ID\tItem\tPrice\n1\tAlpha\t42\n2\tBeta\t99\n", encoding="utf-8")

    png_bytes = _make_png_bytes(32, 24, (56, 189, 248))
    png_b64 = base64.b64encode(png_bytes).decode("ascii")

    ipynb_path = tmp_path / "analysis.ipynb"
    ipynb_path.write_text(
        json.dumps(
            {
                "nbformat": 4,
                "nbformat_minor": 5,
                "metadata": {"kernelspec": {"display_name": "Python 3", "language": "python"}},
                "cells": [
                    {"cell_type": "markdown", "source": ["## Notebook Heading\n", "Summary text."]},
                    {
                        "cell_type": "code",
                        "execution_count": 7,
                        "source": ["print('hello notebook')"],
                        "outputs": [
                            {"output_type": "stream", "name": "stdout", "text": ["hello notebook\n"]},
                            {
                                "output_type": "display_data",
                                "data": {"image/png": png_b64},
                                "metadata": {},
                            },
                            {
                                "output_type": "execute_result",
                                "execution_count": 7,
                                "data": {"text/html": ["<b>Safe</b><script>window.__xss=4</script>"]},
                                "metadata": {},
                            },
                        ],
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    html_path = tmp_path / "report.html"
    html_path.write_text("<!doctype html><html><body><h1>Live HTML</h1></body></html>", encoding="utf-8")

    svg_path = tmp_path / "badge.svg"
    svg_path.write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" width="80" height="40">'
        '<rect width="80" height="40" fill="#2dd4bf"/></svg>',
        encoding="utf-8",
    )

    pdf_path = tmp_path / "doc.pdf"
    pdf_path.write_bytes(b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n")

    mp4_path = tmp_path / "clip.mp4"
    mp4_path.write_bytes(b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom")

    ogg_path = tmp_path / "voice.ogg"
    ogg_path.write_bytes(b"OggS\x00\x02" + b"\x00" * 32)

    png_path = tmp_path / "shot.png"
    png_path.write_bytes(png_bytes)

    jsonl_path = tmp_path / "events.jsonl"
    jsonl_path.write_text(
        '{"event":"start","id":1}\n{"event":"finish","id":2,"tag":"needle"}\n',
        encoding="utf-8",
    )

    json_path = tmp_path / "bigint.json"
    json_path.write_text('{"big":9007199254740993123,"ok":true}', encoding="utf-8")

    md_path = tmp_path / "readme.md"
    md_path.write_text("# Hello Markdown\n\nParagraph text.\n", encoding="utf-8")

    page = _open_preview_page(dashboard_browser, language="ru")
    try:
        # 1. .csv (semicolon + multiline quoted + escaped quotes + XSS + filter + Source toggle)
        page.evaluate("(p) => openFilePreview(p)", str(csv_path))
        expect(page.locator("#file-preview-content .fp-data-table")).to_be_visible(timeout=10000)
        expect(page.locator("#file-preview-content .fp-stats-badge")).to_contain_text("CSV (;)")
        expect(page.locator("#file-preview-content .fp-data-table tbody")).to_contain_text('Line 2 with "quotes"')
        expect(page.locator("#file-preview-content .fp-data-table tbody")).to_contain_text("<img src=x onerror=window.__xss=3>")
        assert page.evaluate("() => window.__xss === undefined")
        page.locator("#file-preview-content .fp-search-input").fill("Alice")
        expect(page.locator("#file-preview-content .fp-data-table tbody tr")).to_have_count(1)
        toggle = page.locator("#file-preview-toggle-raw")
        expect(toggle).to_be_visible()
        toggle.click()
        expect(page.locator("#file-preview-content .fp-code-lines")).to_contain_text("Name;Note;Score")
        toggle.click()
        expect(page.locator("#file-preview-content .fp-data-table")).to_be_visible()

        # 2. .tsv (first numeric column preserved!)
        page.evaluate("(p) => openFilePreview(p)", str(tsv_path))
        expect(page.locator("#file-preview-content .fp-data-table tbody tr")).to_have_count(2)
        expect(page.locator("#file-preview-content .fp-data-table tbody tr").first.locator("td").first).to_have_text("1")

        # 3. .ipynb (Markdown + Code + stream + base64 PNG + sanitized HTML + JSON toggle)
        page.evaluate("(p) => openFilePreview(p)", str(ipynb_path))
        expect(page.locator("#file-preview-content .fp-nb-md h2")).to_have_text("Notebook Heading")
        expect(page.locator("#file-preview-content .fp-nb-prompt")).to_have_text("In [7]:")
        expect(page.locator("#file-preview-content .fp-nb-stream")).to_contain_text("hello notebook")
        expect(page.locator("#file-preview-content img.fp-nb-img")).to_have_count(1)
        expect(page.locator("#file-preview-content .fp-nb-html b")).to_have_text("Safe")
        assert page.locator("#file-preview-content .fp-nb-html script").count() == 0
        assert page.evaluate("() => window.__xss === undefined")
        toggle.click()
        expect(page.locator("#file-preview-content .fp-code-lines")).to_contain_text('"nbformat": 4')

        # 4. .html (strictly sandbox="allow-scripts" + Source toggle)
        page.evaluate("(p) => openFilePreview(p)", str(html_path))
        html_frame = page.locator("#file-preview-content iframe")
        expect(html_frame).to_have_count(1)
        assert set((html_frame.get_attribute("sandbox") or "").split()) == {"allow-scripts"}
        toggle.click()
        expect(page.locator("#file-preview-content .fp-code-lines")).to_contain_text("Live HTML")
        toggle.click()
        expect(page.locator("#file-preview-content iframe")).to_have_count(1)

        # 5. .svg (image + light/dark checkerboard toggle + Source toggle)
        page.evaluate("(p) => openFilePreview(p)", str(svg_path))
        expect(page.locator("#file-preview-content img.fp-svg-img")).to_have_count(1)
        stage = page.locator("#file-preview-content .fp-svg-checker")
        expect(stage).to_have_class(r"fp-img-stage fp-svg-checker fp-checker-dark")
        page.locator("#file-preview-content .fp-svg-bg-toggle").click()
        expect(stage).to_have_class(r"fp-img-stage fp-svg-checker fp-checker-light")
        toggle.click()
        expect(page.locator("#file-preview-content .fp-code-lines")).to_contain_text("#2dd4bf")

        # 6. .pdf (unsandboxed iframe)
        page.evaluate("(p) => openFilePreview(p)", str(pdf_path))
        pdf_frame = page.locator("#file-preview-content iframe.fp-pdf-frame")
        expect(pdf_frame).to_have_count(1)
        assert pdf_frame.get_attribute("sandbox") is None
        expect(page.locator("#file-preview-open")).to_be_visible()

        # 7. .mp4 (video controls playsinline)
        page.evaluate("(p) => openFilePreview(p)", str(mp4_path))
        video = page.locator("#file-preview-content video")
        expect(video).to_have_count(1)
        assert video.get_attribute("controls") is not None

        # 8. .ogg (styled audio player card)
        page.evaluate("(p) => openFilePreview(p)", str(ogg_path))
        expect(page.locator("#file-preview-content .fp-audio-card")).to_be_visible()
        expect(page.locator("#file-preview-content .fp-audio-name")).to_have_text("voice.ogg")
        expect(page.locator("#file-preview-content audio")).to_have_count(1)

        # 9. .png (resolution badge + click-to-zoom toggle)
        page.evaluate("(p) => openFilePreview(p)", str(png_path))
        img = page.locator("#file-preview-content img.fp-preview-img")
        expect(img).to_have_count(1)
        expect(page.locator("#file-preview-content .fp-img-dims")).to_contain_text("32 × 24 px")
        img.click()
        expect(img).to_have_class("fp-preview-img fp-preview-img-zoomed")
        img.click()
        expect(img).to_have_class("fp-preview-img")

        # 10. .jsonl (numbered cards + filter + Source toggle)
        page.evaluate("(p) => openFilePreview(p)", str(jsonl_path))
        expect(page.locator("#file-preview-content .fp-jsonl-card")).to_have_count(2)
        page.locator("#file-preview-content .fp-search-input").fill("needle")
        expect(page.locator("#file-preview-content .fp-jsonl-card")).to_have_count(1)
        toggle.click()
        expect(page.locator("#file-preview-content .fp-code-lines")).to_contain_text('"event":"start"')

        # 11. .json (pretty formatted preserving big integer precision)
        page.evaluate("(p) => openFilePreview(p)", str(json_path))
        expect(page.locator("#file-preview-content .fp-code-lines")).to_contain_text("9007199254740993123")

        # 12. .md (rich Markdown + Raw toggle preserved)
        page.evaluate("(p) => openFilePreview(p)", str(md_path))
        expect(page.locator("#file-preview-content h1")).to_have_text("Hello Markdown")
        toggle.click()
        expect(page.locator("#file-preview-content .fp-code-lines")).to_contain_text("# Hello Markdown")
    finally:
        page.close()
