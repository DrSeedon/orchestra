"""Synthetic image variants, conditional requests and route authorization."""

import asyncio
import os
import threading
from io import BytesIO
from random import Random

from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image, ImageCms
import pytest
from starlette.requests import Request

from app.auth import requires_auth
from app.routes import image_preview, system, tg


@pytest.fixture
def client(tmp_path, monkeypatch):
    uploads = tmp_path / "uploads"
    uploads.mkdir()
    monkeypatch.setattr(tg, "UPLOADS_DIR", uploads)
    monkeypatch.setattr(system, "_get_allowed_roots", lambda: [str(tmp_path)])
    monkeypatch.setattr(system, "get_all_sessions", lambda **kwargs: [])
    app = FastAPI()
    app.include_router(system.router)
    app.include_router(tg.router)
    with TestClient(app) as http:
        yield http


@pytest.fixture(params=["raw", "upload"])
def fetch(client, request):
    def get(path, preview=None, headers=None, download=False):
        params = {}
        if request.param == "raw":
            url = "/api/files/raw"
            params["path"] = str(path)
        else:
            url = f"/uploads/{path.name}"
        if preview is not None:
            params["preview"] = preview
        if download:
            params["download"] = 1
        assert requires_auth(url, "GET")
        response = client.get(url, params=params, headers=headers)
        if response.status_code in {200, 304} and (download or request.param == "upload"):
            assert response.headers["content-disposition"].startswith("attachment")
        return response

    return get


def test_variants_keep_orientation_profile_and_original(fetch, monkeypatch):
    path = tg.UPLOADS_DIR / "photo.JPG"
    profile = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    image = Image.new("RGB", (3200, 400), "red")
    image.paste("blue", (1600, 0, 3200, 400))
    exif = Image.Exif()
    exif[274] = 6
    image.save(path, quality=98, exif=exif, icc_profile=profile)
    original = path.read_bytes()
    options = []
    save = Image.Image.save

    def track_save(self, fp, format=None, **kw):
        options.append((format, kw["quality"], kw["method"]))
        return save(self, fp, format, **kw)

    monkeypatch.setattr(Image.Image, "save", track_save)
    hd = fetch(path, 2560)
    assert hd.status_code == 200
    assert hd.headers["x-content-type-options"] == "nosniff"
    assert hd.headers["cache-control"] == "no-cache"
    assert hd.headers["content-type"] == "image/webp"
    assert int(hd.headers["x-preview-width"]) == 320
    assert int(hd.headers["x-preview-height"]) == 2560
    assert len(hd.content) < len(original)
    with Image.open(BytesIO(hd.content)) as screen:
        assert screen.format == "WEBP" and screen.size == (320, 2560)
        assert screen.info["icc_profile"] == profile
        assert screen.getpixel((160, 10))[0] > 220
        assert screen.getpixel((160, 2500))[2] > 220
    assert fetch(path, 9999).content == hd.content
    card = fetch(path, 640, headers={"If-None-Match": hd.headers["etag"]})
    assert card.headers["etag"] != hd.headers["etag"]
    assert card.headers["x-preview-height"] == "640"
    assert options == [("WEBP", 92, 1), ("WEBP", 82, 4)]
    raw = fetch(path)
    assert raw.content == original
    assert raw.headers["etag"] != hd.headers["etag"]
    assert fetch(path, -1).content == original
    for preview in (None, 640, 2560):
        download = fetch(path, preview, download=True, headers={"If-None-Match": hd.headers["etag"]})
        assert download.headers["content-type"] == "image/jpeg"
        assert download.content == original == path.read_bytes()
    assert len(options) == 2


def test_alpha_and_no_upscale(fetch):
    path = tg.UPLOADS_DIR / "alpha.png"
    Image.new("RGBA", (1000, 200), (90, 160, 200, 99)).save(path, compress_level=0)
    for edge, expected in [(2560, (1000, 200)), (640, (640, 128))]:
        response = fetch(path, edge)
        with Image.open(BytesIO(response.content)) as image:
            assert image.format == "WEBP" and image.size == expected
            assert image.getpixel((100, 100))[3] == 99


@pytest.mark.parametrize("ext", ["png", "jpg", "webp"])
def test_efficient_original_keeps_exact_pixels(fetch, ext):
    path = tg.UPLOADS_DIR / f"small.{ext}"
    size = (3200, 240) if ext == "png" else (160, 100)
    Image.new("RGB", size, "green").save(path)
    response = fetch(path, 2560)
    assert response.content == path.read_bytes()
    assert "x-preview-width" not in response.headers
    if ext == "png":
        assert fetch(path, 640).headers["x-preview-width"] == "640"


def test_compact_png_keeps_lossless_detail_without_encoding(fetch, monkeypatch):
    path = tg.UPLOADS_DIR / "compact.png"
    image = Image.new("RGB", (2000, 1500), "white")
    detail = Image.frombytes("RGB", (2000, 140), Random(0).randbytes(2000 * 140 * 3))
    image.paste(detail)
    image.save(path)
    assert 768 * 1024 < path.stat().st_size <= 0.35 * image.width * image.height
    monkeypatch.setattr(Image.Image, "save", lambda *a, **kw: pytest.fail("unnecessary encode"))
    assert fetch(path, 2560).content == path.read_bytes()


def test_excessive_source_skips_decode_and_oversized_hd_result_is_discarded(fetch, monkeypatch):
    path = tg.UPLOADS_DIR / "large.jpg"
    Image.new("RGB", (3000, 120), "red").save(path)
    original = path.read_bytes()
    with monkeypatch.context() as patch:
        patch.setattr(image_preview, "_MAX_INPUT_BYTES", len(original) - 1)
        patch.setattr(Image, "open", lambda *a, **kw: pytest.fail("oversized input"))
        assert fetch(path, 2560).content == original

    def larger(self, fp, *args, **kwargs):
        fp.write(b"x" * (len(original) + 1))

    monkeypatch.setattr(Image.Image, "save", larger)
    assert fetch(path, 2560).content == original


@pytest.mark.parametrize("ext", ["gif", "webp", "png"])
def test_animation_is_not_flattened(fetch, ext):
    path = tg.UPLOADS_DIR / f"frames.{ext}"
    first, second = [Image.new("RGB", (2700, 80), color) for color in ("red", "blue")]
    first.save(path, save_all=True, append_images=[second], duration=200, loop=0)
    for edge in (640, 2560):
        response = fetch(path, edge)
        assert response.content == path.read_bytes()
        with Image.open(BytesIO(response.content)) as image:
            assert image.n_frames == 2


@pytest.mark.parametrize("ext", ["gif", "svg", "html", "png"])
def test_static_gif_active_content_and_bad_data_keep_original(fetch, ext):
    path = tg.UPLOADS_DIR / f"original.{ext}"
    if ext == "gif":
        Image.new("RGB", (3000, 100)).save(path)
    else:
        path.write_bytes(b"<svg/>")
    response = fetch(path, 2560)
    assert response.status_code == 200
    assert response.content == path.read_bytes()
    if ext in {"svg", "html"} and "content-disposition" not in response.headers:
        assert response.headers["content-security-policy"].startswith("sandbox")
        assert response.headers["x-content-type-options"] == "nosniff"


@pytest.mark.parametrize("replace", [False, True])
def test_etag_handles_rewrites_without_mtime_or_length_change(fetch, replace, monkeypatch):
    path = tg.UPLOADS_DIR / "rewrite.bmp"
    Image.new("RGB", (3000, 90), "blue").save(path)
    original = path.stat()
    old = {edge: fetch(path, edge) for edge in (None, 640, 2560)}
    etag = old[2560].headers["etag"]
    with monkeypatch.context() as patch:
        patch.setattr(image_preview._hd, "get", lambda *args: pytest.fail("304 ran the encoder"))
        result = fetch(path, 2560, headers={"If-None-Match": f'"other", W/{etag}'})
        assert result.status_code == 304 and result.content == b""
        assert result.headers["etag"] == etag
    new_path = path.with_name("new.bmp") if replace else path
    Image.new("RGB", (3000, 90), "red").save(new_path)
    os.utime(new_path, ns=(original.st_atime_ns, original.st_mtime_ns))
    if replace:
        new_path.replace(path)
    assert path.stat().st_size == original.st_size
    assert path.stat().st_mtime_ns == original.st_mtime_ns
    date = old[2560].headers["last-modified"]
    assert fetch(path, 2560, headers={"If-Modified-Since": date}).status_code == 200
    for edge, response in old.items():
        headers = {"If-None-Match": response.headers["etag"], "If-Modified-Since": date}
        current = fetch(path, edge, headers=headers)
        assert current.status_code == 200 and current.content != response.content
        assert current.headers["etag"] != response.headers["etag"]


def test_replacement_during_render_requires_fresh_authorization(fetch, monkeypatch):
    path = tg.UPLOADS_DIR / "swap.bmp"
    new = tg.UPLOADS_DIR / "other.bmp"
    Image.new("RGB", (3000, 80), "red").save(path)
    Image.new("RGB", (3000, 80), "blue").save(new)
    render = image_preview._render

    def swap(*args):
        body = render(*args)
        new.replace(path)
        return body

    with monkeypatch.context() as patch:
        patch.setattr(image_preview, "_render", swap)
        result = fetch(path, 2560)
        assert result.status_code == 409 and not result.content
    with Image.open(BytesIO(fetch(path, 2560).content)) as fresh:
        assert fresh.getpixel((100, 10))[2] > 220


def test_authorization_and_archived_fallback_precede_cache(client, tmp_path, monkeypatch):
    scope = tmp_path / "project"
    (scope / ".git").mkdir(parents=True)
    file = scope / "screen.bmp"
    Image.new("RGB", (3000, 90), "red").save(file)
    root = tmp_path / "worktrees"
    worktree = root / system._slugify(str(scope)) / "retired"
    monkeypatch.setattr(system, "WORKTREE_ROOT", root)
    monkeypatch.setattr(system, "get_all_sessions", lambda **kwargs: [
        {"status": "archived", "scope": str(scope), "worktree_path": str(worktree)},
    ])

    def raw(path, **kwargs):
        return client.get("/api/files/raw", params={"path": str(path), "preview": 2560}, **kwargs)

    archived = raw(worktree / file.name)
    assert archived.headers["x-preview-width"] == "2560"
    headers = {"If-None-Match": archived.headers["etag"]}
    (tg.UPLOADS_DIR / file.name).symlink_to(file)
    for url in ("/uploads/screen.bmp", "/uploads/%2E%2E/project/screen.bmp"):
        assert client.get(url, params={"preview": 2560}, headers=headers).status_code == 403
    (scope / ".git" / file.name).symlink_to(file)
    assert raw(worktree / ".git" / file.name, headers=headers).status_code == 403
    assert raw(tmp_path.parent / file.name, headers=headers).status_code == 403
    worktree.mkdir(parents=True)
    assert raw(worktree / file.name, headers=headers).status_code == 404
    assert client.get("/uploads/missing.png?preview=2560", headers=headers).status_code == 404


@pytest.mark.asyncio
async def test_concurrent_misses_share_one_off_loop_encode_and_evict(tmp_path, monkeypatch):
    monkeypatch.setattr(system, "_get_allowed_roots", lambda: [str(tmp_path)])
    monkeypatch.setattr(tg, "UPLOADS_DIR", tmp_path)
    path = tmp_path / "shared.bmp"
    Image.new("RGB", (3000, 80), "green").save(path)
    request = Request({"type": "http", "method": "GET", "headers": []})
    render = image_preview._render
    workers = []

    def track(*args):
        workers.append(threading.get_ident())
        return render(*args)

    monkeypatch.setattr(image_preview, "_render", track)
    cache = image_preview._PreviewCache("test-preview", 2, 1024 * 1024)
    monkeypatch.setattr(image_preview, "_hd", cache)
    with cache.executor:
        a, b = await asyncio.gather(
            system.get_file_raw(str(path), request, preview=2560),
            tg.serve_upload(path.name, request, preview=2560),
        )
        assert a.body == b.body and a.headers["etag"] == b.headers["etag"]
        assert len(workers) == 1 and workers[0] != threading.get_ident()
        cache.budget = len(a.body)
        other = tmp_path / "another.bmp"
        other.write_bytes(path.read_bytes())
        await tg.serve_upload(other.name, request, preview=2560)
        assert cache.used <= cache.budget and len(cache.items) == 1
        await tg.serve_upload(path.name, request, preview=2560)
        assert len(workers) == 3
