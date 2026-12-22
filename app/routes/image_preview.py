"""Image responses for already authorized, resolved dashboard files."""

import asyncio
import hashlib
import logging
import os
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from email.utils import parsedate_to_datetime
from io import BytesIO
from pathlib import Path
from typing import BinaryIO, NamedTuple

from fastapi import Request, Response
from fastapi.responses import FileResponse

from app.errtext import err_text

logger = logging.getLogger(__name__)

IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".bmp", ".webp", ".gif", ".svg"}
_HD_EDGE = 2560
_MAX_INPUT_BYTES = 64 * 1024 * 1024  # Pillow's WebP reader buffers the entire input.
_MAX_DECODE_PIXELS = 40_000_000


def request_not_modified(request: Request, etag: str, mtime: float) -> bool:
    if_none_match = request.headers.get("if-none-match")
    if if_none_match is not None:
        return any(
            tag.strip() == "*" or tag.strip().removeprefix("W/") == etag
            for tag in if_none_match.split(",")
        )
    if_modified_since = request.headers.get("if-modified-since")
    if if_modified_since:
        try:
            return int(mtime) <= int(parsedate_to_datetime(if_modified_since).timestamp())
        except (TypeError, ValueError, OverflowError):
            pass
    return False


def _version(info: os.stat_result) -> tuple[int, ...]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


class _Preview(NamedTuple):
    body: bytes
    width: int
    height: int
    original_width: int
    original_height: int


def _render(stream: BinaryIO, size: int, edge: int) -> _Preview | None:
    from PIL import ExifTags, Image, ImageOps

    hd = edge == _HD_EDGE
    with Image.open(stream, formats=("JPEG", "PNG", "BMP", "WEBP")) as source:
        if getattr(source, "is_animated", False):
            return None
        original_width, original_height = source.size
        fits = max(source.size) <= edge
        # Small, lossless UI captures can be wide. Keep their exact pixels.
        area = source.width * source.height
        if hd and source.format == "PNG" and area <= 8_000_000:
            if size <= 768 * 1024 or (size <= 1536 * 1024 and size <= 0.35 * area):
                return None
        if hd and fits and (source.format == "WEBP" or size <= 512 * 1024):
            return None
        if source.info.get("icc_profile") and source.mode in {"CMYK", "L", "LA"}:
            # A CMYK or gray ICC profile cannot describe an RGB WebP.
            return None
        # Decode fewer JPEG coefficients. Resize before applying orientation so
        # a camera rotation never requires a second full-resolution raster.
        source.draft("RGB", (edge, edge))
        if source.width * source.height > _MAX_DECODE_PIXELS:
            return None
        image = source
        if image.mode in {"P", "LA"} or "transparency" in image.info:
            image = image.convert("RGBA")
        image.thumbnail((edge, edge), Image.Resampling.LANCZOS)
        # PNG may load EXIF after the pixel data. Read it after the decode limit
        # check and before exif_transpose removes the orientation tag.
        image.load()
        if image.getexif().get(ExifTags.Base.Orientation) in (5, 6, 7, 8):
            original_width, original_height = original_height, original_width
        ImageOps.exif_transpose(image, in_place=True)
        if image.mode not in {"RGB", "RGBA"}:
            image = image.convert("RGB")
        output = BytesIO()
        image.save(
            output, "WEBP", quality=92 if hd else 82, method=1 if hd else 4,
            icc_profile=source.info.get("icc_profile"),
        )
        if hd and output.tell() >= size:
            return None
        return _Preview(output.getvalue(), image.width, image.height, original_width, original_height)


class _SourceChanged(Exception):
    pass


class _PreviewFailed(Exception):
    pass


class _PreviewCache:
    """One encoder per cache serializes misses, including simultaneous requests for one file."""

    def __init__(self, name: str, entries: int, budget: int):
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix=name)
        self.entries = entries
        self.budget = budget
        self.used = 0
        self.items: OrderedDict[str, _Preview | None] = OrderedDict()

    def get(self, path: Path, info: os.stat_result, edge: int, etag: str) -> _Preview | None:
        # All cache operations run on the same worker. Never retain decoded pixels.
        version = _version(info)
        if path.resolve(strict=True) != path or _version(path.lstat()) != version:
            raise _SourceChanged
        if etag in self.items:
            self.items.move_to_end(etag)
            return self.items[etag]
        with path.open("rb") as stream:
            if _version(os.fstat(stream.fileno())) != version:
                raise _SourceChanged
            from PIL.Image import DecompressionBombError

            try:
                preview = _render(stream, info.st_size, edge)
            except (OSError, ValueError, SyntaxError, DecompressionBombError) as error:
                raise _PreviewFailed(err_text(error)) from error
            finally:
                if _version(os.fstat(stream.fileno())) != version or _version(path.lstat()) != version:
                    raise _SourceChanged
        self.items[etag] = preview
        if preview:
            self.used += len(preview.body)
        while len(self.items) > self.entries or self.used > self.budget:
            _, old = self.items.popitem(last=False)
            if old:
                self.used -= len(old.body)
        return preview


_cards = _PreviewCache("image-card", 256, 16 * 1024 * 1024)
_hd = _PreviewCache("image-hd", 16, 32 * 1024 * 1024)


async def image_response(request: Request, original: FileResponse, preview: int) -> Response:
    """Keep the original file's disposition and security headers for all variants."""
    path = Path(original.path)
    info = original.stat_result
    edge = max(64, min(preview, _HD_EDGE)) if preview > 0 else 0
    if path.suffix.lower() in {".gif", ".svg"} or info.st_size > _MAX_INPUT_BYTES:
        edge = 0
    # Refresh browser-cached HD previews so they receive the original dimensions.
    variant = "webp-v3" if edge == _HD_EDGE else "webp-v2"
    key = repr((path, _version(info), edge, variant)).encode()
    etag = '"' + hashlib.sha256(key).hexdigest()[:32] + '"'
    headers = {
        "Cache-Control": "no-cache",
        "ETag": etag,
        "Last-Modified": original.headers["last-modified"],
        "X-Content-Type-Options": "nosniff",
    }
    for header in ("content-disposition", "content-security-policy"):
        if header in original.headers:
            headers[header] = original.headers[header]
    # HTTP dates cannot distinguish two rewrites in the same second. Require
    # the precise validator for HD, even when the response is a pass-through.
    if preview < _HD_EDGE or "if-none-match" in request.headers:
        if request_not_modified(request, etag, info.st_mtime):
            return Response(status_code=304, headers=headers)
    if edge:
        cache = _hd if edge == _HD_EDGE else _cards
        try:
            rendered = await asyncio.get_running_loop().run_in_executor(
                cache.executor, cache.get, path, info, edge, etag,
            )
        except (_SourceChanged, OSError, RuntimeError):
            # A retry must go through the route's path authorization again.
            return Response(status_code=409, headers={"Cache-Control": "no-store"})
        except _PreviewFailed as error:
            logger.warning("image preview failed for %s: %s", path, error)
            original.headers["Cache-Control"] = "no-store"
            original.headers["X-Content-Type-Options"] = "nosniff"
            return original
        else:
            if rendered:
                headers["X-Preview-Width"] = str(rendered.width)
                headers["X-Preview-Height"] = str(rendered.height)
                headers["X-Original-Width"] = str(rendered.original_width)
                headers["X-Original-Height"] = str(rendered.original_height)
                downscaled = rendered.width < rendered.original_width or rendered.height < rendered.original_height
                headers["X-Preview-Downscaled"] = "1" if downscaled else "0"
                return Response(rendered.body, media_type="image/webp", headers=headers)
    original.headers.update(headers)
    return original
