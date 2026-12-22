"""Representation negotiation and bounded gzip reuse for public static files."""

import asyncio
import gzip
import hashlib
import io
import logging
import os
import stat
from collections import OrderedDict
from urllib.parse import parse_qs

from starlette._utils import get_route_path
from starlette.datastructures import Headers, MutableHeaders
from starlette.middleware.gzip import GZipMiddleware as StarletteGZipMiddleware
from starlette.responses import FileResponse, Response
from starlette.staticfiles import NotModifiedResponse, StaticFiles

MINIMUM_SIZE = 1024
COMPRESS_LEVEL = 9
_MAX_FILE_SIZE = 2 * 1024 * 1024
_MAX_ENTRIES = 48
_MAX_CACHE_BYTES = 4 * 1024 * 1024
_MAX_BUILDS = 2
_PREWARM_ASSETS = ("css/style.css", "js/chat.js", "js/app.js")
_IMMUTABLE = "public, max-age=31536000, immutable"
_ENCODING_HANDLED = "orchestra.static_encoding_handled"
_VARY = {"Vary": "Accept-Encoding"}
logger = logging.getLogger(__name__)


class GZipMiddleware(StarletteGZipMiddleware):
    """Retain Starlette gzip for responses outside the static negotiator."""

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not get_route_path(scope).startswith("/static/"):
            await super().__call__(scope, receive, send)
            return

        async def route(scope, receive, gzip_send):
            async def send_response(message):
                target = send if scope.get(_ENCODING_HANDLED) else gzip_send
                await target(message)

            await self.app(scope, receive, send_response)

        await StarletteGZipMiddleware(route, self.minimum_size, self.compresslevel)(scope, receive, send)


def _versioned(scope):
    return b"v" in parse_qs(scope.get("query_string", b""))


def _cacheable(path, stat_result):
    return (
        MINIMUM_SIZE <= stat_result.st_size <= _MAX_FILE_SIZE
        and os.path.splitext(path)[1] in (".js", ".css")
    )


def _snapshot(st):
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def _build_gzip(path, snapshot):
    try:
        # The file can be replaced between lookup and open, including by a
        # symlink or a FIFO. Validate the opened object before reading it.
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as file:
            st = os.fstat(file.fileno())
            if _snapshot(st) != snapshot:
                return None
            body = file.read(st.st_size + 1)
            if len(body) != st.st_size or _snapshot(os.fstat(file.fileno())) != snapshot:
                return None
    except OSError:
        return None

    buffer = io.BytesIO()
    with gzip.GzipFile(fileobj=buffer, mode="wb", compresslevel=COMPRESS_LEVEL, mtime=0) as encoded:
        encoded.write(body)
    body = buffer.getvalue()
    return body, f'"gzip-{hashlib.sha256(body).hexdigest()}"'


def _encoding(headers, *, ranged):
    weights = {}
    for value in headers.getlist("accept-encoding"):
        for member in value.split(","):
            coding, _, parameters = member.strip().lower().partition(";")
            quality = 1.0
            if parameters:
                name, _, argument = parameters.partition("=")
                try:
                    quality = float(argument) if name.strip() == "q" else 0
                except ValueError:
                    quality = 0
                if not 0 <= quality <= 1:
                    quality = 0
            coding = coding.strip()
            weights[coding] = min(quality, weights.get(coding, 1))

    identity = weights.get("identity", 0 if weights.get("*") == 0 else 1)
    gzip_quality = weights.get("gzip", weights.get("*", 0))
    if gzip_quality and not (ranged and identity) and gzip_quality >= weights.get("identity", 0):
        return "gzip"
    return "identity" if identity else None


class _IdentityFileResponse(FileResponse):
    async def __call__(self, scope, receive, send):
        if scope["method"] == "HEAD" and "range" in Headers(scope=scope):
            scope = {**scope, "headers": [(k, v) for k, v in scope["headers"] if k != b"range"]}

        async def send_response(message):
            if message["type"] == "http.response.start" and message["status"] in (400, 416):
                headers = MutableHeaders(scope=message)
                headers.update(_VARY)
                headers["Cache-Control"] = "no-cache"
            await send(message)

        await super().__call__(scope, receive, send_response)


class VersionedStatic(StaticFiles):
    """Serve versioned files and negotiate eligible JS/CSS representations."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._gzip_cache = OrderedDict()
        self._gzip_pending = {}

    def file_response(self, full_path, stat_result, scope, status_code=200):
        if status_code == 200 and _cacheable(full_path, stat_result) and _versioned(scope):
            # Select the representation before evaluating validators.
            return _IdentityFileResponse(full_path, stat_result=stat_result)
        return super().file_response(full_path, stat_result, scope, status_code)

    async def prewarm(self):
        """Warm the priority dashboard assets one at a time."""
        for asset in _PREWARM_ASSETS:
            try:
                path, st = await asyncio.to_thread(self.lookup_path, asset)
                if st is not None and stat.S_ISREG(st.st_mode) and _cacheable(path, st):
                    await self._encoded(path, _snapshot(st), warming=True)
            except Exception:
                logger.warning("Static gzip warmup failed for %s", asset, exc_info=True)

    async def get_response(self, path, scope):
        for _ in range(2):
            response = await super().get_response(path, scope)
            if not isinstance(response, _IdentityFileResponse):
                response.headers["Cache-Control"] = (
                    _IMMUTABLE if response.status_code == 200 and _versioned(scope) else "no-cache"
                )
                return response

            selected = await self._select_response(response, scope)
            if selected is not None:
                scope[_ENCODING_HANDLED] = True
                return selected

        # The file kept changing under the read. A new request can retry.
        scope[_ENCODING_HANDLED] = True
        return Response(status_code=503, headers={**_VARY, "Cache-Control": "no-cache"})

    async def _select_response(self, response, scope):
        request_headers = Headers(scope=scope)
        ranged = scope["method"] == "GET" and "range" in request_headers
        encoding = _encoding(request_headers, ranged=ranged)
        if encoding is None:
            return Response(status_code=406, headers={**_VARY, "Cache-Control": "no-cache"})

        snapshot = _snapshot(response.stat_result)
        response.headers.update(_VARY)
        response.headers["Cache-Control"] = _IMMUTABLE
        response.headers["ETag"] = '"' + "-".join(f"{part:x}" for part in snapshot) + '"'
        if encoding == "gzip":
            encoded = await self._encoded(response.path, snapshot)
            if encoded is None:
                return None
            body, etag = encoded
            headers = dict(response.headers)
            headers.update({
                "content-encoding": "gzip",
                "content-length": str(len(body)),
                "accept-ranges": "none",
                "etag": etag,
            })
            response = Response(b"" if scope["method"] == "HEAD" else body, headers=headers)

        if "if-none-match" in request_headers:
            tags = ",".join(request_headers.getlist("if-none-match"))
            matched = tags.strip() == "*" or response.headers["ETag"] in (
                tag.strip().removeprefix("W/") for tag in tags.split(",")
            )
        else:
            matched = self.is_not_modified(response.headers, request_headers)
        if matched:
            result = NotModifiedResponse(response.headers)
            result.headers["Last-Modified"] = response.headers["Last-Modified"]
            return result
        return response

    async def _encoded(self, path, snapshot, *, warming=False):
        key = path, snapshot
        while True:
            if key in self._gzip_cache:
                self._gzip_cache.move_to_end(key)
                return self._gzip_cache[key]
            if key in self._gzip_pending:
                return await asyncio.shield(self._gzip_pending[key])
            if len(self._gzip_pending) < _MAX_BUILDS:
                task = asyncio.create_task(self._cache_gzip(key, warming=warming))
                self._gzip_pending[key] = task
                try:
                    return await asyncio.shield(task)
                except asyncio.CancelledError:
                    if warming:
                        # The lifespan owns this build even when a request has joined it.
                        await asyncio.gather(task, return_exceptions=True)
                    raise
            await asyncio.wait(tuple(self._gzip_pending.values()), return_when=asyncio.FIRST_COMPLETED)

    async def _cache_gzip(self, key, *, warming):
        try:
            encoded = await asyncio.to_thread(_build_gzip, *key)
            if encoded is not None and len(encoded[0]) <= _MAX_CACHE_BYTES:
                self._gzip_cache[key] = encoded
                cache_bytes = sum(len(body) for body, _ in self._gzip_cache.values())
                while len(self._gzip_cache) > _MAX_ENTRIES or cache_bytes > _MAX_CACHE_BYTES:
                    _, (body, _) = self._gzip_cache.popitem(last=False)
                    cache_bytes -= len(body)
            return encoded
        except Exception:
            if not warming:
                raise
            logger.warning("Static gzip warmup failed for %s", key[0], exc_info=True)
            return None
        finally:
            del self._gzip_pending[key]
