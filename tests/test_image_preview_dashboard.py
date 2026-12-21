"""Offline dashboard tests for progressive image previews and original actions."""

from io import BytesIO
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from PIL import Image
from playwright.sync_api import Browser, Locator, Page, Route, expect

from tests.test_chat_answers_v1271 import _boot
from tests.test_file_preview_formats import _make_png_bytes
from tests.test_send_file_universal_open_v1473 import _emit_send_file, _emit_send_files

pytestmark = pytest.mark.browser

RENDERER = Path(__file__).resolve().parents[1] / "app/static/js/file-preview-renderers.js"
FIRST = "/synthetic/blue + green & yellow.png"
SECOND = "/synthetic/next.png"
UPLOAD = "/uploads/snapshot.png"
THUMB = (38, 91, 211)
NEXT_THUMB = (103, 50, 165)
HD = (19, 183, 96)
UPDATED = (251, 186, 36)
ORIGINAL = (192, 34, 73)


def _original(link: Locator, path: str, *, download=False) -> str:
    expect(link).to_be_visible()
    href = link.evaluate("a => a.href")
    url = urlsplit(href)
    assert url[:2] == urlsplit(link.page.url)[:2]
    assert url.path == "/api/files/raw"
    query = {"path": [path]}
    if download:
        query["download"] = ["1"]
    assert parse_qs(url.query, keep_blank_values=True) == query
    return href


def _painted(stage: Locator, color: tuple[int, int, int]) -> None:
    # The src attribute remains the original, even while a different image is visible.
    with Image.open(BytesIO(stage.screenshot(animations="disabled"))) as shot:
        for offset in (-100, 100):
            assert shot.getpixel((shot.width // 2 + offset, shot.height // 2)) == color


def _decoded(stage: Locator, width: int, color: tuple[int, int, int]) -> None:
    # Intrinsic dimensions can become available before asynchronous decoding and paint.
    image = stage.locator("img")
    expect(image).to_have_js_property("naturalWidth", width)
    expect(image).to_be_visible()
    image.evaluate("""async img => {
        await img.decode();
        await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
    }""")
    _painted(stage, color)


class Images:
    def __init__(self, page: Page):
        self.page = page
        self.seen: list[tuple[str, str]] = []
        self.pending: dict[str, Route] = {}
        self.renderer_available = True

    def serve(self, route: Route) -> None:
        url = urlsplit(route.request.url)
        if url[:2] != urlsplit(self.page.url)[:2] or route.request.method != "GET":
            route.abort()
        elif url.path == "/static/js/file-preview-renderers.js" and self.renderer_available:
            route.fulfill(path=RENDERER, content_type="application/javascript")
        elif url.path == "/api/files/content":
            route.fulfill(json={"error": "binary file"})
        elif url.path == "/api/files/raw" or url.path.startswith("/uploads/"):
            query = parse_qs(url.query, keep_blank_values=True)
            path = query["path"][0] if url.path == "/api/files/raw" else url.path
            preview, = query.get("preview", ["original"])
            self.seen.append((path, preview))
            if preview == "2560":
                self.pending[path] = route
            elif preview == "640":
                color = NEXT_THUMB if path == SECOND else THUMB
                route.fulfill(content_type="image/png", body=_make_png_bytes(640, 320, color))
            else:
                route.fulfill(content_type="image/png", body=_make_png_bytes(3200, 1600, ORIGINAL))
        else:
            route.abort()

    def release(self, path: str, color=HD) -> None:
        route = self.pending.pop(path)
        route.fulfill(content_type="image/png", body=_make_png_bytes(2560, 1280, color))


@pytest.fixture
def images(browser: Browser):
    page = browser.new_page(reduced_motion="reduce", service_workers="block")
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    try:
        page.add_init_script("window.__ORCH_LANG__ = 'en'")
        _boot(page)
        images = Images(page)
        # Intercept the first navigation in a new Original tab as well as in-page requests.
        page.context.route("**/*", images.serve)
        page.unroute("**/*")
        page.evaluate("initFilePreviewModal()")
        yield images
        assert errors == []
    finally:
        page.context.close()


def test_chat_paints_loaded_thumbnail_then_hd_before_explicit_original(images):
    page = images.page
    _emit_send_file(page, FIRST, "preview-single")
    thumb = page.locator("#chat img.sf-thumb")
    expect(thumb).to_have_js_property("naturalWidth", 640)
    assert images.seen == [(FIRST, "640")]

    thumb.click()
    box = page.locator(".img-lightbox")
    _painted(box, THUMB)
    assert images.seen == [(FIRST, "640"), (FIRST, "2560")]
    original = box.locator("a.img-zoom-open")
    expect(original).to_have_accessible_name("Original")
    expect(original).to_have_attribute("target", "_blank")
    href = _original(original, FIRST)
    _original(box.locator("a.img-zoom-download"), FIRST, download=True)

    images.release(FIRST)
    _decoded(box, 2560, HD)
    assert images.seen == [(FIRST, "640"), (FIRST, "2560")]

    with page.context.expect_page() as opened:
        original.click()
    expect(opened.value.locator("img")).to_have_js_property("naturalWidth", 3200)
    assert opened.value.url == href
    assert images.seen == [(FIRST, "640"), (FIRST, "2560"), (FIRST, "original")]


def test_late_gallery_response_cannot_replace_current_photo(images):
    page = images.page
    _emit_send_files(page, [FIRST, SECOND], "preview-gallery")
    cards = page.locator("#chat img.sf-thumb")
    for thumb in (cards.first, cards.last):
        expect(thumb).to_have_js_property("naturalWidth", 640)
    cards.first.click()
    box = page.locator(".img-lightbox")
    _painted(box, THUMB)
    box.locator(".img-lightbox-next").click()
    expect(box.locator(".img-lightbox-counter")).to_have_text("2 / 2")
    _painted(box, NEXT_THUMB)
    images.release(SECOND)
    _decoded(box, 2560, HD)
    images.release(FIRST, UPDATED)
    _decoded(box, 2560, HD)
    _original(box.locator("a.img-zoom-open"), SECOND)
    _original(box.locator("a.img-zoom-download"), SECOND, download=True)
    assert sorted(images.seen[:2]) == [(FIRST, "640"), (SECOND, "640")]
    assert images.seen[2:] == [(FIRST, "2560"), (SECOND, "2560")]


@pytest.mark.parametrize("renderer", [True, False], ids=["normal", "renderer-unavailable"])
def test_file_viewer_uses_hd_and_reopens_changed_file(images, renderer):
    page = images.page
    images.renderer_available = renderer
    _emit_send_files(page, [FIRST], "preview-file")
    expect(page.locator("#chat img.sf-thumb")).to_have_js_property("naturalWidth", 640)
    modal = page.locator("#file-preview-modal")
    for color in (HD, UPDATED):
        with page.expect_request("**/api/files/raw?**"):
            page.locator("#chat a.sf-file-name-link").click()
        expect(modal).to_be_visible()
        assert images.seen[-1] == (FIRST, "2560")
        _original(modal.locator("#file-preview-open"), FIRST)
        _original(modal.locator("#file-preview-download"), FIRST)
        expect(modal.locator("#file-preview-download")).to_have_attribute("download", Path(FIRST).name)
        images.release(FIRST, color)
        expect(modal.locator(".fp-img-dims")).to_have_count(int(renderer))
        _decoded(modal.locator(".fp-img-stage"), 2560, color)
        modal.locator("#file-preview-close").click()
        expect(modal).to_be_hidden()
    assert images.seen == [(FIRST, "640"), (FIRST, "2560"), (FIRST, "2560")]


@pytest.mark.parametrize("restored", [False, True], ids=["upload", "restored-draft"])
def test_upload_shows_thumbnail_until_hd_and_falls_back_on_decode_error(images, restored):
    page = images.page
    if restored:
        page.evaluate("url => showImagePreview(url)", UPLOAD)
    else:
        page.evaluate(
            """([bytes, url]) => {
                const file = new File([new Uint8Array(bytes)], 'snapshot.png', {type: 'image/png'});
                _showUploadingChip(file).complete('/synthetic/snapshot.png', url);
            }""",
            [list(_make_png_bytes()), UPLOAD],
        )
        expect(page.locator(".upload-file-download")).to_have_attribute("href", UPLOAD)
    thumb = page.locator("#paste-preview img")
    expect(thumb).to_have_js_property("naturalWidth", 640)
    assert images.seen == [(UPLOAD, "640")]
    thumb.click()
    stage = page.locator("#file-preview-content .fp-img-stage")
    _painted(stage, THUMB)
    assert images.seen == [(UPLOAD, "640"), (UPLOAD, "2560")]
    expect(page.locator("#file-preview-open")).to_have_attribute("href", UPLOAD)
    expect(page.locator("#file-preview-download")).to_have_attribute("href", UPLOAD)
    images.pending.pop(UPLOAD).fulfill(content_type="image/png", body=b"invalid png")
    _decoded(stage, 3200, ORIGINAL)
    assert images.seen == [(UPLOAD, "640"), (UPLOAD, "2560"), (UPLOAD, "original")]


def test_markdown_upload_has_one_card_and_one_lightbox_request(images):
    page = images.page
    page.evaluate("url => addChatEntry('text', '![snapshot](' + url + ')')", UPLOAD)
    thumb = page.locator("#chat img")
    expect(thumb).to_have_count(1)
    expect(thumb).to_have_js_property("naturalWidth", 640)
    assert images.seen == [(UPLOAD, "640")]
    thumb.click()
    box = page.locator(".img-lightbox")
    _painted(box, THUMB)
    expect(box.locator("a.img-zoom-open")).to_have_attribute("href", UPLOAD)
    images.release(UPLOAD)
    _decoded(box, 2560, HD)
    assert images.seen == [(UPLOAD, "640"), (UPLOAD, "2560")]


def test_other_origin_with_upload_path_keeps_its_own_query(images):
    page = images.page
    src = "https://images.invalid/uploads/photo.png?preview=640&variant=small"
    requested = []

    def external(route):
        requested.append(route.request.url)
        route.fulfill(content_type="image/png", body=_make_png_bytes())

    page.route("https://images.invalid/**", external)
    page.evaluate("src => openImageLightbox(src)", src)
    box = page.locator(".img-lightbox")
    expect(box.locator("img")).to_have_js_property("naturalWidth", 8)
    expect(box.locator("a.img-zoom-open")).to_have_attribute("href", src)
    assert requested == [src]
    assert images.seen == []
