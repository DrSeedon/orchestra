"""Playwright E2E and unit regression tests for V-1481: full-resolution lightbox & file preview."""

from __future__ import annotations

from pathlib import Path
from urllib.parse import parse_qs, urlparse

from PIL import Image
from playwright.sync_api import Browser, Page, expect

from tests.test_frontend import (  # noqa: F401
    _goto_dashboard,
    dashboard_browser,
)
from tests.test_send_file_universal_open_v1473 import (
    _emit_send_file,
    _emit_send_files,
    _open_send_file_page,
)

PNG_WIDTH = 2160
PNG_HEIGHT = 2462


def _make_hires_png(path: Path, width: int = PNG_WIDTH, height: int = PNG_HEIGHT) -> Path:
    img = Image.new("RGB", (width, height), (24, 36, 60))
    img.save(path, format="PNG", compress_level=1)
    return path


def _wait_img_loaded(page: Page, selector: str) -> dict:
    page.wait_for_function(
        """(sel) => {
            const el = document.querySelector(sel);
            return Boolean(el && el.complete && el.naturalWidth > 0 && el.naturalHeight > 0);
        }""",
        arg=selector,
        timeout=15000,
    )
    return page.evaluate(
        """(sel) => {
            const el = document.querySelector(sel);
            return {
                attrSrc: el.getAttribute('src') || '',
                resolvedSrc: el.src || '',
                naturalWidth: el.naturalWidth,
                naturalHeight: el.naturalHeight,
                decoding: el.decoding || '',
                styleText: el.getAttribute('style') || '',
            };
        }""",
        selector,
    )


def test_full_quality_media_url_and_open_image_lightbox_url_normalization(
    dashboard_browser: Browser,
):
    page, console_errors, page_errors = _open_send_file_page(dashboard_browser, language="en")
    try:
        origin = page.evaluate("() => window.location.origin")
        cases = page.evaluate(
            """(origin) => ({
                relStrip: _fullQualityMediaUrl('/api/files/raw?path=foo.png&preview=640'),
                relKeepOther: _fullQualityMediaUrl('/api/files/raw?path=foo.png&preview=640&t=98765#top'),
                absSameOrigin: _fullQualityMediaUrl(`${origin}/api/files/raw?path=%2Ftmp%2Fbar.png&preview=1600&t=42`),
                alreadyRaw: _fullQualityMediaUrl('/api/files/raw?path=%2Ftmp%2Fhello%20world.png'),
                dataUrl: _fullQualityMediaUrl('data:image/png;base64,iVBORw0KGgo='),
                blobUrl: _fullQualityMediaUrl('blob:http://127.0.0.1:8080/550e8400-e29b-41d4-a716-446655440000'),
                chartsUrl: _fullQualityMediaUrl('/charts/metric.png?preview=640&v=1'),
                externalUrl: _fullQualityMediaUrl('https://example.com/api/files/raw?path=foo.png&preview=640'),
            })""",
            origin,
        )

        assert cases["relStrip"] == "/api/files/raw?path=foo.png"
        assert cases["relKeepOther"] == "/api/files/raw?path=foo.png&t=98765#top"
        assert cases["absSameOrigin"] == "/api/files/raw?path=%2Ftmp%2Fbar.png&t=42"
        assert cases["alreadyRaw"] == "/api/files/raw?path=%2Ftmp%2Fhello%20world.png"
        assert cases["dataUrl"] == "data:image/png;base64,iVBORw0KGgo="
        assert cases["blobUrl"] == "blob:http://127.0.0.1:8080/550e8400-e29b-41d4-a716-446655440000"
        assert cases["chartsUrl"] == "/charts/metric.png?preview=640&v=1"
        assert cases["externalUrl"] == "https://example.com/api/files/raw?path=foo.png&preview=640"

        # Intercept /api/files/raw for the synthetic path so we don't hit 404 console errors.
        page.route(
            "**/api/files/raw?**",
            lambda route: route.fulfill(
                status=200,
                content_type="image/svg+xml",
                body='<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16"/>',
            ),
        )
        opened = page.evaluate(
            """() => {
                const calls = [];
                const origOpen = window.open;
                window.open = (url, target, features) => {
                    calls.push({url, target, features});
                    return null;
                };
                try {
                    openImageLightbox('/api/files/raw?path=foo.png&preview=640&t=777');
                    const img = document.querySelector('.img-lightbox img');
                    const attrSrc = img ? img.getAttribute('src') : '';
                    const decoding = img ? img.decoding : '';
                    const styles = img ? {
                        maxWidth: img.style.maxWidth,
                        maxHeight: img.style.maxHeight,
                        width: img.style.width,
                        height: img.style.height,
                        objectFit: img.style.objectFit,
                    } : {};
                    const openLink = document.querySelector('.img-lightbox a.img-zoom-open');
                    const openHref = openLink ? openLink.getAttribute('href') : '';
                    const openTarget = openLink ? openLink.getAttribute('target') : '';
                    const openRel = openLink ? openLink.getAttribute('rel') : '';
                    if (img) img.click();
                    document.dispatchEvent(new KeyboardEvent('keydown', {key: 'Escape'}));
                    return {attrSrc, decoding, styles, calls, openHref, openTarget, openRel};
                } finally {
                    window.open = origOpen;
                }
            }"""
        )
        assert opened["attrSrc"] == "/api/files/raw?path=foo.png&t=777"
        assert "preview=" not in opened["attrSrc"]
        assert opened["decoding"] == "async"
        assert opened["styles"] == {
            "maxWidth": "92vw",
            "maxHeight": "92vh",
            "width": "auto",
            "height": "auto",
            "objectFit": "contain",
        }
        assert opened["calls"] == []
        assert opened["openHref"] == "/api/files/raw?path=foo.png&t=777"
        assert opened["openTarget"] == "_blank"
        assert opened["openRel"] == "noopener"
        assert console_errors == []
        assert page_errors == []
    finally:
        page.close()


def test_lightbox_and_file_preview_open_full_resolution_image(
    dashboard_browser: Browser,
    tmp_path: Path,
):
    png_path = _make_hires_png(tmp_path / "infographic_2160x2462.png")

    page, console_errors, page_errors = _open_send_file_page(dashboard_browser, language="en")
    try:
        # 1. send_files card: thumbnail stays on &preview=640 (561x640),
        #    clicking .sf-thumb opens full-resolution 2160x2462 PNG in lightbox.
        _emit_send_files(page, [str(png_path)], "send-files-hires-v1481")
        sf_files_thumb_sel = '[data-tool-raw-name="mcp__orchestra__send_files"] img.sf-thumb'
        thumb_info = _wait_img_loaded(page, sf_files_thumb_sel)
        assert "&preview=640" in thumb_info["attrSrc"]
        assert thumb_info["naturalWidth"] == 561
        assert thumb_info["naturalHeight"] == 640

        page.locator(sf_files_thumb_sel).click()
        lb_info = _wait_img_loaded(page, ".img-lightbox img")
        lb_qs = parse_qs(urlparse(lb_info["resolvedSrc"]).query)
        assert "preview" not in lb_qs
        assert "preview=" not in lb_info["attrSrc"]
        assert lb_info["naturalWidth"] == PNG_WIDTH
        assert lb_info["naturalHeight"] == PNG_HEIGHT
        assert lb_info["decoding"] == "async"
        page.keyboard.press("Escape")
        expect(page.locator(".img-lightbox")).to_have_count(0)

        # 2. send_file card (chat.js caller passing &preview=640 without fullSrc):
        #    thumbnail stays on &preview=640, clicking .sf-thumb still opens 2160x2462 PNG!
        _emit_send_file(page, str(png_path), "send-file-hires-v1481")
        sf_single_thumb_sel = '[data-tool-raw-name="mcp__orchestra__send_file"] img.sf-thumb'
        single_thumb_info = _wait_img_loaded(page, sf_single_thumb_sel)
        assert "&preview=640" in single_thumb_info["attrSrc"]
        assert single_thumb_info["naturalWidth"] == 561
        assert single_thumb_info["naturalHeight"] == 640

        page.locator(sf_single_thumb_sel).click()
        single_lb_info = _wait_img_loaded(page, ".img-lightbox img")
        assert "preview=" not in single_lb_info["attrSrc"]
        assert single_lb_info["naturalWidth"] == PNG_WIDTH
        assert single_lb_info["naturalHeight"] == PNG_HEIGHT
        page.keyboard.press("Escape")
        expect(page.locator(".img-lightbox")).to_have_count(0)

        # 3. Clicking the filename opens #file-preview-modal at exact native 2160x2462 resolution
        #    with dimBadge displaying "2160 × 2462 px · PNG" (no &preview=1600 downscale).
        page.locator('[data-tool-raw-name="mcp__orchestra__send_files"] a.sf-file-name-link').click()
        expect(page.locator("#file-preview-modal")).to_be_visible()
        fp_info = _wait_img_loaded(page, "#file-preview-content img.fp-preview-img")
        fp_qs = parse_qs(urlparse(fp_info["resolvedSrc"]).query)
        assert "preview" not in fp_qs
        assert "preview=" not in fp_info["attrSrc"]
        assert fp_info["naturalWidth"] == PNG_WIDTH
        assert fp_info["naturalHeight"] == PNG_HEIGHT
        expect(page.locator("#file-preview-content .fp-img-dims")).to_have_text(
            f"{PNG_WIDTH} × {PNG_HEIGHT} px · PNG"
        )

        # Verify 1:1 zoom toggle still works on the full-resolution image.
        fp_img = page.locator("#file-preview-content img.fp-preview-img")
        fp_img.click()
        expect(fp_img).to_have_class("fp-preview-img fp-preview-img-zoomed")
        expect(page.locator("#file-preview-content .fp-zoom-toggle")).to_have_text("1:1")
        page.locator("#file-preview-close").click()
        expect(page.locator("#file-preview-modal")).to_be_hidden()

        # 4. openFilePreview fallback path (if renderer script fails to load) also uses rawUrl without &preview=1200.
        page.evaluate(
            """() => {
                window.OrchestraFilePreviewRenderers = { canHandle: () => false };
                _filePreviewRenderersPromise = Promise.resolve(window.OrchestraFilePreviewRenderers);
            }"""
        )
        page.evaluate("(p) => openFilePreview(p)", str(png_path))
        expect(page.locator("#file-preview-modal")).to_be_visible()
        fb_info = _wait_img_loaded(page, "#file-preview-content img")
        assert "preview=" not in fb_info["attrSrc"]
        assert fb_info["naturalWidth"] == PNG_WIDTH
        assert fb_info["naturalHeight"] == PNG_HEIGHT
        page.locator("#file-preview-close").click()

        assert console_errors == []
        assert page_errors == []
    finally:
        page.close()
