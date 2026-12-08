#!/usr/bin/env python3
"""Generate/edit one image with Gemini Nano Banana 3 via the Developer API.

A generation can be billable on a paid project. There is no retry, model
fallback, relay fallback, or billing activation. --transparent requires real
alpha; --svg embeds the PNG in SVG (not vector tracing).
"""
from __future__ import annotations

import argparse
import base64
import binascii
import io
import json
import os
import re
import sys
from pathlib import Path

import httpx
from dotenv import dotenv_values
from PIL import Image, UnidentifiedImageError

MODEL = "models/gemini-nano-banana-3"
API_URL = f"https://generativelanguage.googleapis.com/v1beta/{MODEL}:generateContent"
DEFAULT_ENV_FILE = Path("/home/kesha/.config/seedon/gemini.env")
DEFAULT_PROXY = "http://127.0.0.1:18080"
SIZES = ("512", "1K", "2K", "4K")
ASPECTS = ("1:1", "1:4", "1:8", "2:3", "3:2", "3:4", "4:1", "4:3",
           "4:5", "5:4", "8:1", "9:16", "16:9", "21:9")
INPUT_MIME = {"PNG": "image/png", "JPEG": "image/jpeg", "WEBP": "image/webp"}
MAX_INLINE_BYTES = 20_000_000
TRANSPARENT_INSTRUCTION = (
    "Return a PNG with a genuine transparent alpha-channel background. "
    "Do not draw a checkerboard or fill the background with a solid color."
)


class GenerationError(Exception):
    """A user-facing failure, without credential or raw success-body disclosure."""


def load_config(env_file: Path, proxy_override: str | None) -> tuple[str, str]:
    values = dotenv_values(env_file, interpolate=False) if env_file.exists() else {}
    key = (os.environ.get("GEMINI_API_KEY") or values.get("GEMINI_API_KEY") or "").strip()
    if not key:
        raise GenerationError("GEMINI_API_KEY is missing (environment or --env-file)")
    proxy = (proxy_override or os.environ.get("GEMINI_PROXY_URL")
             or values.get("GEMINI_PROXY_URL") or DEFAULT_PROXY).strip()
    if not proxy:
        raise GenerationError("A proxy is required")
    return key, proxy


def build_payload(prompt: str, inputs: list[Path], *, transparent: bool,
                  size: str, aspect: str) -> dict:
    prompt = prompt.strip()
    if not prompt:
        raise GenerationError("Prompt must not be empty")
    if transparent:
        prompt += "\n\n" + TRANSPARENT_INSTRUCTION
    parts = [{"text": prompt}]
    total = 0
    for path in inputs:
        # Bound the inline request before loading arbitrarily large files.
        length = path.stat().st_size
        total += 4 * ((length + 2) // 3)
        if total >= MAX_INLINE_BYTES:
            raise GenerationError("Input images exceed the inline request size limit (20 MB)")
        data = path.read_bytes()
        try:
            with Image.open(io.BytesIO(data)) as image:
                mime = INPUT_MIME.get(image.format)
                if not mime:
                    raise GenerationError(f"Unsupported input image format: {path}")
                image.verify()
        except (UnidentifiedImageError, OSError, Image.DecompressionBombError):
            raise GenerationError(f"Invalid input image: {path}") from None
        parts.append({"inlineData": {"mimeType": mime,
                                    "data": base64.b64encode(data).decode("ascii")}})
    payload = {
        "contents": [{"parts": parts}],
        "generationConfig": {
            "responseModalities": ["IMAGE"],
            "imageConfig": {"imageSize": size, "aspectRatio": aspect},
        },
    }
    if len(json.dumps(payload).encode("utf-8")) >= MAX_INLINE_BYTES:
        raise GenerationError("Inline request exceeds 20 MB")
    return payload


def extract_image(response: dict) -> bytes:
    for candidate in response.get("candidates", []):
        for part in candidate.get("content", {}).get("parts", []):
            inline = part.get("inlineData")
            if part.get("thought") or not inline:
                continue
            if not inline.get("mimeType", "").startswith("image/"):
                continue
            try:
                return base64.b64decode(inline["data"], validate=True)
            except (KeyError, TypeError, ValueError, binascii.Error):
                raise GenerationError("Provider returned invalid image data") from None
    raise GenerationError("Provider returned no final image (possibly blocked or text-only)")


def request_image(payload: dict, *, key: str, proxy: str, timeout: float) -> bytes:
    try:
        # Always use the selected proxy, without ambient NO_PROXY/SSL overrides.
        # Put the key in a header, not the URL; never follow redirects.
        with httpx.Client(proxy=proxy, trust_env=False, follow_redirects=False,
                          timeout=timeout) as client:
            response = client.post(API_URL, headers={"x-goog-api-key": key}, json=payload)
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, ImportError) as exc:
        # Exception messages can include proxy userinfo. Print only the type.
        raise GenerationError(f"Gemini request failed: {type(exc).__name__}") from None
    if not response.is_success:
        detail = response.text.replace(key, "[REDACTED]").replace(proxy, "[REDACTED]")
        detail = re.sub(r"AIza[A-Za-z0-9_-]{35}", "[REDACTED]", detail)
        raise GenerationError(f"Gemini HTTP {response.status_code}: {detail[:12000]}")
    try:
        return extract_image(response.json())
    except (ValueError, TypeError, AttributeError):
        raise GenerationError("Provider returned malformed generation JSON") from None


def render_output(data: bytes, *, transparent: bool, svg: bool) -> bytes:
    try:
        with Image.open(io.BytesIO(data)) as image:
            image = image.convert("RGBA")
            if transparent:
                low, high = image.getchannel("A").getextrema()
                if low != 0 or high == 0:
                    raise GenerationError(
                        "Provider did not return a genuine transparent background; "
                        "no output written (no fake alpha or background removal)"
                    )
            width, height = image.size
            buffer = io.BytesIO()
            image.save(buffer, format="PNG")
    except (OSError, Image.DecompressionBombError):
        raise GenerationError("Provider returned an unreadable image") from None
    png = buffer.getvalue()
    if not svg:
        return png
    encoded = base64.b64encode(png).decode("ascii")
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}">'
        f'<image width="{width}" height="{height}" href="data:image/png;base64,{encoded}"/>'
        "</svg>\n"
    ).encode("utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("prompt", help="Generation or edit instruction")
    parser.add_argument("--input", type=Path, action="append", default=[],
                        help="Reference image (PNG/JPEG/WebP; repeat for multiple)")
    parser.add_argument("--transparent", action="store_true",
                        help="Request and verify real transparent alpha background")
    parser.add_argument("--size", type=str.upper, choices=SIZES, default="1K")
    parser.add_argument("--aspect", choices=ASPECTS, default="1:1")
    parser.add_argument("--svg", action="store_true",
                        help="Write SVG with embedded PNG, not vector geometry")
    parser.add_argument("-o", "--output", type=Path,
                        help="Destination (default nano-banana.png or nano-banana.svg)")
    parser.add_argument("--env-file", type=Path, default=DEFAULT_ENV_FILE)
    parser.add_argument("--proxy", help="Override GEMINI_PROXY_URL / default local proxy")
    parser.add_argument("--timeout", type=float, default=120.0)
    args = parser.parse_args(argv)
    suffix = ".svg" if args.svg else ".png"
    output = args.output or Path("nano-banana" + suffix)
    try:
        if not 0 < args.timeout < float("inf"):
            raise GenerationError("Timeout must be a positive finite number")
        if output.suffix.lower() != suffix:
            raise GenerationError(f"Output path must end with {suffix}")
        if output.exists() or output.is_symlink():
            raise GenerationError(f"Output already exists: {output}")
        if not output.parent.is_dir():
            raise GenerationError(f"Output directory does not exist: {output.parent}")
        payload = build_payload(args.prompt, args.input, transparent=args.transparent,
                                size=args.size, aspect=args.aspect)
        key, proxy = load_config(args.env_file, args.proxy)
        image = request_image(payload, key=key, proxy=proxy, timeout=args.timeout)
        data = render_output(image, transparent=args.transparent, svg=args.svg)
        # Exclusive create avoids silently overwriting another process's output.
        with output.open("xb") as file:
            file.write(data)
    except (GenerationError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    print(output)
    return 0


if __name__ == "__main__":
    sys.exit(main())
