"""Playwright E2E and contract tests for V-1542: unified image zoom/pan & gallery navigation."""

from __future__ import annotations

from pathlib import Path
from urllib.parse import parse_qs, urlparse

from PIL import Image
from playwright.sync_api import Browser, Page, expect

from tests.test_frontend import dashboard_browser  # noqa: F401
from tests.test_send_file_universal_open_v1473 import (
    _emit_send_files,
    _open_send_file_page,
)

ROOT = Path(__file__).resolve().parents[1]


def _make_png(path: Path, width: int, height: int, color: tuple[int, int, int]) -> Path:
    img = Image.new("RGB", (width, height), color)
    img.save(path, format="PNG", compress_level=1)
    return path


def _wait_img_loaded(page: Page, selector: str) -> None:
    page.wait_for_function(
        """(sel) => {
            const el = document.querySelector(sel);
            return Boolean(el && el.complete && el.naturalWidth > 0 && el.naturalHeight > 0);
        }""",
        arg=selector,
        timeout=15000,
    )


def _zoom_state(page: Page, selector: str) -> dict:
    return page.evaluate(
        """(sel) => {
            const el = document.querySelector(sel);
            if (!el) return null;
            const rect = el.getBoundingClientRect();
            return {
                scale: parseFloat(el.dataset.zoomScale || '1'),
                tx: parseFloat(el.dataset.zoomTx || '0'),
                ty: parseFloat(el.dataset.zoomTy || '0'),
                zoomed: el.dataset.zoomed || '',
                draggable: el.draggable,
                draggableAttr: el.getAttribute('draggable'),
                rect: { left: rect.left, top: rect.top, width: rect.width, height: rect.height },
            };
        }""",
        selector,
    )


def test_zoom_pan_static_contracts():
    app_js = (ROOT / "app/static/js/app.js").read_text(encoding="utf-8")
    chat_js = (ROOT / "app/static/js/chat.js").read_text(encoding="utf-8")
    i18n_js = (ROOT / "app/static/js/i18n.js").read_text(encoding="utf-8")

    # attachImageZoomPan must NOT sit inside the _mobileCloseButton..openImageLightbox slice.
    slice_start = app_js.index("function _mobileCloseButton(")
    slice_end = app_js.index("function openImageLightbox(")
    assert "attachImageZoomPan" not in app_js[slice_start:slice_end]
    assert "function attachImageZoomPan(" in app_js
    assert "window.attachImageZoomPan = attachImageZoomPan;" in app_js

    # _showImageOverlay must delegate to openImageLightbox.
    overlay_idx = chat_js.index("function _showImageOverlay(")
    assert "openImageLightbox(" in chat_js[overlay_idx:overlay_idx + 220]

    # New UI keys must have Russian entries in i18n.js.
    for key in (
        "Zoom in",
        "Zoom out",
        "Reset",
        "Reset zoom",
        "Open in new tab",
        "Image zoom controls",
        "Previous image",
        "Next image",
    ):
        assert f"'{key}':" in i18n_js, f"Missing i18n key: {key}"


def test_lightbox_zoom_pan_hud_keyboard_and_overlay_delegation(
    dashboard_browser: Browser,
    tmp_path: Path,
):
    png_path = _make_png(tmp_path / "chart_1200x900.png", 1200, 900, (36, 72, 128))
    raw_url = f"/api/files/raw?path={png_path}"

    page, console_errors, page_errors = _open_send_file_page(dashboard_browser, language="en")
    try:
        # Settle the spacer's follow frame, then scroll away with real wheel input.
        page.evaluate(
            """() => {
                const spacer = document.createElement('div');
                spacer.style.height = '2400px';
                document.getElementById('chat').appendChild(spacer);
                _scrollChatToBottom();
            }"""
        )
        page.wait_for_function("""() => {
            const chat = document.getElementById('chat');
            return !_followPinRaf && chat.scrollHeight - chat.scrollTop - chat.clientHeight <= 1;
        }""")
        chat = page.locator("#chat")
        chat.hover()
        page.mouse.wheel(0, -600)
        page.wait_for_function("!_chatFollow && !_chatAtBottom()")
        chat.evaluate("chat => { chat.scrollTop = 180; }")
        page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")

        # 1. Open standalone lightbox: no gallery nav buttons or counter.
        page.evaluate("(u) => openImageLightbox(u)", f"{raw_url}&preview=640")
        _wait_img_loaded(page, ".img-lightbox img")
        expect(page.locator(".img-lightbox .img-lightbox-nav")).to_have_count(0)
        expect(page.locator(".img-lightbox .img-lightbox-counter")).to_have_count(0)
        expect(page.locator(".img-lightbox .img-zoom-pct")).to_have_text("100%")

        open_link = page.locator(".img-lightbox a.img-zoom-open")
        expect(open_link).to_have_attribute("target", "_blank")
        expect(open_link).to_have_attribute("rel", "noopener")
        assert "preview=" not in (open_link.get_attribute("href") or "")

        s0 = _zoom_state(page, ".img-lightbox img")
        assert s0["draggable"] is False
        assert s0["draggableAttr"] == "false"
        assert s0["scale"] == 1.0

        # 2. Cursor-anchored wheel zoom up at an off-center point.
        scroll_before_wheel = chat.evaluate("chat => chat.scrollTop")
        assert scroll_before_wheel == 180
        base_cx = s0["rect"]["left"] + s0["rect"]["width"] / 2
        base_cy = s0["rect"]["top"] + s0["rect"]["height"] / 2
        cursor_x = base_cx + 120
        cursor_y = base_cy + 80
        page.mouse.move(cursor_x, cursor_y)
        for _ in range(3):
            page.mouse.wheel(0, -120)
        page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")

        s_zoomed = _zoom_state(page, ".img-lightbox img")
        assert s_zoomed["scale"] > 1.5
        assert s_zoomed["zoomed"] == "true"
        # Anchoring bottom-right of center shifts image toward top-left (negative tx, ty).
        assert s_zoomed["tx"] < -20
        assert s_zoomed["ty"] < -15
        pct_text = page.locator(".img-lightbox .img-zoom-pct").inner_text()
        assert int(pct_text.rstrip("%")) == round(s_zoomed["scale"] * 100)
        # Underlying chat must NOT have scrolled.
        assert chat.evaluate("chat => chat.scrollTop") == scroll_before_wheel

        # 3. Drag-to-pan and release over backdrop corner: must pan AND NOT close lightbox!
        tx_before_drag, ty_before_drag = s_zoomed["tx"], s_zoomed["ty"]
        page.mouse.move(base_cx, base_cy)
        page.mouse.down()
        page.mouse.move(base_cx + 70, base_cy + 45, steps=6)
        # Release near top-left backdrop corner to prove post-drag click never closes lightbox.
        page.mouse.move(8, 8, steps=4)
        page.mouse.up()

        expect(page.locator(".img-lightbox")).to_have_count(1)
        s_panned = _zoom_state(page, ".img-lightbox img")
        assert abs(s_panned["tx"] - tx_before_drag) > 10 or abs(s_panned["ty"] - ty_before_drag) > 10

        # 4. Wheel down returns cleanly to 1x (100%, tx=0, ty=0).
        page.mouse.move(base_cx, base_cy)
        for _ in range(10):
            page.mouse.wheel(0, 120)
        s_home = _zoom_state(page, ".img-lightbox img")
        assert s_home["scale"] == 1.0
        assert s_home["tx"] == 0.0
        assert s_home["ty"] == 0.0
        expect(page.locator(".img-lightbox .img-zoom-pct")).to_have_text("100%")

        # 5. Double-click toggles 1x <-> 2.5x, and plain click on zoomed image keeps lightbox open.
        page.locator(".img-lightbox img").dblclick()
        s_dbl = _zoom_state(page, ".img-lightbox img")
        assert abs(s_dbl["scale"] - 2.5) < 0.05
        expect(page.locator(".img-lightbox .img-zoom-pct")).to_have_text("250%")
        page.locator(".img-lightbox img").click()
        expect(page.locator(".img-lightbox")).to_have_count(1)
        page.locator(".img-lightbox img").dblclick()
        assert _zoom_state(page, ".img-lightbox img")["scale"] == 1.0

        # 6. HUD buttons (+, -, Reset, 100%) work without closing lightbox.
        page.locator(".img-lightbox .img-zoom-in").click()
        assert _zoom_state(page, ".img-lightbox img")["scale"] > 1.2
        page.locator(".img-lightbox .img-zoom-in").click()
        scale_after_two = _zoom_state(page, ".img-lightbox img")["scale"]
        page.locator(".img-lightbox .img-zoom-out").click()
        assert _zoom_state(page, ".img-lightbox img")["scale"] < scale_after_two
        page.locator(".img-lightbox .img-zoom-reset").click()
        assert _zoom_state(page, ".img-lightbox img")["scale"] == 1.0
        expect(page.locator(".img-lightbox")).to_have_count(1)

        # 7. Keyboard shortcuts +, -, 0 work.
        page.keyboard.press("+")
        assert _zoom_state(page, ".img-lightbox img")["scale"] > 1.2
        page.keyboard.press("-")
        assert _zoom_state(page, ".img-lightbox img")["scale"] == 1.0
        page.keyboard.press("=")
        assert _zoom_state(page, ".img-lightbox img")["scale"] > 1.2
        page.keyboard.press("0")
        assert _zoom_state(page, ".img-lightbox img")["scale"] == 1.0

        # 8. Plain click on backdrop closes lightbox.
        # The keyboard reset updates zoom state before the image finishes moving.
        page.wait_for_function("""() => {
            const backdrop = document.querySelector('.img-lightbox');
            const image = backdrop?.querySelector('img');
            return image && getComputedStyle(image).transform === 'none'
                && document.elementFromPoint(6, 6) === backdrop;
        }""")
        page.mouse.click(6, 6)
        expect(page.locator(".img-lightbox")).to_have_count(0)

        # 9. _showImageOverlay delegates to unified lightbox with zoom/pan + Escape close.
        page.evaluate("(u) => _showImageOverlay(u)", raw_url)
        _wait_img_loaded(page, ".img-lightbox img")
        expect(page.locator(".img-lightbox .img-zoom-hud")).to_be_visible()
        page.keyboard.press("+")
        assert _zoom_state(page, ".img-lightbox img")["scale"] > 1.2
        page.keyboard.press("Escape")
        expect(page.locator(".img-lightbox")).to_have_count(0)

        assert console_errors == []
        assert page_errors == []
    finally:
        page.close()


def test_lightbox_gallery_prev_next_and_zoom_reset(
    dashboard_browser: Browser,
    tmp_path: Path,
):
    img1 = _make_png(tmp_path / "shot_01.png", 900, 600, (180, 40, 40))
    img2 = _make_png(tmp_path / "shot_02.png", 900, 600, (40, 160, 70))
    img3 = _make_png(tmp_path / "shot_03.png", 900, 600, (40, 90, 200))

    page, console_errors, page_errors = _open_send_file_page(dashboard_browser, language="en")
    try:
        # Emit a 3-image send_files batch into #chat.
        _emit_send_files(page, [str(img1), str(img2), str(img3)], "send-files-gallery-v1542")
        thumbs = page.locator('[data-tool-raw-name="mcp__orchestra__send_files"] img.sf-thumb')
        expect(thumbs).to_have_count(3)

        # Open image #2 (index 1).
        thumbs.nth(1).click()
        _wait_img_loaded(page, ".img-lightbox img")

        counter = page.locator(".img-lightbox .img-lightbox-counter")
        prev_btn = page.locator(".img-lightbox .img-lightbox-prev")
        next_btn = page.locator(".img-lightbox .img-lightbox-next")
        open_link = page.locator(".img-lightbox a.img-zoom-open")

        expect(counter).to_have_text("2 / 3")
        expect(prev_btn).to_be_enabled()
        expect(next_btn).to_be_enabled()
        assert "shot_02.png" in (page.locator(".img-lightbox img").get_attribute("src") or "")
        assert "preview=" not in (page.locator(".img-lightbox img").get_attribute("src") or "")

        # Zoom in and pan on image 2.
        s_init = _zoom_state(page, ".img-lightbox img")
        cx = s_init["rect"]["left"] + s_init["rect"]["width"] / 2
        cy = s_init["rect"]["top"] + s_init["rect"]["height"] / 2
        page.mouse.move(cx, cy)
        for _ in range(3):
            page.mouse.wheel(0, -120)
        page.mouse.down()
        page.mouse.move(cx + 60, cy + 40, steps=5)
        page.mouse.up()
        s_before = _zoom_state(page, ".img-lightbox img")
        assert s_before["scale"] > 1.5
        assert abs(s_before["tx"]) > 10 or abs(s_before["ty"]) > 10

        # Click next (>): advances to 3 / 3, updates src + open link, resets zoom & pan to 1x / 0,0.
        next_btn.click()
        _wait_img_loaded(page, ".img-lightbox img")
        expect(page.locator(".img-lightbox")).to_have_count(1)
        expect(counter).to_have_text("3 / 3")
        expect(next_btn).to_be_disabled()
        expect(prev_btn).to_be_enabled()
        src3 = page.locator(".img-lightbox img").get_attribute("src") or ""
        assert "shot_03.png" in src3
        assert "preview" not in parse_qs(urlparse(src3).query)
        assert "shot_03.png" in (open_link.get_attribute("href") or "")
        s_after_next = _zoom_state(page, ".img-lightbox img")
        assert s_after_next["scale"] == 1.0
        assert s_after_next["tx"] == 0.0
        assert s_after_next["ty"] == 0.0
        expect(page.locator(".img-lightbox .img-zoom-pct")).to_have_text("100%")

        # ArrowLeft twice: 3/3 -> 2/3 -> 1/3 (prev disabled).
        page.keyboard.press("ArrowLeft")
        expect(counter).to_have_text("2 / 3")
        assert "shot_02.png" in (page.locator(".img-lightbox img").get_attribute("src") or "")

        page.keyboard.press("ArrowLeft")
        expect(counter).to_have_text("1 / 3")
        expect(prev_btn).to_be_disabled()
        expect(next_btn).to_be_enabled()
        assert "shot_01.png" in (page.locator(".img-lightbox img").get_attribute("src") or "")
        assert "shot_01.png" in (open_link.get_attribute("href") or "")

        # ArrowLeft at index 0 stays bounded.
        page.keyboard.press("ArrowLeft")
        expect(counter).to_have_text("1 / 3")

        # ArrowRight advances back to 2 / 3.
        page.keyboard.press("ArrowRight")
        expect(counter).to_have_text("2 / 3")

        # Close cleanly.
        page.keyboard.press("Escape")
        expect(page.locator(".img-lightbox")).to_have_count(0)

        assert console_errors == []
        assert page_errors == []
    finally:
        page.close()


def test_file_preview_modal_png_and_svg_zoom_pan(
    dashboard_browser: Browser,
    tmp_path: Path,
):
    png_path = _make_png(tmp_path / "preview_1400x1000.png", 1400, 1000, (24, 96, 84))
    svg_path = tmp_path / "diagram.svg"
    svg_path.write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" width="600" height="400">'
        '<rect width="600" height="400" fill="#1e293b"/>'
        '<circle cx="300" cy="200" r="120" fill="#2dd4bf"/></svg>',
        encoding="utf-8",
    )

    page, console_errors, page_errors = _open_send_file_page(dashboard_browser, language="en")
    try:
        # 1. PNG inside #file-preview-modal
        page.evaluate("(p) => openFilePreview(p)", str(png_path))
        expect(page.locator("#file-preview-modal")).to_be_visible()
        _wait_img_loaded(page, "#file-preview-content img.fp-preview-img")

        img = page.locator("#file-preview-content img.fp-preview-img")
        pct = page.locator("#file-preview-content .img-zoom-pct")
        zoom_toggle = page.locator("#file-preview-content .fp-zoom-toggle")

        expect(pct).to_have_text("100%")
        expect(zoom_toggle).to_have_text("Fit")

        s0 = _zoom_state(page, "#file-preview-content img.fp-preview-img")
        cx = s0["rect"]["left"] + s0["rect"]["width"] / 2
        cy = s0["rect"]["top"] + s0["rect"]["height"] / 2

        # Wheel zoom up updates scale, percentage, fp-preview-img-zoomed class, and Fit -> 1:1 label.
        page.mouse.move(cx, cy)
        for _ in range(3):
            page.mouse.wheel(0, -120)
        s_zoomed = _zoom_state(page, "#file-preview-content img.fp-preview-img")
        assert s_zoomed["scale"] > 1.5
        expect(img).to_have_class("fp-preview-img fp-preview-img-zoomed")
        expect(zoom_toggle).to_have_text("1:1")

        # Drag-to-pan and release over modal backdrop: must pan, NOT close modal, NOT toggle zoom off!
        page.mouse.move(cx, cy)
        page.mouse.down()
        page.mouse.move(cx + 65, cy + 40, steps=5)
        page.mouse.move(5, 5, steps=4)
        page.mouse.up()

        expect(page.locator("#file-preview-modal")).to_be_visible()
        expect(img).to_have_class("fp-preview-img fp-preview-img-zoomed")
        s_panned = _zoom_state(page, "#file-preview-content img.fp-preview-img")
        assert s_panned["scale"] > 1.5
        assert abs(s_panned["tx"]) > 10 or abs(s_panned["ty"]) > 10

        # Inline Reset button restores 100% and Fit.
        page.locator("#file-preview-content .img-zoom-reset").click()
        expect(pct).to_have_text("100%")
        expect(zoom_toggle).to_have_text("Fit")
        expect(img).to_have_class("fp-preview-img")

        # Inline + / - buttons work.
        page.locator("#file-preview-content .img-zoom-in").click()
        assert _zoom_state(page, "#file-preview-content img.fp-preview-img")["scale"] > 1.2
        page.locator("#file-preview-content .img-zoom-out").click()
        assert _zoom_state(page, "#file-preview-content img.fp-preview-img")["scale"] == 1.0

        # 2. SVG inside #file-preview-modal (must keep exact stage class contract!)
        page.evaluate("(p) => openFilePreview(p)", str(svg_path))
        _wait_img_loaded(page, "#file-preview-content img.fp-svg-img")
        stage = page.locator("#file-preview-content .fp-svg-checker")
        expect(stage).to_have_class("fp-img-stage fp-svg-checker fp-checker-dark")

        s_svg0 = _zoom_state(page, "#file-preview-content img.fp-svg-img")
        scx = s_svg0["rect"]["left"] + s_svg0["rect"]["width"] / 2
        scy = s_svg0["rect"]["top"] + s_svg0["rect"]["height"] / 2
        page.mouse.move(scx, scy)
        for _ in range(3):
            page.mouse.wheel(0, -120)

        s_svg_z = _zoom_state(page, "#file-preview-content img.fp-svg-img")
        assert s_svg_z["scale"] > 1.5
        # Class contract preserved even while zoomed!
        expect(stage).to_have_class("fp-img-stage fp-svg-checker fp-checker-dark")
        assert stage.get_attribute("data-zoomed") == "true"

        page.mouse.move(scx, scy)
        page.mouse.down()
        page.mouse.move(scx + 50, scy + 30, steps=5)
        page.mouse.up()
        s_svg_pan = _zoom_state(page, "#file-preview-content img.fp-svg-img")
        assert abs(s_svg_pan["tx"]) > 10 or abs(s_svg_pan["ty"]) > 10

        page.locator("#file-preview-content .img-zoom-reset").click()
        assert _zoom_state(page, "#file-preview-content img.fp-svg-img")["scale"] == 1.0

        # Close modal and verify listeners are cleanly detached.
        page.locator("#file-preview-close").click()
        expect(page.locator("#file-preview-modal")).to_be_hidden()
        page.keyboard.press("+")
        page.keyboard.press("0")

        assert console_errors == []
        assert page_errors == []
    finally:
        page.close()
