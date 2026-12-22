"""Original display dimensions and cache behavior on both image routes."""

import hashlib
import os
from io import BytesIO
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from app.routes import image_preview, system, tg


_ZOOM_HEADERS = ("x-original-width", "x-original-height", "x-preview-downscaled")


@pytest.fixture(params=["raw", "upload"])
def images(request, tmp_path, monkeypatch):
    uploads = tmp_path / "uploads"
    uploads.mkdir()
    monkeypatch.setattr(tg, "UPLOADS_DIR", uploads)
    monkeypatch.setattr(system, "_get_allowed_roots", lambda: [str(uploads)])
    monkeypatch.setattr(system, "get_all_sessions", lambda **kwargs: [])
    app = FastAPI()
    app.include_router(system.router)
    app.include_router(tg.router)

    def fetch(path, preview=2560, *, headers=None, download=False):
        params = {"preview": preview, "download": download}
        if request.param == "raw":
            params["path"] = str(path)
            return client.get("/api/files/raw", params=params, headers=headers)
        return client.get(f"/uploads/{path.name}", params=params, headers=headers)

    with TestClient(app) as client:
        yield uploads, fetch


def _assert_dimensions(response, original, preview):
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/webp"
    assert tuple(response.headers[name] for name in _ZOOM_HEADERS) == (
        str(original[0]), str(original[1]), "1" if original != preview else "0",
    )
    assert (int(response.headers["x-preview-width"]), int(response.headers["x-preview-height"])) == preview
    with Image.open(BytesIO(response.content)) as rendered:
        assert rendered.format == "WEBP"
        assert rendered.size == preview


def _legacy_etag(path, edge):
    key = repr((path, image_preview._version(path.stat()), edge, "webp-v2")).encode()
    return '"' + hashlib.sha256(key).hexdigest()[:32] + '"'


@pytest.mark.parametrize("size,preview", [
    ((2559, 180), (2559, 180)),
    ((2560, 180), (2560, 180)),
    ((2561, 180), (2560, 180)),
    ((180, 2561), (180, 2560)),
])
def test_hd_threshold(images, size, preview):
    uploads, fetch = images
    path = uploads / "threshold.bmp"
    Image.new("RGB", size, "green").save(path)
    _assert_dimensions(fetch(path), size, preview)


@pytest.mark.parametrize("orientation", [5, 6, 7, 8])
def test_original_dimensions_precede_jpeg_draft_and_follow_display_rotation(images, orientation):
    uploads, fetch = images
    path = uploads / "rotated.jpg"
    size = (5200, 5120)
    exif = Image.Exif()
    exif[274] = orientation
    Image.new("L", size, 90).save(path, exif=exif)
    with Image.open(path) as source:
        source.draft("RGB", (2560, 2560))
        assert source.size == (2600, 2560)
    _assert_dimensions(fetch(path), (5120, 5200), (2521, 2560))


def test_raw_download_and_efficient_passthrough_stay_exact(images):
    uploads, fetch = images
    path = uploads / "compact.png"
    Image.new("RGB", (3000, 180), "teal").save(path)
    original = path.read_bytes()
    for response in (fetch(path, 0), fetch(path, download=True), fetch(path)):
        assert response.status_code == 200
        assert response.headers["content-type"] == "image/png"
        assert response.content == original
        assert not response.headers.keys() & _ZOOM_HEADERS


def test_cache_hit_and_304_skip_opening_the_image(images, monkeypatch):
    uploads, fetch = images
    path = uploads / "cached.bmp"
    Image.new("RGB", (3200, 200), "blue").save(path)
    old_etag = _legacy_etag(path, 2560)
    fresh = fetch(path, headers={"If-None-Match": old_etag})
    _assert_dimensions(fresh, (3200, 200), (2560, 160))
    assert fresh.headers["etag"] != old_etag

    original_open = Path.open

    def reject_source_open(self, *args, **kwargs):
        assert self != path, "opened an already cached source"
        return original_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", reject_source_open)
    cached = fetch(path)
    assert cached.content == fresh.content
    assert cached.headers == fresh.headers

    def reject_cache_lookup(*args):
        pytest.fail("304 used the preview cache")

    monkeypatch.setattr(image_preview._hd, "get", reject_cache_lookup)
    unchanged = fetch(path, headers={"If-None-Match": fresh.headers["etag"]})
    assert unchanged.status_code == 304
    assert unchanged.content == b""
    assert unchanged.headers["etag"] == fresh.headers["etag"]
    assert not unchanged.headers.keys() & _ZOOM_HEADERS


def test_original_and_card_keep_legacy_validators(images):
    uploads, fetch = images
    path = uploads / "card.bmp"
    Image.new("RGB", (3200, 200), "blue").save(path)
    for edge in (0, 640):
        legacy_etag = _legacy_etag(path, edge)
        revalidated = fetch(path, edge, headers={"If-None-Match": legacy_etag})
        assert revalidated.status_code == 304
        assert revalidated.headers["etag"] == legacy_etag
        assert revalidated.content == b""
        response = fetch(path, edge)
        assert response.headers["etag"] == legacy_etag
        if edge:
            _assert_dimensions(response, (3200, 200), (640, 40))


@pytest.mark.parametrize("atomic", [False, True])
def test_replacement_at_same_path_updates_dimensions(images, atomic):
    uploads, fetch = images
    path = uploads / "same.bmp"
    Image.new("RGB", (2800, 160), "blue").save(path)
    original = path.stat()
    first = fetch(path)
    _assert_dimensions(first, (2800, 160), (2560, 146))

    replacement = path.with_name("replacement.bmp") if atomic else path
    Image.new("RGB", (160, 2800), "red").save(replacement)
    os.utime(replacement, ns=(original.st_atime_ns, original.st_mtime_ns))
    if atomic:
        replacement.replace(path)
    assert path.stat().st_size == original.st_size
    assert path.stat().st_mtime_ns == original.st_mtime_ns

    second = fetch(path, headers={"If-None-Match": first.headers["etag"]})
    assert second.headers["etag"] != first.headers["etag"]
    _assert_dimensions(second, (160, 2800), (146, 2560))


def test_path_authorization_precedes_cached_metadata_and_304(images, tmp_path, monkeypatch):
    uploads, fetch = images
    path = uploads / "restricted.bmp"
    Image.new("RGB", (3000, 180), "blue").save(path)
    authorized = fetch(path)
    _assert_dimensions(authorized, (3000, 180), (2560, 154))

    restricted_uploads = tmp_path / "restricted"
    restricted_uploads.mkdir()
    (restricted_uploads / path.name).symlink_to(path)
    monkeypatch.setattr(tg, "UPLOADS_DIR", restricted_uploads)
    monkeypatch.setattr(system, "_get_allowed_roots", lambda: [str(restricted_uploads)])
    for headers in ({}, {"If-None-Match": authorized.headers["etag"]}):
        denied = fetch(path, headers=headers)
        assert denied.status_code == 403
        assert not denied.headers.keys() & (*_ZOOM_HEADERS, "etag")
