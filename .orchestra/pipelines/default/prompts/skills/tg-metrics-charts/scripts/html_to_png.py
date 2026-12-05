#!/usr/bin/env python3
"""Render self-contained HTML+SVG analytics cards to crisp 2x Retina PNGs for Telegram.
Uses Playwright (single headless Chromium instance, full_page=True auto-height, zero orphan processes).
Usage:
  html_to_png.py in1.html out1.png [in2.html out2.png ...] [--width 1080] [--scale 2]
"""
import argparse
import os
import pathlib
import sys


def _validate_args(args) -> list[tuple[pathlib.Path, pathlib.Path]]:
    if args.width <= 0 or args.height <= 0 or args.scale <= 0:
        raise ValueError("width, height, and scale must be positive integers")
    if len(args.pairs) % 2 != 0:
        raise ValueError("provide pairs of <input.html> <output.png>")
    items: list[tuple[pathlib.Path, pathlib.Path]] = []
    for i in range(0, len(args.pairs), 2):
        html_p = pathlib.Path(args.pairs[i])
        png_p = pathlib.Path(args.pairs[i + 1])
        if not html_p.exists() or not html_p.is_file():
            raise ValueError(f"input must be an existing regular HTML file: {html_p}")
        if html_p.suffix.lower() not in (".html", ".htm"):
            raise ValueError(f"input must have .html or .htm extension: {html_p}")
        if png_p.suffix.lower() != ".png":
            raise ValueError(f"output must have .png extension: {png_p}")
        if png_p.exists() and png_p.is_dir():
            raise ValueError(f"output path is a directory: {png_p}")
        items.append((html_p, png_p))
    return items


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("pairs", nargs="+", help="Pairs of input.html output.png")
    ap.add_argument("--width", type=int, default=1080)
    ap.add_argument("--height", type=int, default=900)
    ap.add_argument("--scale", type=int, default=2)
    ap.add_argument("--fixed-height", action="store_true", help="Disable full_page auto-height")
    args = ap.parse_args()
    try:
        items = _validate_args(args)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    os.environ["TMPDIR"] = "/tmp"
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"],
        )
        try:
            ctx = browser.new_context(
                viewport={"width": args.width, "height": args.height},
                device_scale_factor=args.scale,
            )
            page = ctx.new_page()
            page.route(
                "**/*",
                lambda route: route.continue_()
                if route.request.url.startswith(("file://", "data:"))
                else route.abort(),
            )
            for html_p, png_p in items:
                png_p.parent.mkdir(parents=True, exist_ok=True)
                page.goto(html_p.resolve().as_uri(), wait_until="load", timeout=15000)
                page.screenshot(path=str(png_p.resolve()), full_page=not args.fixed_height)
                print(f"OK {png_p} ({png_p.stat().st_size:,} bytes)")
            ctx.close()
        finally:
            browser.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
