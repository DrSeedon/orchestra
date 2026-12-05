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


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("pairs", nargs="+", help="Pairs of input.html output.png")
    ap.add_argument("--width", type=int, default=1080)
    ap.add_argument("--height", type=int, default=900)
    ap.add_argument("--scale", type=int, default=2)
    ap.add_argument("--fixed-height", action="store_true", help="Disable full_page auto-height")
    args = ap.parse_args()
    if len(args.pairs) % 2 != 0:
        print("ERROR: provide pairs of <input.html> <output.png>", file=sys.stderr)
        return 2

    os.environ["TMPDIR"] = "/tmp"
    from playwright.sync_api import sync_playwright

    items = [
        (pathlib.Path(args.pairs[i]), pathlib.Path(args.pairs[i + 1]))
        for i in range(0, len(args.pairs), 2)
    ]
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
