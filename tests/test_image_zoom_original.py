"""Offline Chromium regression for the HD-to-original handoff in both image viewers."""

from functools import lru_cache
from io import BytesIO
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from PIL import Image
from playwright.sync_api import Browser, Locator, Page, Route, expect

from tests.test_chat_answers_v1271 import _boot
from tests.test_image_preview_dashboard import RENDERER

pytestmark = pytest.mark.browser

RAW = "/synthetic/wide + blue & green.jpg"
UPLOAD = "/uploads/portrait.jpg"
LIGHTBOX = ".img-lightbox"
FILE = "#file-preview-content"
ACTUAL = ".img-zoom-actual"
BADGE = ".img-original-pending"
WIDE = (3840, 1920)
TALL = (1600, 3200)
ETAG = '"screen-v1"'


def _url(path):
    return path if path.startswith("/uploads/") else "/api/files/raw?" + urlencode({"path": path})


def _screen(size):
    return tuple(round(n * min(1, 2560 / max(size))) for n in size)


@lru_cache(maxsize=12)
def _body(size, *, original=False):
    # The portrait JPEG is stored sideways. Headers and decoded pixels use display orientation.
    rotate = original and size[1] > size[0]
    image = Image.new("RGB", size[::-1] if rotate else size, "red" if original else "green")
    output = BytesIO()
    if original:
        exif = Image.Exif()
        exif[274] = 6 if rotate else 1
        image.save(output, "JPEG", exif=exif)
    else:
        image.save(output, "WEBP", method=0)
    return output.getvalue()


class Images:
    def __init__(self, page: Page):
        self.page = page
        self.sizes = {RAW: WIDE, UPLOAD: TALL}
        self.seen = []
        self.pending = {}
        page.route("**/static/js/file-preview-renderers.js*", lambda r: r.fulfill(
            path=RENDERER, content_type="application/javascript",
        ))
        page.route("**/api/files/raw?**", self.serve)
        page.route("**/uploads/**", self.serve)

    def serve(self, route: Route):
        request = route.request
        url = urlsplit(request.url)
        assert url[:2] == urlsplit(self.page.url)[:2]
        assert request.method == "GET"
        query = parse_qs(url.query, keep_blank_values=True)
        if url.path == "/api/files/raw":
            path, = query.pop("path")
        else:
            path = url.path
        preview, = query.pop("preview", ["original"])
        assert not query
        self.seen.append((path, preview))
        self.pending[path, preview] = route

    def open(self, viewer, path):
        with self.page.expect_request("**/*preview=2560"):
            if viewer == LIGHTBOX:
                self.page.evaluate("url => openImageLightbox(url)", _url(path))
            else:
                self.page.evaluate("path => openFilePreview(path)", path)
        box = self.page.locator(viewer)
        expect(box.locator(".img-zoom-in")).to_be_visible()
        return box

    def preview(self, path, *, cached=False):
        route = self.pending.pop((path, "2560"))
        headers = {"ETag": ETAG, "Cache-Control": "no-cache"}
        validator = route.request.headers.get("if-none-match")
        if cached:
            assert validator == ETAG
            route.fulfill(status=304, headers=headers)
            return
        assert validator is None
        size = self.sizes[path]
        screen = _screen(size)
        headers.update({
            "X-Original-Width": str(size[0]), "X-Original-Height": str(size[1]),
            "X-Preview-Width": str(screen[0]), "X-Preview-Height": str(screen[1]),
            "X-Preview-Downscaled": "1" if screen != size else "0",
        })
        route.fulfill(headers=headers, content_type="image/webp", body=_body(screen))

    def original(self, path):
        self.pending.pop((path, "original")).fulfill(
            content_type="image/jpeg", body=_body(self.sizes[path], original=True),
        )


@pytest.fixture
def images(browser: Browser):
    page = browser.new_page(reduced_motion="reduce", service_workers="block", has_touch=True)
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    try:
        page.add_init_script("window.__ORCH_LANG__ = 'en'")
        _boot(page)  # Aborts all non-fixture traffic, including any external network requests.
        page.evaluate("initFilePreviewModal()")
        yield Images(page)
        assert errors == []
    finally:
        page.context.close()


def _rect(box: Locator, size):
    img = box.locator("img")
    expect(img).to_have_js_property("naturalWidth", size[0])
    expect(img).to_have_js_property("naturalHeight", size[1])
    expect(img).to_be_visible()
    return img.evaluate("""async img => {
        await img.decode();
        await new Promise(requestAnimationFrame);
        await Promise.all(img.getAnimations().map(a => a.finished));
        const {x, y, width, height} = img.getBoundingClientRect();
        return [x, y, width, height];
    }""")


def _pinch(page, x, y):
    session = page.context.new_cdp_session(page)
    try:
        for event, radius in [("touchStart", 40), ("touchMove", 70), ("touchEnd", 0)]:
            points = [{"id": i, "x": px, "y": y} for i, px in enumerate((x - radius, x + radius))]
            session.send("Input.dispatchTouchEvent", {"type": event, "touchPoints": points if radius else []})
    finally:
        session.detach()


@pytest.mark.parametrize("viewer,path,gesture", [
    (LIGHTBOX, RAW, "plus"), (LIGHTBOX, UPLOAD, "wheel"),
    (LIGHTBOX, RAW, "pinch"), (LIGHTBOX, UPLOAD, "actual"),
    (FILE, UPLOAD, "plus"), (FILE, RAW, "wheel"), (FILE, UPLOAD, "pinch"),
    (FILE, RAW, "actual"), (FILE, UPLOAD, "toggle"), (FILE, RAW, "image"),
])
def test_first_zoom_preserves_anchor_and_pan_while_original_loads(images, viewer, path, gesture):
    page = images.page
    box = images.open(viewer, path)
    images.preview(path)
    size = images.sizes[path]
    screen = _screen(size)
    left, top, width, height = _rect(box, screen)
    assert images.seen == [(path, "2560")]
    expect(box.locator(BADGE)).to_be_hidden()

    cx, cy = left + width / 2, top + height / 2
    x, y = (round(cx) + 45, round(cy) - 35) if gesture in {"wheel", "pinch", "image"} else (cx, cy)
    if gesture == "wheel":
        page.mouse.move(x, y)
        page.mouse.wheel(0, -120)
    elif gesture == "pinch":
        _pinch(page, x, y)
    elif gesture == "image":
        page.mouse.click(x, y)
    else:
        control = {"plus": ".img-zoom-in", "actual": ACTUAL, "toggle": ".fp-zoom-toggle"}[gesture]
        box.locator(control).click()

    expect(box.locator(BADGE)).to_be_visible()
    zoomed = _rect(box, screen)
    assert zoomed[2] > width * 1.1
    # The image point under the gesture must stay under that same viewport pixel.
    assert zoomed[0] + (x - left) * zoomed[2] / width == pytest.approx(x, abs=2)
    assert zoomed[1] + (y - top) * zoomed[3] / height == pytest.approx(y, abs=2)
    assert images.seen == [(path, "2560"), (path, "original")]

    page.mouse.move(round(cx), round(cy))
    page.mouse.down()
    page.mouse.move(round(cx) + 37, round(cy) + 29, steps=3)
    page.mouse.up()
    panned = _rect(box, screen)
    assert panned[:2] == pytest.approx([zoomed[0] + 37, zoomed[1] + 29], abs=1)
    expect(box.locator(BADGE)).to_be_visible()
    images.original(path)
    final = _rect(box, size)
    expect(box.locator(BADGE)).to_be_hidden()
    assert final == pytest.approx(panned, abs=2)
    if gesture in {"actual", "toggle", "image"}:
        assert final[2:] == pytest.approx(size, abs=2)

    box.locator(".img-zoom-reset").click()
    _rect(box, size)
    box.locator(".img-zoom-in").click()
    assert _rect(box, size)[2] > width
    assert images.seen == [(path, "2560"), (path, "original")]


@pytest.mark.parametrize("viewer,control", [(LIGHTBOX, ACTUAL), (FILE, ACTUAL), (FILE, ".fp-zoom-toggle")])
def test_actual_size_clicked_before_hd_arrives(images, viewer, control):
    box = images.open(viewer, RAW)
    box.locator(control).click()
    assert images.seen == [(RAW, "2560")]
    images.preview(RAW)
    expect(box.locator(BADGE)).to_be_visible()
    assert _rect(box, _screen(WIDE))[2:] == pytest.approx(WIDE, abs=2)
    images.original(RAW)
    assert _rect(box, WIDE)[2:] == pytest.approx(WIDE, abs=2)
    expect(box.locator(BADGE)).to_be_hidden()
    assert images.seen == [(RAW, "2560"), (RAW, "original")]


@pytest.mark.parametrize("viewer,path", [(LIGHTBOX, UPLOAD), (FILE, RAW)])
@pytest.mark.parametrize("size", [(1600, 800), (1280, 2560)])
def test_full_size_preview_never_needs_another_get(images, viewer, path, size):
    images.sizes[path] = size
    box = images.open(viewer, path)
    images.preview(path)
    _rect(box, size)
    box.locator(ACTUAL).click()
    assert _rect(box, size)[2:] == pytest.approx(size, abs=2)
    box.locator(".img-zoom-in").click()
    assert _rect(box, size)[2] > size[0]
    expect(box.locator(BADGE)).to_be_hidden()
    assert images.seen == [(path, "2560")]


def test_revalidated_preview_retains_original_size_and_deduplicates_zoom(images):
    box = images.open(LIGHTBOX, RAW)
    images.preview(RAW)
    _rect(box, _screen(WIDE))
    images.page.keyboard.press("Escape")
    expect(box).to_have_count(0)
    box = images.open(FILE, RAW)
    images.preview(RAW, cached=True)
    _rect(box, _screen(WIDE))
    assert images.seen == [(RAW, "2560")] * 2
    box.locator(".img-zoom-in").click()
    expect(box.locator(BADGE)).to_be_visible()
    box.locator(ACTUAL).click()
    _rect(box, _screen(WIDE))
    images.original(RAW)
    assert _rect(box, WIDE)[2:] == pytest.approx(WIDE, abs=2)
    expect(box.locator(BADGE)).to_be_hidden()
    assert images.seen == [(RAW, "2560")] * 2 + [(RAW, "original")]


def test_late_original_cannot_replace_next_gallery_image(images):
    page = images.page
    with page.expect_request("**/*preview=2560"):
        page.evaluate("items => openImageLightbox(items[0], {items})", [_url(RAW), UPLOAD])
    box = page.locator(LIGHTBOX)
    expect(box.locator(".img-lightbox-counter")).to_have_text("1 / 2")
    images.preview(RAW)
    _rect(box, _screen(WIDE))
    box.locator(".img-zoom-in").click()
    expect(box.locator(BADGE)).to_be_visible()
    with page.expect_request("**/*preview=2560"):
        box.locator(".img-lightbox-next").click()
    expect(box.locator(".img-lightbox-counter")).to_have_text("2 / 2")
    images.preview(UPLOAD)
    before = _rect(box, _screen(TALL))
    images.original(RAW)
    assert _rect(box, _screen(TALL)) == pytest.approx(before, abs=1)
    expect(box.locator(BADGE)).to_be_hidden()
    assert images.seen == [(RAW, "2560"), (RAW, "original"), (UPLOAD, "2560")]


def test_original_decode_failure_leaves_zoomed_preview_usable(images):
    box = images.open(FILE, RAW)
    images.preview(RAW)
    fitted = _rect(box, _screen(WIDE))
    box.locator(".img-zoom-in").click()
    expect(box.locator(BADGE)).to_be_visible()
    zoomed = _rect(box, _screen(WIDE))
    images.pending.pop((RAW, "original")).fulfill(content_type="image/jpeg", body=b"invalid jpeg")
    expect(box.locator(BADGE)).to_be_hidden()
    assert _rect(box, _screen(WIDE)) == pytest.approx(zoomed, abs=1)
    box.locator(".img-zoom-reset").click()
    assert _rect(box, _screen(WIDE)) == pytest.approx(fitted, abs=1)
    assert images.seen == [(RAW, "2560"), (RAW, "original")]
