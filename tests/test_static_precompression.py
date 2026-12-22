"""Offline ASGI coverage for versioned static representation selection."""

import asyncio
import gzip
import os
import random
import threading
from collections import OrderedDict
from contextlib import asynccontextmanager
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import pytest
from fastapi import FastAPI
from starlette.responses import Response, StreamingResponse

from app import static_gzip

SOURCE = b"const fixture = 'static gzip test';\n" * 4000
URL = "/static/js/app.js?v=fixture"


def write_asset(root, name="js/app.js", payload=SOURCE):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    return path


@asynccontextmanager
async def offline_client(app):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test", trust_env=False) as client:
        yield client


async def wire(client, url=URL, *, method="GET", encoding="gzip", **headers):
    headers["accept-encoding"] = encoding
    async with client.stream(method, url, headers=headers) as response:
        return response, b"".join([chunk async for chunk in response.aiter_raw()])


class _DashboardAssets(HTMLParser):
    def __init__(self):
        super().__init__()
        self.urls = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "script":
            url = attrs.get("src")
        elif tag == "link" and "stylesheet" in (attrs.get("rel") or "").split():
            url = attrs.get("href")
        else:
            return
        if url and url.startswith("/static/") and urlsplit(url).path.endswith((".js", ".css")):
            self.urls.append(url)


@pytest.fixture
def site(tmp_path):
    static = tmp_path / "static"
    asset = write_asset(static)
    files = static_gzip.VersionedStatic(directory=static)
    app = FastAPI()
    app.mount("/static", files)
    app.add_middleware(static_gzip.GZipMiddleware, minimum_size=static_gzip.MINIMUM_SIZE)
    return app, files, asset


@pytest.mark.asyncio
async def test_production_wire_respects_identity_ranges_and_auth(monkeypatch):
    from app.main import app

    monkeypatch.setenv("DASHBOARD_USER", "fixture")
    async with offline_client(app) as client:
        identity, source = await wire(client, encoding="gzip;q=0, identity;q=1")
        compressed, coded = await wire(client)
        ranged, raw = await wire(client, range="bytes=100-3100")
        unchanged, body = await wire(client, **{"if-none-match": compressed.headers["etag"]})
        protected = await client.get("/api/sessions")

    assert identity.status_code == compressed.status_code == 200
    assert "content-encoding" not in identity.headers
    assert compressed.headers["content-encoding"] == "gzip"
    assert gzip.decompress(coded) == source
    assert compressed.headers["etag"] != identity.headers["etag"]
    assert ranged.status_code == 206
    assert ranged.headers["content-range"] == f"bytes 100-3100/{len(source)}"
    assert ranged.headers["content-length"] == "3001"
    assert "content-encoding" not in ranged.headers
    assert raw == source[100:3101]
    assert unchanged.status_code == 304 and body == b""
    for response in (identity, compressed, ranged, unchanged):
        assert response.headers["vary"].lower() == "accept-encoding"
    assert protected.status_code == 401


@pytest.mark.asyncio
async def test_two_sequential_dashboard_loads_reuse_all_eager_gzip_assets(monkeypatch):
    from app.main import app

    monkeypatch.delenv("DASHBOARD_USER", raising=False)
    monkeypatch.delenv("DASHBOARD_PASSWORD", raising=False)
    static = next(route.app for route in app.routes if route.name == "static")
    monkeypatch.setattr(static, "_gzip_cache", OrderedDict())
    builds = []
    original = static_gzip._build_gzip

    def build(path, snapshot):
        builds.append(Path(path))
        return original(path, snapshot)

    monkeypatch.setattr(static_gzip, "_build_gzip", build)
    async with offline_client(app) as client:
        page = await client.get("/", headers={"Accept-Encoding": "identity"})
        assert page.status_code == 200
        parser = _DashboardAssets()
        parser.feed(page.text)
        paths = {
            url: (Path(static.directory) / urlsplit(url).path.removeprefix("/static/")).resolve()
            for url in parser.urls
        }
        sources = {url: path.read_bytes() for url, path in paths.items()}
        eligible = {
            url: paths[url]
            for url, source in sources.items()
            if static_gzip.MINIMUM_SIZE <= len(source) <= static_gzip._MAX_FILE_SIZE
        }
        assert {"app.js", "chat.js", "style.css"} <= {path.name for path in eligible.values()}

        cold = {}
        for url, source in sources.items():
            response, body = await wire(client, url)
            assert response.status_code == 200
            assert (gzip.decompress(body) if response.headers.get("content-encoding") == "gzip" else body) == source
            cold[url] = body
        assert set(builds) == set(eligible.values()) and len(builds) == len(eligible)

        builds.clear()
        for url, body in cold.items():
            response, warm = await wire(client, url)
            assert response.status_code == 200
            if url in eligible:
                assert warm == body
            assert (gzip.decompress(warm) if response.headers.get("content-encoding") == "gzip" else warm) == sources[url]
        assert len(builds) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(("encoding", "expected"), [
    ("", "identity"),
    ("GZip", "gzip"),
    ("br, gzip;q=0", "identity"),
    ("gzip;q=0.4, identity;q=0.9", "identity"),
    ("*;q=0.8, identity;q=0", "gzip"),
    ("*;q=1, gzip;q=0", "identity"),
    ("*;q=0, gzip;q=0.7", "gzip"),
    ("gzip;q=0, identity;q=0", None),
])
async def test_representation_negotiation(site, encoding, expected):
    app, _, _ = site
    async with offline_client(app) as client:
        response, body = await wire(client, encoding=encoding)
    assert response.headers["vary"].lower() == "accept-encoding"
    if expected is None:
        assert response.status_code == 406 and body == b""
    else:
        assert response.status_code == 200 and int(response.headers["content-length"]) == len(body)
        if expected == "gzip":
            assert response.headers["content-encoding"] == "gzip"
            assert gzip.decompress(body) == SOURCE
        else:
            assert "content-encoding" not in response.headers and body == SOURCE


@pytest.mark.asyncio
async def test_conditional_headers_and_head(site):
    app, _, _ = site
    head_messages = []

    async def capture(scope, receive, send):
        async def record(message):
            if scope["method"] == "HEAD" and message["type"] == "http.response.body":
                head_messages.append(message.get("body", b""))
            await send(message)

        await app(scope, receive, record)

    async with offline_client(capture) as client:
        zipped, coded = await wire(client)
        identity, _ = await wire(client, encoding="identity")
        head, _ = await wire(client, method="HEAD", range="bytes=100-3100")
        head_identity, _ = await wire(client, method="HEAD", encoding="identity", range="bytes=100-3100")
        assert head.status_code == head_identity.status_code == 200
        for expected, response in ((zipped, head), (identity, head_identity)):
            for name in ("content-length", "last-modified", "etag", "vary", "cache-control"):
                assert response.headers[name] == expected.headers[name]
            assert response.headers.get("content-encoding") == expected.headers.get("content-encoding")
        assert head_messages == [b"", b""]
        assert int(head.headers["content-length"]) == len(coded)
        for representation, encoding in ((zipped, "gzip"), (identity, "identity")):
            etag = representation.headers["etag"]
            date = representation.headers["last-modified"]
            for headers in (
                {"if-none-match": f'"unrelated,tag", W/{etag}'},
                {"if-none-match": "*"},
                {"if-modified-since": date},
            ):
                cached, body = await wire(client, encoding=encoding, **headers)
                assert cached.status_code == 304 and body == b""
                for name in ("etag", "vary", "cache-control", "last-modified"):
                    assert cached.headers[name] == representation.headers[name]
                assert "content-length" not in cached.headers

        for method in ("GET", "HEAD"):
            for encoding, other in (("gzip", identity), ("identity", zipped)):
                response, _ = await wire(client, method=method, encoding=encoding, **{
                    "if-none-match": other.headers["etag"],
                    "if-modified-since": other.headers["last-modified"],
                })
                assert response.status_code == 200


@pytest.mark.asyncio
async def test_range_and_if_range(site):
    app, _, _ = site
    async with offline_client(app) as client:
        zipped, _ = await wire(client)
        identity, _ = await wire(client, encoding="identity")
        for validator in (identity.headers["etag"], identity.headers["last-modified"]):
            partial, body = await wire(client, range="bytes=500-4500", **{"if-range": validator})
            assert partial.status_code == 206 and body == SOURCE[500:4501]
            assert partial.headers["content-range"] == f"bytes 500-4500/{len(SOURCE)}"
            assert partial.headers["etag"] == identity.headers["etag"]
            assert "content-encoding" not in partial.headers

        for validator in (zipped.headers["etag"], "W/" + identity.headers["etag"], '"stale"'):
            full, body = await wire(client, range="bytes=500-4500", **{"if-range": validator})
            assert full.status_code == 200 and body == SOURCE
            assert "content-range" not in full.headers and "content-encoding" not in full.headers

        multi, body = await wire(client, range="bytes=20-3999,5000-9000")
        assert multi.status_code == 206
        assert multi.headers["content-type"].startswith("multipart/byteranges;")
        assert "content-encoding" not in multi.headers
        assert SOURCE[20:4000] in body and SOURCE[5000:9001] in body
        for value, status in (("bytes=99999999-", 416), ("invalid", 400)):
            rejected, _ = await wire(client, range=value)
            assert rejected.status_code == status and rejected.headers["vary"].lower() == "accept-encoding"
            assert rejected.headers["cache-control"] == "no-cache"
        compressed, body = await wire(client, encoding="gzip, identity;q=0", range="bytes=0-3099")
        assert compressed.status_code == 200 and "content-range" not in compressed.headers
        assert gzip.decompress(body) == SOURCE


@pytest.mark.asyncio
async def test_concurrent_misses_share_build_off_loop_and_survive_cancellation(site, monkeypatch):
    app, files, _ = site
    started, release = threading.Event(), threading.Event()
    calls = []
    original = static_gzip._build_gzip

    def build(*args):
        calls.append(threading.get_ident())
        started.set()
        assert release.wait(5)
        return original(*args)

    monkeypatch.setattr(static_gzip, "_build_gzip", build)
    async with offline_client(app) as client:
        first = asyncio.create_task(wire(client))
        try:
            assert await asyncio.to_thread(started.wait, 5)
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
            others = [
                asyncio.create_task(wire(client, f"/static/js/app.js?v={index}"))
                for index in range(8)
            ]
        finally:
            release.set()
        replies = await asyncio.gather(*others)
        warm = await wire(client)
    assert len(calls) == 1 and calls[0] != threading.get_ident()
    assert len(files._gzip_cache) == 1 and not files._gzip_pending
    for response, body in [*replies, warm]:
        assert response.status_code == 200 and body == warm[1]
        assert gzip.decompress(body) == SOURCE


@pytest.mark.asyncio
async def test_file_edits_and_replacements_invalidate_even_at_same_mtime_and_size(site):
    app, _, asset = site
    async with offline_client(app) as client:
        first, _ = await wire(client)
        first_identity, _ = await wire(client, encoding="identity")
        initial_stat = asset.stat()
        changed = b"x" + SOURCE[1:]
        asset.write_bytes(changed)
        os.utime(asset, ns=(initial_stat.st_atime_ns, initial_stat.st_mtime_ns))
        second, body = await wire(client, **{"if-none-match": first.headers["etag"]})
        assert second.status_code == 200 and gzip.decompress(body) == changed
        second_identity, body = await wire(client, encoding="identity", **{
            "if-none-match": first_identity.headers["etag"],
        })
        assert second_identity.status_code == 200 and body == changed

        replacement = asset.with_name("replacement.js")
        changed_again = b"y" + SOURCE[1:]
        replacement.write_bytes(changed_again)
        os.utime(replacement, ns=(initial_stat.st_atime_ns, initial_stat.st_mtime_ns))
        os.replace(replacement, asset)
        third, body = await wire(client, **{"if-none-match": second.headers["etag"]})
        assert third.status_code == 200 and gzip.decompress(body) == changed_again
        assert len({first.headers["etag"], second.headers["etag"], third.headers["etag"]}) == 3


@pytest.mark.asyncio
async def test_retries_a_file_change_between_lookup_and_build(site, monkeypatch):
    app, files, asset = site
    original = static_gzip._build_gzip
    changed = b"x" + SOURCE[1:]
    calls = []

    def build(*args):
        calls.append(args)
        if len(calls) == 1:
            asset.write_bytes(changed)
        return original(*args)

    monkeypatch.setattr(static_gzip, "_build_gzip", build)
    async with offline_client(app) as client:
        response, body = await wire(client)
    assert response.status_code == 200 and gzip.decompress(body) == changed
    assert len(calls) == 2 and len(files._gzip_cache) == 1 and not files._gzip_pending


@pytest.mark.asyncio
async def test_bounded_cache_evicts_least_recently_used(site, monkeypatch):
    app, files, asset = site
    monkeypatch.setattr(static_gzip, "_MAX_ENTRIES", 2)
    for name in ("chat.js", "third.js"):
        asset.with_name(name).write_bytes(SOURCE)
    async with offline_client(app) as client:
        for name in ("app.js", "chat.js", "app.js", "third.js"):
            response, body = await wire(client, f"/static/js/{name}?v=fixture")
            assert response.status_code == 200 and gzip.decompress(body) == SOURCE
    assert [os.path.basename(path) for path, _ in files._gzip_cache] == ["app.js", "third.js"]


@pytest.mark.asyncio
async def test_byte_budget_evicts_lru_and_skips_oversized_representations(site, monkeypatch):
    app, files, asset = site
    for name in ("chat.js", "third.js"):
        asset.with_name(name).write_bytes(SOURCE)
    oversized = random.Random(42).randbytes(4096)
    asset.with_name("oversized.js").write_bytes(oversized)

    async with offline_client(app) as client:
        _, body = await wire(client)
        limit = 2 * len(body)
        monkeypatch.setattr(static_gzip, "_MAX_CACHE_BYTES", limit)

        for name in ("chat.js", "app.js", "third.js"):
            response, body = await wire(client, f"/static/js/{name}?v=fixture")
            assert response.status_code == 200 and gzip.decompress(body) == SOURCE
        assert [os.path.basename(path) for path, _ in files._gzip_cache] == ["app.js", "third.js"]
        assert sum(len(body) for body, _ in files._gzip_cache.values()) == limit

        response, body = await wire(client, "/static/js/oversized.js?v=fixture")
        assert response.status_code == 200 and gzip.decompress(body) == oversized
        assert len(body) > limit
    assert [os.path.basename(path) for path, _ in files._gzip_cache] == ["app.js", "third.js"]


@pytest.mark.asyncio
async def test_prewarm_reuses_existing_cache_before_first_request_and_invalidates(site, monkeypatch):
    app, files, asset = site
    names = ("css/style.css", "js/chat.js", "js/app.js")
    for name in names:
        write_asset(Path(files.directory), name)
    builds = []
    original = static_gzip._build_gzip

    def build(path, snapshot):
        builds.append((Path(path).name, threading.get_ident()))
        return original(path, snapshot)

    monkeypatch.setattr(static_gzip, "_build_gzip", build)
    await files.prewarm()
    assert {name for name, _ in builds} == {"style.css", "chat.js", "app.js"}
    assert all(thread != threading.get_ident() for _, thread in builds)
    assert len(files._gzip_cache) == 3 and not files._gzip_pending

    async with offline_client(app) as client:
        for name in names:
            response, body = await wire(client, f"/static/{name}?v=fixture")
            assert response.status_code == 200 and gzip.decompress(body) == SOURCE
        assert len(builds) == 3
        updated = b"x" + SOURCE[1:]
        asset.write_bytes(updated)
        response, body = await wire(client)
        assert response.status_code == 200 and gzip.decompress(body) == updated
        assert len(builds) == 4 and builds[-1][0] == "app.js"


@pytest.mark.asyncio
async def test_prewarm_failure_is_benign_and_cannot_warm_an_escaping_symlink(site, tmp_path, monkeypatch, caplog):
    app, files, asset = site
    write_asset(Path(files.directory), "css/style.css")
    outside = write_asset(tmp_path, "outside.js")
    asset.with_name("chat.js").symlink_to(outside)
    attempts = []
    started, release = threading.Event(), threading.Event()
    request_joined = asyncio.Event()
    original = static_gzip._build_gzip
    original_encoded = files._encoded

    def build(path, snapshot):
        attempts.append(Path(path).name)
        if len(attempts) == 1:
            started.set()
            assert release.wait(5)
            raise RuntimeError("synthetic compression failure")
        return original(path, snapshot)

    async def observe(path, snapshot, *, warming=False):
        if not warming:
            request_joined.set()
        return await original_encoded(path, snapshot, warming=warming)

    monkeypatch.setattr(static_gzip, "_build_gzip", build)
    monkeypatch.setattr(files, "_encoded", observe)
    async with offline_client(app) as client:
        warmup = asyncio.create_task(files.prewarm())
        try:
            assert await asyncio.to_thread(started.wait, 5)
            request = asyncio.create_task(wire(client, "/static/css/style.css?v=fixture"))
            await asyncio.wait_for(request_joined.wait(), 5)
        finally:
            release.set()
        await warmup
        response, body = await request
        assert response.status_code == 200 and gzip.decompress(body) == SOURCE
        response, body = await wire(client, URL)
        assert response.status_code == 200 and gzip.decompress(body) == SOURCE
    assert sorted(attempts) == ["app.js", "style.css", "style.css"]
    assert "Static gzip warmup failed for" in caplog.text and "style.css" in caplog.text
    assert not files._gzip_pending


@pytest.mark.asyncio
async def test_prewarm_cancellation_joins_its_active_build(site, monkeypatch):
    _, files, _ = site
    started, release = threading.Event(), threading.Event()
    original = static_gzip._build_gzip

    def build(*args):
        started.set()
        assert release.wait(5)
        return original(*args)

    monkeypatch.setattr(static_gzip, "_build_gzip", build)
    warmup = asyncio.create_task(files.prewarm())
    try:
        assert await asyncio.to_thread(started.wait, 5)
        warmup.cancel()
        await asyncio.sleep(0)
        assert not warmup.done()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await warmup
    assert not files._gzip_pending


@pytest.mark.asyncio
async def test_optimization_stays_within_versioned_static_mount(site, tmp_path):
    app, files, asset = site
    outside = write_asset(tmp_path, "outside.js")
    asset.with_name("escape.js").symlink_to(outside)
    asset.with_name("small.js").write_bytes(b"short")
    asset.with_name("other.txt").write_bytes(SOURCE)

    @app.get("/personalized")
    async def personalized():
        return Response(SOURCE, headers={"Cache-Control": "private"})

    @app.get("/events")
    async def events():
        return StreamingResponse(iter([SOURCE[:100], SOURCE[100:]]), media_type="text/event-stream")

    async with offline_client(app) as client:
        for url in ("/static/js/missing.js?v=fixture", "/static/js/escape.js?v=fixture",
                    "/static/%2e%2e/outside.js?v=fixture"):
            response, _ = await wire(client, url)
            assert response.status_code == 404 and "immutable" not in response.headers.get("cache-control", "")
        assert (await client.post(URL)).status_code == 405
        for url in ("/static/js/app.js", "/static/js/app.js?v=", "/static/js/other.txt?v=fixture"):
            response, body = await wire(client, url)
            assert response.status_code == 200 and gzip.decompress(body) == SOURCE
        small, body = await wire(client, "/static/js/small.js?v=fixture")
        assert small.status_code == 200 and body == b"short"
        personalized_response, body = await wire(client, "/personalized?v=fixture")
        assert personalized_response.headers["cache-control"] == "private"
        assert gzip.decompress(body) == SOURCE
        events_response, body = await wire(client, "/events?v=fixture")
        assert "content-encoding" not in events_response.headers and body == SOURCE
    assert not files._gzip_cache and not files._gzip_pending
