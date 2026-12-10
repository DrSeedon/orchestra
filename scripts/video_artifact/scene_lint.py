#!/usr/bin/env python3
"""Fast single-pass pre-render linter and contact-sheet generator for HTML video scenes.

Usage:
    uv run --frozen python scripts/video_artifact/scene_lint.py scene.html \
        [--engine elevenlabs|tera|vosk|kokoro] \
        [--lang ru|en] \
        [--theme paper|dark] \
        [--format landscape|vertical] \
        [--contact-sheet PATH] \
        [--out DIR] \
        [--json] \
        [--strict-warnings]
"""
from __future__ import annotations

import argparse
import io
import json
import sys
import time
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont
from playwright.sync_api import sync_playwright

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import make  # noqa: E402

SYNTHETIC_VOICE_JS = """
window.voice = steps => {
  if (!Array.isArray(steps)) return;
  steps.forEach(s => {
    const hold = s.hold != null ? Number(s.hold) : 0;
    s.d = Math.max(2.5, Number.isFinite(hold) && hold > 0 ? hold : 0);
    s.x = s.sub ?? String(s.say || "").replace(/\\+/g, "");
  });
  window.__VOICE_APPLIED = true;
};
"""

INSPECT_STEP_JS = r"""(format) => {
  const vw = window.innerWidth;
  const vh = window.innerHeight;
  const svg = document.getElementById('stage') || document.querySelector('svg');

  const isHiddenByAncestors = (node, stopAt) => {
    let cur = node;
    let effOpacity = 1;
    while (cur && cur !== stopAt && cur.nodeType === 1) {
      const tag = (cur.tagName || '').toLowerCase();
      if (tag === 'defs' || tag === 'mask' || tag === 'clippath' || tag === 'pattern' ||
          tag === 'filter' || tag === 'marker' || tag === 'symbol' || tag === 'title' || tag === 'desc') {
        return {hidden: true, opacity: 0};
      }
      const cs = getComputedStyle(cur);
      if (cs.display === 'none' || cs.visibility === 'hidden') {
        return {hidden: true, opacity: 0};
      }
      const op = parseFloat(cs.opacity);
      if (Number.isFinite(op)) effOpacity *= op;
      cur = cur.parentElement;
    }
    return {hidden: effOpacity <= 0.05, opacity: effOpacity};
  };

  const intersectRect = (a, b) => {
    const x1 = Math.max(a.minX, b.minX);
    const y1 = Math.max(a.minY, b.minY);
    const x2 = Math.min(a.maxX, b.maxX);
    const y2 = Math.min(a.maxY, b.maxY);
    if (x2 <= x1 || y2 <= y1) return null;
    return {minX: x1, minY: y1, maxX: x2, maxY: y2};
  };

  const transformBBox = (bbox, matrix) => {
    const pts = [
      [bbox.x, bbox.y],
      [bbox.x + bbox.width, bbox.y],
      [bbox.x, bbox.y + bbox.height],
      [bbox.x + bbox.width, bbox.y + bbox.height],
    ];
    let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
    for (const [px, py] of pts) {
      const tx = matrix.a * px + matrix.c * py + matrix.e;
      const ty = matrix.b * px + matrix.d * py + matrix.f;
      if (tx < minX) minX = tx;
      if (ty < minY) minY = ty;
      if (tx > maxX) maxX = tx;
      if (ty > maxY) maxY = ty;
    }
    return {minX, minY, maxX, maxY};
  };

  const clipSvgBoxByAncestors = (el, box, svgEl, invSvgCtm) => {
    let cur = el;
    let clipped = box;
    while (cur && cur !== svgEl && cur.nodeType === 1 && clipped) {
      if (cur._paper && cur._paper.box) {
        const pb = cur._paper.box;
        clipped = intersectRect(clipped, {
          minX: pb.x, minY: pb.y, maxX: pb.x + pb.w, maxY: pb.y + pb.h,
        });
      }
      const cpAttr = cur.getAttribute('clip-path') || '';
      const match = cpAttr.match(/url\(#([^)]+)\)/);
      if (match && svgEl) {
        const cpEl = svgEl.querySelector(`#${CSS.escape(match[1])}`);
        if (cpEl) {
          const rect = cpEl.querySelector('rect');
          if (rect) {
            const rctm = rect.getScreenCTM();
            const rbb = rect.getBBox();
            if (rctm && rbb) {
              const cbox = transformBBox(rbb, invSvgCtm.multiply(rctm));
              clipped = intersectRect(clipped, cbox);
            }
          }
        }
      }
      cur = cur.parentElement;
    }
    return clipped;
  };

  // ── 1. Caption inspection ──
  const capReport = {
    present: false,
    text: '',
    lines: 0,
    multiline: false,
    overflow: false,
    safeAreaViolation: null,
    details: '',
  };
  const capContainer = document.querySelector('.cap');
  if (capContainer) {
    const capStyle = getComputedStyle(capContainer);
    if (capStyle.display !== 'none' && capStyle.visibility !== 'hidden' && parseFloat(capStyle.opacity) > 0.05) {
      let target = null;
      const capA = document.getElementById('capA');
      const capX = document.getElementById('capX');
      if (capX && capA && getComputedStyle(capA).display !== 'none' && parseFloat(getComputedStyle(capA).opacity) > 0.1) {
        target = capX;
      } else {
        target = capContainer;
      }
      const text = (target.textContent || '').trim();
      if (text.length > 0) {
        capReport.present = true;
        capReport.text = text;
        const range = document.createRange();
        range.selectNodeContents(target);
        const rawRects = [...range.getClientRects()].filter(r => r.width > 0.5 && r.height > 0.5);
        const lineTops = [];
        for (const r of rawRects) {
          if (!lineTops.some(top => Math.abs(top - r.top) < Math.max(4, r.height * 0.45))) {
            lineTops.push(r.top);
          }
        }
        const rangeBox = range.getBoundingClientRect();
        const tStyle = getComputedStyle(target);
        const cStyle = getComputedStyle(capContainer);
        let lh = parseFloat(tStyle.lineHeight);
        if (!Number.isFinite(lh)) {
          lh = parseFloat(cStyle.lineHeight);
        }
        if (!Number.isFinite(lh)) {
          const fs = parseFloat(tStyle.fontSize) || parseFloat(cStyle.fontSize) || 27;
          lh = fs * 1.25;
        }
        const byRangeLines = lineTops.length;
        const measureEl = (target === capX && capA) ? capA : target;
        const heightLines = lh > 0 ? Math.round(rangeBox.height / lh) : 1;
        const lines = Math.max(byRangeLines, heightLines);
        capReport.lines = lines;

        if (format === 'landscape') {
          if (byRangeLines >= 2 || (lh > 0 && measureEl.scrollHeight > lh * 1.45 && rangeBox.height > lh * 1.45)) {
            capReport.multiline = true;
            capReport.details = `caption wrapped to ${lines} lines (height ${rangeBox.height.toFixed(1)}px, lineHeight ${lh.toFixed(1)}px)`;
          }
        } else if (lines > 4) {
          capReport.multiline = true;
          capReport.details = `vertical caption wrapped to ${lines} lines (max 4)`;
        }

        const horizScrollOverflow = capContainer.scrollWidth > capContainer.clientWidth + 2 ||
          (capA && capA.scrollWidth > capA.clientWidth + 2);
        const outOfViewport = rangeBox.width > 0 && (rangeBox.left < -2 || rangeBox.right > vw + 2);
        if (horizScrollOverflow || outOfViewport) {
          capReport.overflow = true;
          capReport.details = (capReport.details ? capReport.details + '; ' : '') +
            `horizontal overflow (scrollWidth=${capContainer.scrollWidth}, clientWidth=${capContainer.clientWidth}, x=${rangeBox.left.toFixed(0)}..${rangeBox.right.toFixed(0)}, vw=${vw})`;
        }

        if (format === 'vertical' && rangeBox.width > 0) {
          const k = 1.5;
          const left = rangeBox.left * k, right = rangeBox.right * k;
          const top = rangeBox.top * k, bottom = rangeBox.bottom * k;
          if (left < 119 || right > 961 || top < 249 || bottom > 1581) {
            capReport.safeAreaViolation = `x ${left.toFixed(0)}..${right.toFixed(0)}, y ${top.toFixed(0)}..${bottom.toFixed(0)} outside 120..960 x 250..1580`;
          }
        }
      }
    }
  }

  // ── 2. SVG geometry checks & snapshot ──
  const viewboxOverflows = [];
  const textCollisions = [];
  const textRectOverflows = [];
  const snapshotItems = [];

  if (svg) {
    let vx = 0, vy = 0, vwidth = 0, vheight = 0;
    const vbAttr = svg.getAttribute('viewBox');
    if (vbAttr) {
      const parts = vbAttr.trim().split(/[\s,]+/).map(Number);
      if (parts.length === 4 && parts.every(Number.isFinite)) {
        [vx, vy, vwidth, vheight] = parts;
      }
    } else if (svg.viewBox && svg.viewBox.baseVal) {
      vx = svg.viewBox.baseVal.x;
      vy = svg.viewBox.baseVal.y;
      vwidth = svg.viewBox.baseVal.width;
      vheight = svg.viewBox.baseVal.height;
    }

    const svgCtm = svg.getScreenCTM();
    const invSvgCtm = svgCtm ? svgCtm.inverse() : null;
    const tolVb = 2.0;

    const visibleTexts = [];
    const selector = 'rect, circle, ellipse, line, polyline, polygon, path, text, image, use';
    for (const node of svg.querySelectorAll(selector)) {
      const tag = node.tagName.toLowerCase();
      const vis = isHiddenByAncestors(node, svg);
      if (vis.hidden) continue;

      const cs = getComputedStyle(node);
      if (tag === 'text') {
        const fillOp = parseFloat(cs.fillOpacity);
        const effTextOp = vis.opacity * (Number.isFinite(fillOp) ? fillOp : 1);
        if (effTextOp <= 0.05) continue;
      } else if (tag !== 'image' && tag !== 'use') {
        const fillNone = cs.fill === 'none' || cs.fill === 'rgba(0, 0, 0, 0)' || parseFloat(cs.fillOpacity) === 0;
        const strokeNone = cs.stroke === 'none' || cs.stroke === 'rgba(0, 0, 0, 0)' ||
          parseFloat(cs.strokeWidth) === 0 || parseFloat(cs.strokeOpacity) === 0;
        if (fillNone && strokeNone) continue;
      }

      // Skip Paper.picture's full-bleed masked grain/vignette overlays
      const filterAttr = node.getAttribute('filter') || '';
      const fillAttr = node.getAttribute('fill') || '';
      if (filterAttr.includes('paper-grain') || fillAttr.includes('paper-vignette')) continue;

      let bb = null;
      try { bb = node.getBBox(); } catch (_) { continue; }
      if (!bb || (!Number.isFinite(bb.width) && !Number.isFinite(bb.height))) continue;
      if (bb.width <= 0 && bb.height <= 0) continue;

      const sr = node.getBoundingClientRect();
      if (sr.width <= 0.1 && sr.height <= 0.1) continue;

      const textSnippet = tag === 'text' ? (node.textContent || '').trim().slice(0, 48) : '';

      // Record deterministic snapshot item
      snapshotItems.push({
        tag,
        id: node.id || '',
        text: textSnippet,
        opacity: Number(vis.opacity.toFixed(2)),
        x: Number(sr.left.toFixed(2)),
        y: Number(sr.top.toFixed(2)),
        w: Number(sr.width.toFixed(2)),
        h: Number(sr.height.toFixed(2)),
      });

      // ViewBox overflow check
      if (invSvgCtm && vwidth > 0 && vheight > 0) {
        const elCtm = node.getScreenCTM();
        if (elCtm) {
          const localToSvg = invSvgCtm.multiply(elCtm);
          let box = transformBBox(bb, localToSvg);
          box = clipSvgBoxByAncestors(node, box, svg, invSvgCtm);
          if (box && (box.maxX - box.minX > 0.1 || box.maxY - box.minY > 0.1)) {
            if (box.minX < vx - tolVb || box.minY < vy - tolVb ||
                box.maxX > vx + vwidth + tolVb || box.maxY > vy + vheight + tolVb) {
              viewboxOverflows.push({
                tag,
                id: node.id || null,
                text: textSnippet || null,
                bbox: [
                  Number(box.minX.toFixed(1)),
                  Number(box.minY.toFixed(1)),
                  Number(box.maxX.toFixed(1)),
                  Number(box.maxY.toFixed(1)),
                ],
                viewBox: [vx, vy, vwidth, vheight],
              });
            }
          }
        }
      }

      // Collect visible text elements for collision & backing-rect checks
      if (tag === 'text' && textSnippet.length > 0) {
        const fillOp = parseFloat(cs.fillOpacity);
        const effTextOp = vis.opacity * (Number.isFinite(fillOp) ? fillOp : 1);
        if (effTextOp > 0.15 && sr.width > 0.5 && sr.height > 0.5) {
          // Verify text is not clipped out by ancestor clipPath
          let clippedOut = false;
          if (invSvgCtm) {
            const elCtm = node.getScreenCTM();
            if (elCtm) {
              const box = clipSvgBoxByAncestors(node, transformBBox(bb, invSvgCtm.multiply(elCtm)), svg, invSvgCtm);
              if (!box || (box.maxX - box.minX) < 0.5 || (box.maxY - box.minY) < 0.5) {
                clippedOut = true;
              }
            }
          }
          if (!clippedOut) {
            visibleTexts.push({node, text: textSnippet, rect: sr, id: node.id || null});
          }
        }
      }
    }

    // ── 3. Visible text-vs-text collision check ──
    for (let i = 0; i < visibleTexts.length; i++) {
      const a = visibleTexts[i];
      for (let j = i + 1; j < visibleTexts.length; j++) {
        const b = visibleTexts[j];
        const ix1 = Math.max(a.rect.left + 1, b.rect.left + 1);
        const ix2 = Math.min(a.rect.right - 1, b.rect.right - 1);
        const iy1 = Math.max(a.rect.top + 1, b.rect.top + 1);
        const iy2 = Math.min(a.rect.bottom - 1, b.rect.bottom - 1);
        if (ix2 > ix1 && iy2 > iy1) {
          const ow = ix2 - ix1;
          const oh = iy2 - iy1;
          textCollisions.push({
            a: a.text,
            b: b.text,
            aId: a.id,
            bId: b.id,
            overlapW: Number(ow.toFixed(1)),
            overlapH: Number(oh.toFixed(1)),
            area: Number((ow * oh).toFixed(1)),
          });
        }
      }
    }

    // ── 4. Text-overflowing-backing-<rect> check ──
    const tolRect = 2.0;
    for (const item of visibleTexts) {
      const parent = item.node.parentElement;
      if (!parent || parent.tagName.toLowerCase() !== 'g') continue;

      const directRects = [...parent.children].filter(ch => {
        if (ch.tagName.toLowerCase() !== 'rect') return false;
        if (ch.getAttribute('data-pk-decor') === '1') return false;
        const vis = isHiddenByAncestors(ch, svg);
        if (vis.hidden) return false;
        const rr = ch.getBoundingClientRect();
        return rr.width > 1 && rr.height > 1;
      });
      if (!directRects.length) continue;

      const tr = item.rect;
      const tcx = (tr.left + tr.right) / 2;
      const tcy = (tr.top + tr.bottom) / 2;
      const allChildren = [...parent.children];
      const textIdx = allChildren.indexOf(item.node);

      let backing = directRects.find(r => r.getAttribute('data-pk-role') === 'bg') || null;
      if (!backing) {
        const candidates = directRects.filter(r => {
          if (directRects.length > 1 && allChildren.indexOf(r) > textIdx) return false;
          const rr = r.getBoundingClientRect();
          const vOverlap = Math.min(tr.bottom, rr.bottom) - Math.max(tr.top, rr.top);
          const hOverlap = Math.min(tr.right, rr.right) - Math.max(tr.left, rr.left);
          const centerInside = tcx >= rr.left && tcx <= rr.right && tcy >= rr.top && tcy <= rr.bottom;
          return centerInside || (vOverlap > tr.height * 0.25 && hOverlap > 0);
        });
        if (candidates.length === 1) {
          backing = candidates[0];
        } else if (candidates.length > 1) {
          // Pick candidate enclosing center, else largest intersection
          backing = candidates.find(r => {
            const rr = r.getBoundingClientRect();
            return tcx >= rr.left && tcx <= rr.right && tcy >= rr.top && tcy <= rr.bottom;
          }) || candidates[0];
        }
      }

      if (!backing) continue;
      const rr = backing.getBoundingClientRect();
      const overL = rr.left - tr.left;
      const overR = tr.right - rr.right;
      const overT = rr.top - tr.top;
      const overB = tr.bottom - rr.bottom;
      const maxOver = Math.max(overL, overR, overT, overB);
      if (maxOver > tolRect) {
        textRectOverflows.push({
          text: item.text,
          textId: item.id,
          rectId: backing.id || null,
          overshootLeft: Number(Math.max(0, overL).toFixed(1)),
          overshootRight: Number(Math.max(0, overR).toFixed(1)),
          overshootTop: Number(Math.max(0, overT).toFixed(1)),
          overshootBottom: Number(Math.max(0, overB).toFixed(1)),
          maxOvershoot: Number(maxOver.toFixed(1)),
        });
      }
    }
  }

  return {
    caption: capReport,
    viewboxOverflows,
    textCollisions,
    textRectOverflows,
    snapshot: {
      caption: capReport.text,
      items: snapshotItems,
    },
  };
}"""


def _compare_snapshots(forward: dict[str, Any], reseek: dict[str, Any], tol: float = 0.5) -> list[str]:
    diffs: list[str] = []
    if forward.get("caption") != reseek.get("caption"):
        diffs.append(f"caption mismatch: {forward.get('caption')!r} vs {reseek.get('caption')!r}")
    f_items = forward.get("items", [])
    r_items = reseek.get("items", [])
    if len(f_items) != len(r_items):
        diffs.append(f"visible SVG element count mismatch: {len(f_items)} vs {len(r_items)}")
        return diffs
    for idx, (a, b) in enumerate(zip(f_items, r_items)):
        if a["tag"] != b["tag"] or a["id"] != b["id"]:
            diffs.append(f"element[{idx}] changed identity: {a['tag']}#{a['id']} vs {b['tag']}#{b['id']}")
            break
        if a["text"] != b["text"]:
            diffs.append(f"element[{idx}] ({a['tag']}#{a['id']}) text changed: {a['text']!r} vs {b['text']!r}")
            break
        if abs(a["opacity"] - b["opacity"]) > 0.02:
            diffs.append(f"element[{idx}] ({a['tag']}#{a['id']}) opacity changed: {a['opacity']} vs {b['opacity']}")
            break
        for axis in ("x", "y", "w", "h"):
            if abs(a[axis] - b[axis]) > tol:
                diffs.append(
                    f"element[{idx}] ({a['tag']}#{a['id']}) {axis} drifted: {a[axis]} vs {b[axis]} (> {tol}px)"
                )
                break
        if diffs:
            break
    return diffs


def _load_badge_font(size: int = 16) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = [
        HERE / "fonts" / "manrope-cyrillic.woff2",
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
        Path("/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf"),
    ]
    for path in candidates:
        if path.suffix == ".ttf" and path.is_file():
            try:
                return ImageFont.truetype(str(path), size=size)
            except OSError:
                continue
    return ImageFont.load_default()


def build_contact_sheet(
    shots: list[tuple[int, bytes, bool]],
    out_path: Path,
    fmt: str = "landscape",
) -> Path:
    """Stitch step screenshots into a labeled grid PNG with red borders on failed steps."""
    thumb_w, thumb_h = (320, 180) if fmt == "landscape" else (240, 426)
    cols = min(4, max(1, len(shots)))
    rows = max(1, (len(shots) + cols - 1) // cols)
    pad = 12
    canvas_w = cols * thumb_w + (cols + 1) * pad
    canvas_h = rows * thumb_h + (rows + 1) * pad
    sheet = Image.new("RGB", (canvas_w, canvas_h), (233, 236, 241))
    draw = ImageDraw.Draw(sheet)
    font = _load_badge_font(15)

    for idx, (step_no, png_bytes, has_error) in enumerate(shots):
        r, c = divmod(idx, cols)
        x0 = pad + c * (thumb_w + pad)
        y0 = pad + r * (thumb_h + pad)
        with Image.open(io.BytesIO(png_bytes)) as img:
            tile = img.convert("RGB").resize((thumb_w, thumb_h), Image.Resampling.LANCZOS)
        sheet.paste(tile, (x0, y0))

        border_color = (220, 38, 38) if has_error else (180, 186, 196)
        border_w = 4 if has_error else 1
        draw.rectangle([x0, y0, x0 + thumb_w - 1, y0 + thumb_h - 1], outline=border_color, width=border_w)

        label = f"S{step_no}" + (" ERR" if has_error else "")
        badge_bg = (220, 38, 38) if has_error else (22, 23, 27)
        bbox = draw.textbbox((0, 0), label, font=font)
        tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
        bx0, by0 = x0 + 6, y0 + 6
        draw.rectangle([bx0, by0, bx0 + tw + 12, by0 + th + 8], fill=badge_bg)
        draw.text((bx0 + 6, by0 + 4), label, fill=(255, 255, 255), font=font)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(out_path, format="PNG")
    return out_path


def _resolve_contact_sheet_path(scene: Path, contact_sheet: Path | None, out: Path | None) -> Path:
    if contact_sheet is not None:
        return contact_sheet
    if out is not None:
        return out / f"{scene.stem}-lint-contact.png"
    return scene.parent / f"{scene.stem}-lint-contact.png"


def lint_scene(
    scene: Path,
    *,
    engine: str = "elevenlabs",
    lang: str = "ru",
    theme: str = "paper",
    fmt: str = "landscape",
    contact_sheet: Path | None = None,
    out: Path | None = None,
    strict_warnings: bool = False,
) -> dict[str, Any]:
    started = time.monotonic()
    scene = scene.resolve()
    if not scene.is_file():
        raise FileNotFoundError(f"scene not found: {scene}")

    sheet_path = _resolve_contact_sheet_path(scene, contact_sheet, out)
    js_errors: list[str] = []
    speech_errors: list[str] = []
    support_errors: list[str] = []
    determinism_errors: list[str] = []
    global_warnings: list[dict[str, Any]] = []
    step_reports: list[dict[str, Any]] = []
    shots: list[tuple[int, bytes, bool]] = []
    determinism_ok = True

    if make.OLD_PLAYER_GHOST in scene.read_text(errors="replace"):
        global_warnings.append({
            "kind": "old_player",
            "message": f"{scene.name} uses pre-V-922 player ghost code",
        })

    make.ensure_playwright_browsers_path()
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        try:
            page = browser.new_page(viewport=make.FRAMES[fmt], device_scale_factor=1)
            page.on("pageerror", lambda e: js_errors.append(str(e)))
            page.on("console", lambda m: m.type == "error" and js_errors.append(m.text))
            page.add_init_script(f"window.__PAPER_SCENES = {json.dumps(make.paper_scenes(), ensure_ascii=False)};")
            page.add_init_script((HERE / "paper.js").read_text())
            paper_kit = HERE / "paper-kit.js"
            if paper_kit.is_file():
                page.add_init_script(paper_kit.read_text())
            page.add_init_script(SYNTHETIC_VOICE_JS)

            page.goto(scene.as_uri())
            page.add_style_tag(
                content=make.font_css()
                + "\n"
                + (HERE / make.THEMES[theme]).read_text()
                + "\n"
                + (HERE / "video-vertical.css").read_text()
            )
            page.evaluate(
                "([t, f]) => { document.documentElement.dataset.theme = t; document.documentElement.dataset.format = f; }",
                [theme, fmt],
            )
            page.evaluate("document.fonts.ready")

            # Extract STEPS + check player presence (TDZ-safe if scene script threw mid-execution)
            meta = page.evaluate("""() => {
                let stepsRef = null;
                let hasSteps = false;
                try {
                    if (typeof STEPS !== 'undefined' && Array.isArray(STEPS)) {
                        hasSteps = true;
                        stepsRef = STEPS;
                    }
                } catch (_) {}
                let pRef = null;
                let hasP = false;
                try {
                    if (typeof P !== 'undefined' && P !== null) {
                        hasP = true;
                        pRef = P;
                    }
                } catch (_) {}
                return {
                    hasSteps,
                    steps: stepsRef
                        ? stepsRef.map(s => ({t: s.t || '', say: s.say || '', sub: s.sub ?? null,
                                              hold: s.hold ?? null, d: Number(s.d) || 0, events: s.events || []}))
                        : [],
                    voiceApplied: window.__VOICE_APPLIED === true,
                    hasP,
                    hasSeek: hasP && typeof pRef.seek === 'function',
                    T: (hasP && typeof pRef.T === 'number') ? pRef.T : null,
                    S: (hasP && Array.isArray(pRef.S)) ? pRef.S : null,
                };
            }""")

            steps: list[dict[str, Any]] = meta["steps"]
            if not meta["hasSteps"] or not steps:
                speech_errors.append("STEPS array is missing or empty")
            if not meta["hasP"] or not meta["hasSeek"] or not (meta["T"] and meta["T"] > 0):
                js_errors.append("window.P must expose seek(t) and T > 0")
            if meta["hasSteps"] and steps and not meta["voiceApplied"]:
                global_warnings.append({
                    "kind": "voice_not_applied",
                    "message": "window.voice?.(STEPS) was not called after STEPS",
                })

            # Static speech & step checks via make.py
            if steps:
                for check_engine in (None, engine):
                    try:
                        make.check_steps(steps, lang, engine=check_engine)
                    except SystemExit as exc:
                        msg = str(exc)
                        if msg not in speech_errors:
                            speech_errors.append(msg)

            # Paper support check (supportIssues / checkSupport)
            support_issues = page.evaluate("""() => {
                if (!window.Paper) return [];
                if (typeof Paper.checkSupport === 'function') return Paper.checkSupport() || [];
                if (typeof Paper.supportIssues === 'function') return Paper.supportIssues() || [];
                return [];
            }""")
            for issue in support_issues:
                support_errors.append(str(issue))

            # Forward step pass
            can_seek = meta["hasP"] and meta["hasSeek"] and bool(meta["T"] and meta["T"] > 0)
            starts = meta["S"] if meta["S"] and len(meta["S"]) == len(steps) else None
            if starts is None:
                starts = []
                acc = 0.0
                for s in steps:
                    starts.append(acc)
                    acc += float(s.get("d") or 2.5)

            forward_snapshots: dict[int, dict[str, Any]] = {}
            step_times: list[float] = []

            for idx, step in enumerate(steps):
                d = float(step.get("d") or 2.5)
                t_end = max(0.0, starts[idx] + max(0.0, d - 0.05))
                if meta["T"] is not None:
                    t_end = min(t_end, float(meta["T"]))
                step_times.append(t_end)

                step_errors: list[dict[str, Any]] = []
                step_warnings: list[dict[str, Any]] = []

                # Numeral-run warning check
                run_count = make.repeated_numeral_run(step.get("say", ""))
                if run_count >= 3:
                    step_warnings.append({
                        "kind": "numeral_run",
                        "count": run_count,
                        "message": f"step {idx + 1}: {run_count} consecutive numerals in say",
                    })

                if can_seek:
                    page.evaluate(make.SEEK_JS, t_end)
                    inspected = page.evaluate(INSPECT_STEP_JS, fmt)
                    forward_snapshots[idx] = inspected["snapshot"]

                    cap = inspected["caption"]
                    if cap.get("multiline"):
                        step_errors.append({
                            "kind": "caption_multiline",
                            "lines": cap["lines"],
                            "text": cap["text"],
                            "message": f"step {idx + 1}: {cap['details']}",
                        })
                    if cap.get("overflow"):
                        step_errors.append({
                            "kind": "caption_overflow",
                            "text": cap["text"],
                            "message": f"step {idx + 1}: {cap['details']}",
                        })
                    if cap.get("safeAreaViolation"):
                        step_errors.append({
                            "kind": "safe_area_overflow",
                            "text": cap["text"],
                            "message": f"step {idx + 1}: vertical caption outside safe area ({cap['safeAreaViolation']})",
                        })

                    for ov in inspected["viewboxOverflows"]:
                        label = f"<{ov['tag']}>" + (f"#{ov['id']}" if ov["id"] else "")
                        if ov["text"]:
                            label += f" ({ov['text']!r})"
                        step_errors.append({
                            "kind": "viewbox_overflow",
                            "element": ov,
                            "message": (
                                f"step {idx + 1}: {label} bbox {ov['bbox']} overflows viewBox {ov['viewBox']}"
                            ),
                        })

                    for col in inspected["textCollisions"]:
                        step_errors.append({
                            "kind": "text_collision",
                            "collision": col,
                            "message": (
                                f"step {idx + 1}: text collision {col['a']!r} vs {col['b']!r} "
                                f"({col['overlapW']}x{col['overlapH']}px, area={col['area']}px²)"
                            ),
                        })

                    for ro in inspected["textRectOverflows"]:
                        step_errors.append({
                            "kind": "text_rect_overflow",
                            "overflow": ro,
                            "message": (
                                f"step {idx + 1}: text {ro['text']!r} overflows backing <rect>"
                                + (f"#{ro['rectId']}" if ro["rectId"] else "")
                                + f" by {ro['maxOvershoot']}px"
                            ),
                        })

                    shots.append((idx + 1, page.screenshot(type="png"), bool(step_errors)))

                step_reports.append({
                    "step": idx + 1,
                    "title": step.get("t", ""),
                    "t_end": round(t_end, 3),
                    "errors": step_errors,
                    "warnings": step_warnings,
                })

            # Determinism check: re-seek back to representative timestamps (always step 0 + middle/last)
            if can_seek and steps:
                n = len(steps)
                rep_indices: list[int] = [0]
                if n >= 3:
                    rep_indices.append(n // 2)
                if n >= 2:
                    rep_indices.append(n - 1)
                for idx in rep_indices:
                    t_end = step_times[idx]
                    page.evaluate(make.SEEK_JS, t_end)
                    again = page.evaluate(INSPECT_STEP_JS, fmt)["snapshot"]
                    diffs = _compare_snapshots(forward_snapshots[idx], again, tol=0.5)
                    if diffs:
                        determinism_ok = False
                        msg = f"step {idx + 1} (t={t_end:.2f}s) nondeterministic on re-seek: " + "; ".join(diffs)
                        determinism_errors.append(msg)
                        step_reports[idx]["errors"].append({
                            "kind": "nondeterminism",
                            "message": msg,
                        })
                        # Mark shot as failed for red border on contact sheet
                        for s_i, (sno, png, _had_err) in enumerate(shots):
                            if sno == idx + 1:
                                shots[s_i] = (sno, png, True)
                                break
        finally:
            browser.close()

    if shots:
        build_contact_sheet(shots, sheet_path, fmt=fmt)

    all_error_count = (
        len(js_errors)
        + len(speech_errors)
        + len(support_errors)
        + len(determinism_errors)
        + sum(len([e for e in sr["errors"] if e["kind"] != "nondeterminism"]) for sr in step_reports)
    )
    all_warning_count = len(global_warnings) + sum(len(sr["warnings"]) for sr in step_reports)
    ok = all_error_count == 0 and (not strict_warnings or all_warning_count == 0)

    return {
        "scene": str(scene),
        "engine": engine,
        "lang": lang,
        "theme": theme,
        "format": fmt,
        "step_count": len(steps),
        "ok": ok,
        "determinism_ok": determinism_ok,
        "js_errors": js_errors,
        "speech_errors": speech_errors,
        "support_errors": support_errors,
        "determinism_errors": determinism_errors,
        "global_warnings": global_warnings,
        "steps": step_reports,
        "error_count": all_error_count,
        "warning_count": all_warning_count,
        "contact_sheet": str(sheet_path) if shots else None,
        "elapsed_s": round(time.monotonic() - started, 2),
    }


def _format_human(report: dict[str, Any]) -> str:
    status = "PASS" if report["ok"] else "FAIL"
    lines = [
        f"scene_lint: {status} — {Path(report['scene']).name} "
        f"({report['step_count']} steps, {report['error_count']} errors, "
        f"{report['warning_count']} warnings, determinism={'OK' if report['determinism_ok'] else 'FAIL'}, "
        f"{report['elapsed_s']:.2f}s)",
    ]
    for msg in report["js_errors"]:
        lines.append(f"  [ERROR js_error] {msg}")
    for msg in report["speech_errors"]:
        lines.append(f"  [ERROR speech_error] {msg}")
    for msg in report["support_errors"]:
        lines.append(f"  [ERROR support_error] {msg}")
    for msg in report["determinism_errors"]:
        lines.append(f"  [ERROR nondeterminism] {msg}")
    for w in report["global_warnings"]:
        lines.append(f"  [WARN {w['kind']}] {w['message']}")
    for step in report["steps"]:
        for err in step["errors"]:
            if err["kind"] == "nondeterminism":
                continue
            lines.append(f"  [ERROR {err['kind']}] {err['message']}")
        for warn in step["warnings"]:
            lines.append(f"  [WARN {warn['kind']}] {warn['message']}")
    if report["contact_sheet"]:
        lines.append(f"  contact sheet: {report['contact_sheet']}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("scene", type=Path, help="HTML scene file to lint")
    ap.add_argument("--engine", choices=["elevenlabs", "tera", "vosk", "kokoro"], default="elevenlabs")
    ap.add_argument("--lang", choices=["ru", "en"], default="ru")
    ap.add_argument("--theme", choices=sorted(make.THEMES), default="paper")
    ap.add_argument("--format", choices=sorted(make.FRAMES), default="landscape", dest="frame")
    ap.add_argument("--contact-sheet", type=Path, default=None, help="Output PNG path for labeled contact sheet")
    ap.add_argument("--out", type=Path, default=None, help="Output directory for default contact sheet path")
    ap.add_argument("--json", action="store_true", dest="as_json", help="Emit structured JSON report")
    ap.add_argument("--strict-warnings", action="store_true", help="Exit non-zero if any warnings are present")
    args = ap.parse_args(argv)

    report = lint_scene(
        args.scene,
        engine=args.engine,
        lang=args.lang,
        theme=args.theme,
        fmt=args.frame,
        contact_sheet=args.contact_sheet,
        out=args.out,
        strict_warnings=args.strict_warnings,
    )
    if args.as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(_format_human(report))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
