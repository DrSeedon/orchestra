// Reusable light-theme SVG component kit for video-artifact scenes.
// Auto-injected by make.py and scene_lint.py on window.PaperKit; also works standalone via <script>.
// Every helper is pure in t (no internal timers, no Math.random, no CSS transitions), so P.seek(t)
// backwards, forwards, and across parallel Chromium workers produces bit-identical frames.
(() => {
  const NS = 'http://www.w3.org/2000/svg';
  const clamp = (v, a = 0, b = 1) => Math.min(b, Math.max(a, v));
  const ease = p => { p = clamp(p); return p * p * (3 - 2 * p); };
  const lerp = (a, b, p) => a + (b - a) * p;

  const PALETTE = {
    bg: '#FAF8F2',
    paperBg: '#f6f7f9',
    cardBg: '#ffffff',
    cardWarm: '#faf8f2',
    ink: '#16171b',
    muted: '#6b7280',
    blue: '#0e5e9c',
    blueTint: '#d6e8f4',
    orange: '#c9551b',
    orangeTint: '#fde4d0',
    positive: '#1f7a4c',
    positiveTint: '#e4f4eb',
    negative: '#c0392b',
    negativeTint: '#fbe9e7',
    border: '#d9dce3',
    grid: '#e5e7eb',
    fontSans: 'Manrope, system-ui, -apple-system, sans-serif',
    fontMono: "'JetBrains Mono', ui-monospace, monospace",
  };

  let uidCounter = 0;
  const nextUid = prefix => `pk-${prefix}-${++uidCounter}`;

  const el = (parent, tag, attrs = {}) => {
    const node = document.createElementNS(NS, tag);
    for (const [k, v] of Object.entries(attrs)) {
      if (v !== null && v !== undefined) node.setAttribute(k, String(v));
    }
    if (parent) parent.appendChild(node);
    return node;
  };

  const resolveParent = parent =>
    typeof parent === 'string' ? document.getElementById(parent) : parent;

  const ownerSvg = node => (node && node.tagName === 'svg' ? node : node?.ownerSVGElement || document.getElementById('stage'));

  const ensureDefs = node => {
    const svg = ownerSvg(node);
    if (!svg) return null;
    let defs = svg.querySelector('defs');
    if (!defs) {
      defs = el(null, 'defs');
      svg.prepend(defs);
    }
    return defs;
  };

  function measureTextWidth(textEl, str, fontSize) {
    const s = String(str ?? '');
    if (!s) return 0;
    try {
      if (textEl && typeof textEl.getComputedTextLength === 'function') {
        const w = textEl.getComputedTextLength();
        if (Number.isFinite(w) && w > 0) return w;
      }
    } catch (_) {}
    return s.length * fontSize * 0.58;
  }

  function measureTextBox(textEl, str, fontSize, anchor = 'start', x = 0, y = 0) {
    const s = String(str ?? '');
    try {
      if (textEl && typeof textEl.getBBox === 'function') {
        const bb = textEl.getBBox();
        if (Number.isFinite(bb.width) && Number.isFinite(bb.height) && (bb.width > 0 || !s) && bb.height > 0) {
          return {x: bb.x, y: bb.y, width: bb.width, height: bb.height};
        }
      }
    } catch (_) {}
    const w = measureTextWidth(textEl, s, fontSize);
    const h = fontSize * 1.22;
    let bx = x;
    if (anchor === 'middle') bx = x - w / 2;
    else if (anchor === 'end') bx = x - w;
    return {x: bx, y: y - h * 0.5, width: w, height: h};
  }

  function wrapLine(probeEl, line, maxTextWidth, fontSize) {
    const raw = String(line ?? '');
    if (!maxTextWidth || maxTextWidth <= 0 || !raw.trim()) return [raw];
    const words = raw.split(/\s+/);
    if (words.length <= 1) return [raw];
    const out = [];
    let current = words[0];
    for (let i = 1; i < words.length; i++) {
      const candidate = `${current} ${words[i]}`;
      probeEl.textContent = candidate;
      const w = measureTextWidth(probeEl, candidate, fontSize);
      if (w <= maxTextWidth) {
        current = candidate;
      } else {
        out.push(current);
        current = words[i];
      }
    }
    out.push(current);
    return out;
  }

  function unionBoxes(boxes) {
    if (!boxes.length) return {x: 0, y: 0, width: 0, height: 0};
    let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
    for (const b of boxes) {
      minX = Math.min(minX, b.x);
      minY = Math.min(minY, b.y);
      maxX = Math.max(maxX, b.x + b.width);
      maxY = Math.max(maxY, b.y + b.height);
    }
    return {x: minX, y: minY, width: Math.max(0, maxX - minX), height: Math.max(0, maxY - minY)};
  }

  function formatTick(v) {
    if (!Number.isFinite(v)) return '';
    if (Math.abs(v) < 1e-9) return '0';
    if (Math.abs(v) >= 100 || Number.isInteger(v)) return String(Math.round(v));
    if (Math.abs(v) >= 10) return Number(v.toFixed(1)).toString();
    return Number(v.toFixed(2)).toString();
  }

  function deterministicWeight(l, i, j) {
    const raw = Math.sin((l + 1) * 12.9898 + (i + 1) * 78.233 + (j + 1) * 37.719) * 43758.5453;
    const frac = raw - Math.floor(raw);
    return Number((frac * 2 - 1).toFixed(3));
  }

  function hexToRgb(hex) {
    const clean = hex.replace('#', '');
    const full = clean.length === 3 ? clean.split('').map(c => c + c).join('') : clean;
    const n = parseInt(full, 16);
    return [(n >> 16) & 255, (n >> 8) & 255, n & 255];
  }

  function mixHex(a, b, p) {
    const t = clamp(p);
    const [r1, g1, b1] = hexToRgb(a);
    const [r2, g2, b2] = hexToRgb(b);
    const r = Math.round(lerp(r1, r2, t));
    const g = Math.round(lerp(g1, g2, t));
    const bl = Math.round(lerp(b1, b2, t));
    return `#${((1 << 24) + (r << 16) + (g << 8) + bl).toString(16).slice(1)}`;
  }

  // ── 1. AutoPill ──
  function AutoPill(parent, opts = {}) {
    const p = resolveParent(parent);
    const {
      x = 0,
      y = 0,
      text = '',
      anchor = 'middle',
      padX = 16,
      padY = 8,
      rx = 10,
      fill = PALETTE.blueTint,
      stroke = PALETTE.blue,
      strokeWidth = 1.5,
      color = PALETTE.ink,
      fontSize = 20,
      fontWeight = 600,
      fontFamily = null,
      mono = false,
      id = null,
    } = opts;

    const g = el(p, 'g', {id, 'data-pk': 'pill'});
    const rect = el(g, 'rect', {
      'data-pk-role': 'bg',
      rx,
      ry: rx,
      fill,
      stroke,
      'stroke-width': strokeWidth,
    });
    const textEl = el(g, 'text', {
      x,
      y,
      'text-anchor': anchor,
      'dominant-baseline': 'central',
      fill: color,
      'font-size': fontSize,
      'font-weight': fontWeight,
      'font-family': fontFamily || (mono ? PALETTE.fontMono : PALETTE.fontSans),
    });

    let currentText = String(text);
    let currentBox = {x, y, width: 0, height: 0};

    function layout() {
      textEl.textContent = currentText;
      const tb = measureTextBox(textEl, currentText, fontSize, anchor, x, y);
      const bx = tb.x - padX;
      const by = tb.y - padY;
      const bw = tb.width + padX * 2;
      const bh = tb.height + padY * 2;
      rect.setAttribute('x', bx.toFixed(2));
      rect.setAttribute('y', by.toFixed(2));
      rect.setAttribute('width', bw.toFixed(2));
      rect.setAttribute('height', bh.toFixed(2));
      currentBox = {x: bx, y: by, width: bw, height: bh};
      return currentBox;
    }

    layout();

    return {
      g,
      rect,
      textEl,
      setText(str) {
        currentText = String(str ?? '');
        layout();
        return this;
      },
      setStyle(patch = {}) {
        if (patch.fill !== undefined) rect.setAttribute('fill', patch.fill);
        if (patch.stroke !== undefined) rect.setAttribute('stroke', patch.stroke);
        if (patch.color !== undefined) textEl.setAttribute('fill', patch.color);
        return this;
      },
      box() {
        return {...currentBox};
      },
    };
  }

  // ── 2. FormulaBox ──
  function FormulaBox(parent, opts = {}) {
    const p = resolveParent(parent);
    const {
      x = 0,
      y = 0,
      title = '',
      lines = [],
      maxWidth = null,
      padX = 20,
      padY = 16,
      lineHeight = 1.42,
      rx = 12,
      fill = PALETTE.cardBg,
      stroke = PALETTE.border,
      strokeWidth = 1.5,
      accent = PALETTE.blue,
      color = PALETTE.ink,
      titleColor = null,
      fontSize = 21,
      titleSize = 14,
      fontWeight = 600,
      mono = true,
      id = null,
    } = opts;

    const g = el(p, 'g', {id, 'data-pk': 'formula-box'});
    const rect = el(g, 'rect', {
      'data-pk-role': 'bg',
      rx,
      ry: rx,
      fill,
      stroke,
      'stroke-width': strokeWidth,
    });
    const accentLine = accent
      ? el(g, 'line', {
          'data-pk-decor': '1',
          stroke: accent,
          'stroke-width': 4,
          'stroke-linecap': 'round',
        })
      : null;

    let titleEl = null;
    let linesEl = [];
    let currentBox = {x, y, width: 0, height: 0};

    function render(nextLines, nextTitle) {
      if (titleEl) {
        titleEl.remove();
        titleEl = null;
      }
      for (const node of linesEl) node.remove();
      linesEl = [];

      const leftPad = accent ? padX + 10 : padX;
      const availW = maxWidth ? Math.max(80, maxWidth - leftPad - padX) : null;
      const textX = x + leftPad;
      let cursorY = y + padY;
      const boxes = [];

      if (nextTitle) {
        titleEl = el(g, 'text', {
          x: textX,
          y: cursorY + titleSize * 0.55,
          'text-anchor': 'start',
          'dominant-baseline': 'central',
          fill: titleColor || accent || PALETTE.muted,
          'font-size': titleSize,
          'font-weight': 700,
          'font-family': PALETTE.fontSans,
        });
        titleEl.textContent = String(nextTitle);
        const tb = measureTextBox(titleEl, nextTitle, titleSize, 'start', textX, cursorY + titleSize * 0.55);
        boxes.push(tb);
        cursorY = tb.y + tb.height + Math.max(8, Math.round(titleSize * 0.6));
      }

      const rawLines = Array.isArray(nextLines) ? nextLines : [nextLines];
      const probe = el(g, 'text', {
        x: textX,
        y: cursorY,
        opacity: 0,
        'font-size': fontSize,
        'font-weight': fontWeight,
        'font-family': mono ? PALETTE.fontMono : PALETTE.fontSans,
      });
      const wrapped = [];
      for (const raw of rawLines) {
        for (const piece of String(raw ?? '').split('\n')) {
          wrapped.push(...wrapLine(probe, piece, availW, fontSize));
        }
      }
      probe.remove();

      const lineStep = fontSize * lineHeight;
      for (const line of wrapped) {
        const ly = cursorY + fontSize * 0.55;
        const node = el(g, 'text', {
          x: textX,
          y: ly,
          'text-anchor': 'start',
          'dominant-baseline': 'central',
          fill: color,
          'font-size': fontSize,
          'font-weight': fontWeight,
          'font-family': mono ? PALETTE.fontMono : PALETTE.fontSans,
        });
        node.textContent = line;
        const lb = measureTextBox(node, line, fontSize, 'start', textX, ly);
        boxes.push(lb);
        linesEl.push(node);
        cursorY = Math.max(cursorY + lineStep, lb.y + lb.height + 4);
      }

      const content = unionBoxes(boxes);
      const bx = Math.min(x, content.x - leftPad);
      const by = Math.min(y, content.y - padY);
      const contentRight = Math.max(x + leftPad, content.x + content.width) + padX;
      const contentBottom = Math.max(y + padY, content.y + content.height) + padY;
      const bw = Math.max(contentRight - bx, maxWidth && wrapped.length ? Math.min(maxWidth, contentRight - bx) : 0);
      const bh = Math.max(contentBottom - by, fontSize + padY * 2);

      rect.setAttribute('x', bx.toFixed(2));
      rect.setAttribute('y', by.toFixed(2));
      rect.setAttribute('width', bw.toFixed(2));
      rect.setAttribute('height', bh.toFixed(2));

      if (accentLine) {
        accentLine.setAttribute('x1', (bx + 8).toFixed(2));
        accentLine.setAttribute('x2', (bx + 8).toFixed(2));
        accentLine.setAttribute('y1', (by + 10).toFixed(2));
        accentLine.setAttribute('y2', (by + bh - 10).toFixed(2));
      }

      currentBox = {x: bx, y: by, width: bw, height: bh};
      return currentBox;
    }

    render(lines, title);

    return {
      g,
      rect,
      get titleEl() { return titleEl; },
      get linesEl() { return linesEl; },
      setLines(nextLines, nextTitle = title) {
        render(nextLines, nextTitle);
        return this;
      },
      box() {
        return {...currentBox};
      },
    };
  }

  // ── 3. Callout ──
  function Callout(parent, opts = {}) {
    const p = resolveParent(parent);
    const {
      x = 0,
      y = 0,
      targetX = 0,
      targetY = 0,
      text = '',
      align = 'start',
      accent = PALETTE.orange,
      maxWidth = 340,
      padX = 14,
      padY = 10,
      rx = 10,
      fill = PALETTE.cardBg,
      stroke = null,
      color = PALETTE.ink,
      fontSize = 17,
      fontWeight = 600,
      lineHeight = 1.35,
      id = null,
    } = opts;

    const g = el(p, 'g', {id, 'data-pk': 'callout'});
    const lineEl = el(g, 'line', {
      stroke: accent,
      'stroke-width': 2,
      'stroke-linecap': 'round',
    });
    const dotEl = el(g, 'circle', {
      r: 4.5,
      fill: accent,
    });
    const boxEl = el(g, 'g', {'data-pk': 'callout-box'});
    const rect = el(boxEl, 'rect', {
      'data-pk-role': 'bg',
      rx,
      ry: rx,
      fill,
      stroke: stroke || accent,
      'stroke-width': 1.8,
    });

    let textEls = [];
    let currentText = String(text);
    let tx = targetX;
    let ty = targetY;
    let currentBox = {x, y, width: 0, height: 0};

    function updatePointer() {
      const cx = currentBox.x + currentBox.width / 2;
      const cy = currentBox.y + currentBox.height / 2;
      const dx = tx - cx;
      const dy = ty - cy;
      let sx = cx;
      let sy = cy;
      if (Math.abs(dx) > 1e-3 || Math.abs(dy) > 1e-3) {
        const hw = currentBox.width / 2;
        const hh = currentBox.height / 2;
        const scale = Math.min(
          Math.abs(dx) > 1e-6 ? hw / Math.abs(dx) : Infinity,
          Math.abs(dy) > 1e-6 ? hh / Math.abs(dy) : Infinity,
        );
        sx = cx + dx * scale;
        sy = cy + dy * scale;
      }
      lineEl.setAttribute('x1', sx.toFixed(2));
      lineEl.setAttribute('y1', sy.toFixed(2));
      lineEl.setAttribute('x2', tx.toFixed(2));
      lineEl.setAttribute('y2', ty.toFixed(2));
      dotEl.setAttribute('cx', tx.toFixed(2));
      dotEl.setAttribute('cy', ty.toFixed(2));
    }

    function layout() {
      for (const node of textEls) node.remove();
      textEls = [];

      const availW = maxWidth ? Math.max(60, maxWidth - padX * 2) : null;
      const anchor = align === 'center' || align === 'middle' ? 'middle' : align === 'end' || align === 'right' ? 'end' : 'start';
      const probe = el(boxEl, 'text', {
        x,
        y,
        opacity: 0,
        'font-size': fontSize,
        'font-weight': fontWeight,
        'font-family': PALETTE.fontSans,
      });
      const wrapped = [];
      for (const piece of currentText.split('\n')) {
        wrapped.push(...wrapLine(probe, piece, availW, fontSize));
      }
      probe.remove();

      let cursorY = y + padY;
      const textX = anchor === 'start' ? x + padX : x;
      const boxes = [];
      const lineStep = fontSize * lineHeight;

      for (const line of wrapped) {
        const ly = cursorY + fontSize * 0.55;
        const node = el(boxEl, 'text', {
          x: textX,
          y: ly,
          'text-anchor': anchor,
          'dominant-baseline': 'central',
          fill: color,
          'font-size': fontSize,
          'font-weight': fontWeight,
          'font-family': PALETTE.fontSans,
        });
        node.textContent = line;
        const lb = measureTextBox(node, line, fontSize, anchor, textX, ly);
        boxes.push(lb);
        textEls.push(node);
        cursorY = Math.max(cursorY + lineStep, lb.y + lb.height + 4);
      }

      const content = unionBoxes(boxes);
      const bx = content.x - padX;
      const by = content.y - padY;
      const bw = content.width + padX * 2;
      const bh = content.height + padY * 2;
      rect.setAttribute('x', bx.toFixed(2));
      rect.setAttribute('y', by.toFixed(2));
      rect.setAttribute('width', bw.toFixed(2));
      rect.setAttribute('height', bh.toFixed(2));
      currentBox = {x: bx, y: by, width: bw, height: bh};
      updatePointer();
    }

    layout();

    return {
      g,
      boxEl,
      rect,
      lineEl,
      dotEl,
      get textEls() { return textEls; },
      setText(str) {
        currentText = String(str ?? '');
        layout();
        return this;
      },
      setTarget(nextTx, nextTy) {
        tx = nextTx;
        ty = nextTy;
        updatePointer();
        return this;
      },
      box() {
        return {...currentBox};
      },
    };
  }

  // ── 4. StepHeader ──
  function StepHeader(parent, opts = {}) {
    const p = resolveParent(parent);
    const {
      x = 40,
      y = 32,
      kicker = '',
      title = '',
      accent = PALETTE.blue,
      accentTint = null,
      kickerSize = 14,
      titleSize = 26,
      gap = 14,
      color = PALETTE.ink,
      id = null,
    } = opts;

    const g = el(p, 'g', {id, 'data-pk': 'step-header'});
    let kickerPill = null;
    const titleEl = el(g, 'text', {
      x,
      y: y + titleSize * 0.55,
      'text-anchor': 'start',
      'dominant-baseline': 'central',
      fill: color,
      'font-size': titleSize,
      'font-weight': 800,
      'font-family': PALETTE.fontSans,
    });

    let currentBox = {x, y, width: 0, height: 0};

    function layout(nextKicker, nextTitle) {
      if (kickerPill) {
        kickerPill.g.remove();
        kickerPill = null;
      }
      const boxes = [];
      let titleX = x;
      let centerY = y + titleSize * 0.55;

      if (nextKicker) {
        const pillFill = accentTint || (accent === PALETTE.orange ? PALETTE.orangeTint : PALETTE.blueTint);
        kickerPill = AutoPill(g, {
          x: x + 12,
          y: centerY,
          text: String(nextKicker),
          anchor: 'start',
          padX: 12,
          padY: 5,
          rx: 8,
          fill: pillFill,
          stroke: accent,
          strokeWidth: 1.5,
          color: accent,
          fontSize: kickerSize,
          fontWeight: 700,
        });
        const kb = kickerPill.box();
        // Shift pill cleanly so its left edge starts at x
        const shiftX = x - kb.x;
        const shiftY = y - kb.y;
        if (Math.abs(shiftX) > 0.1 || Math.abs(shiftY) > 0.1) {
          kickerPill.g.setAttribute('transform', `translate(${shiftX.toFixed(2)} ${shiftY.toFixed(2)})`);
        }
        const shiftedKb = {x: kb.x + shiftX, y: kb.y + shiftY, width: kb.width, height: kb.height};
        boxes.push(shiftedKb);
        titleX = shiftedKb.x + shiftedKb.width + gap;
        centerY = shiftedKb.y + shiftedKb.height / 2;
      }

      titleEl.setAttribute('x', titleX.toFixed(2));
      titleEl.setAttribute('y', centerY.toFixed(2));
      titleEl.textContent = String(nextTitle ?? '');
      if (nextTitle) {
        const tb = measureTextBox(titleEl, nextTitle, titleSize, 'start', titleX, centerY);
        boxes.push(tb);
      }
      currentBox = unionBoxes(boxes);
    }

    layout(kicker, title);

    return {
      g,
      get kickerEl() { return kickerPill?.g || null; },
      titleEl,
      setHeader({kicker: nextKicker = kicker, title: nextTitle = title} = {}) {
        layout(nextKicker, nextTitle);
        return this;
      },
      box() {
        return {...currentBox};
      },
    };
  }

  // ── 5. FocusGroup / FocusLayout ──
  function normalizeKeys(keyOrKeys, allKeys) {
    if (keyOrKeys === null || keyOrKeys === undefined || keyOrKeys === '*') {
      return new Set(allKeys);
    }
    if (Array.isArray(keyOrKeys) || keyOrKeys instanceof Set) {
      return new Set(keyOrKeys);
    }
    return new Set([keyOrKeys]);
  }

  function FocusGroup(zonesInput = {}, opts = {}) {
    const {dimOpacity = 0.22, activeOpacity = 1.0} = opts;
    const entries = zonesInput instanceof Map ? [...zonesInput.entries()] : Object.entries(zonesInput);
    const resolved = {};
    for (const [key, val] of entries) {
      const list = Array.isArray(val) ? val : [val];
      resolved[key] = list
        .map(item => (typeof item === 'string' ? document.getElementById(item) : item))
        .filter(Boolean);
    }
    const allKeys = Object.keys(resolved);

    function applyOpacity(key, value) {
      const str = clamp(value, 0, 1).toFixed(3);
      for (const node of resolved[key] || []) {
        node.setAttribute('opacity', str);
      }
    }

    function focus(activeKeyOrKeys, progress = 1, {from = null} = {}) {
      const activeSet = normalizeKeys(activeKeyOrKeys, allKeys);
      const p = ease(clamp(progress));
      const fromSet = from !== null ? normalizeKeys(from, allKeys) : null;
      for (const key of allKeys) {
        const target = activeSet.has(key) ? activeOpacity : dimOpacity;
        const start = fromSet
          ? (fromSet.has(key) ? activeOpacity : dimOpacity)
          : (activeSet.has(key) ? dimOpacity : activeOpacity);
        const val = progress >= 1 ? target : lerp(start, target, p);
        applyOpacity(key, val);
      }
      return api;
    }

    function reset() {
      for (const key of allKeys) applyOpacity(key, activeOpacity);
      return api;
    }

    const api = {
      zones: resolved,
      dimOpacity,
      activeOpacity,
      focus,
      reset,
    };
    return api;
  }

  function FocusLayout(parent, zoneNames = [], opts = {}) {
    const p = resolveParent(parent);
    const g = el(p, 'g', {id: opts.id || null, 'data-pk': 'focus-layout'});
    const zonesMap = {};
    for (const name of zoneNames) {
      zonesMap[name] = el(g, 'g', {'data-pk-zone': name});
    }
    const fg = FocusGroup(zonesMap, opts);
    return {
      g,
      zones: zonesMap,
      focus: fg.focus,
      reset: fg.reset,
    };
  }

  // ── 6. Chart2D & LineChart ──
  function smoothPathD(pts) {
    if (!pts.length) return '';
    if (pts.length === 1) return `M${pts[0][0].toFixed(2)} ${pts[0][1].toFixed(2)}`;
    if (pts.length === 2) {
      return `M${pts[0][0].toFixed(2)} ${pts[0][1].toFixed(2)} L${pts[1][0].toFixed(2)} ${pts[1][1].toFixed(2)}`;
    }
    let d = `M${pts[0][0].toFixed(2)} ${pts[0][1].toFixed(2)}`;
    for (let i = 0; i < pts.length - 1; i++) {
      const p0 = pts[Math.max(0, i - 1)];
      const p1 = pts[i];
      const p2 = pts[i + 1];
      const p3 = pts[Math.min(pts.length - 1, i + 2)];
      const c1x = p1[0] + (p2[0] - p0[0]) / 6;
      const c1y = p1[1] + (p2[1] - p0[1]) / 6;
      const c2x = p2[0] - (p3[0] - p1[0]) / 6;
      const c2y = p2[1] - (p3[1] - p1[1]) / 6;
      d += ` C${c1x.toFixed(2)} ${c1y.toFixed(2)} ${c2x.toFixed(2)} ${c2y.toFixed(2)} ${p2[0].toFixed(2)} ${p2[1].toFixed(2)}`;
    }
    return d;
  }

  function Chart2D(parent, opts = {}) {
    const p = resolveParent(parent);
    const {
      x = 60,
      y = 60,
      w = 520,
      h = 300,
      xDomain = [0, 10],
      yDomain = [0, 1],
      xLabel = '',
      yLabel = '',
      grid = true,
      xTicks = 5,
      yTicks = 4,
      xTickFormat = formatTick,
      yTickFormat = formatTick,
      fontSize = 13,
      padLeft = 58,
      padRight = 22,
      padTop = null,
      padBottom = null,
      id = null,
    } = opts;

    const pTop = padTop ?? (yLabel ? 32 : 18);
    const pBottom = padBottom ?? (xLabel ? 52 : 30);
    const plot = {
      x: x + padLeft,
      y: y + pTop,
      w: Math.max(40, w - padLeft - padRight),
      h: Math.max(40, h - pTop - pBottom),
    };

    const g = el(p, 'g', {id, 'data-pk': 'chart-2d'});
    const gridG = el(g, 'g', {'data-pk': 'chart-grid'});
    const axesG = el(g, 'g', {'data-pk': 'chart-axes'});
    const seriesG = el(g, 'g', {'data-pk': 'chart-series'});
    const markersG = el(g, 'g', {'data-pk': 'chart-markers'});

    const xSpan = xDomain[1] - xDomain[0] || 1;
    const ySpan = yDomain[1] - yDomain[0] || 1;
    const sx = vx => plot.x + ((vx - xDomain[0]) / xSpan) * plot.w;
    const sy = vy => plot.y + plot.h - ((vy - yDomain[0]) / ySpan) * plot.h;

    const defs = ensureDefs(g);

    // Grid & ticks
    const yTickCount = Math.max(2, yTicks);
    for (let k = 0; k < yTickCount; k++) {
      const frac = k / (yTickCount - 1);
      const val = lerp(yDomain[0], yDomain[1], frac);
      const py = sy(val);
      if (grid && k > 0) {
        el(gridG, 'line', {
          x1: plot.x.toFixed(2),
          y1: py.toFixed(2),
          x2: (plot.x + plot.w).toFixed(2),
          y2: py.toFixed(2),
          stroke: PALETTE.grid,
          'stroke-width': 1,
          'stroke-dasharray': '4 4',
        });
      }
      el(axesG, 'line', {
        x1: (plot.x - 5).toFixed(2),
        y1: py.toFixed(2),
        x2: plot.x.toFixed(2),
        y2: py.toFixed(2),
        stroke: PALETTE.muted,
        'stroke-width': 1.2,
      });
      const lbl = el(axesG, 'text', {
        x: (plot.x - 10).toFixed(2),
        y: py.toFixed(2),
        'text-anchor': 'end',
        'dominant-baseline': 'central',
        fill: PALETTE.muted,
        'font-size': fontSize,
        'font-family': PALETTE.fontMono,
      });
      lbl.textContent = yTickFormat(val);
    }

    const xTickCount = Math.max(2, xTicks);
    for (let k = 0; k < xTickCount; k++) {
      const frac = k / (xTickCount - 1);
      const val = lerp(xDomain[0], xDomain[1], frac);
      const px = sx(val);
      if (grid && k > 0 && k < xTickCount - 1) {
        el(gridG, 'line', {
          x1: px.toFixed(2),
          y1: plot.y.toFixed(2),
          x2: px.toFixed(2),
          y2: (plot.y + plot.h).toFixed(2),
          stroke: PALETTE.grid,
          'stroke-width': 1,
          'stroke-dasharray': '4 4',
        });
      }
      el(axesG, 'line', {
        x1: px.toFixed(2),
        y1: (plot.y + plot.h).toFixed(2),
        x2: px.toFixed(2),
        y2: (plot.y + plot.h + 5).toFixed(2),
        stroke: PALETTE.muted,
        'stroke-width': 1.2,
      });
      const lbl = el(axesG, 'text', {
        x: px.toFixed(2),
        y: (plot.y + plot.h + 18).toFixed(2),
        'text-anchor': 'middle',
        'dominant-baseline': 'central',
        fill: PALETTE.muted,
        'font-size': fontSize,
        'font-family': PALETTE.fontMono,
      });
      lbl.textContent = xTickFormat(val);
    }

    // Axes lines
    el(axesG, 'line', {
      x1: plot.x.toFixed(2),
      y1: plot.y.toFixed(2),
      x2: plot.x.toFixed(2),
      y2: (plot.y + plot.h).toFixed(2),
      stroke: PALETTE.ink,
      'stroke-width': 1.8,
    });
    el(axesG, 'line', {
      x1: plot.x.toFixed(2),
      y1: (plot.y + plot.h).toFixed(2),
      x2: (plot.x + plot.w).toFixed(2),
      y2: (plot.y + plot.h).toFixed(2),
      stroke: PALETTE.ink,
      'stroke-width': 1.8,
    });

    if (yLabel) {
      const yl = el(axesG, 'text', {
        x: plot.x.toFixed(2),
        y: (y + 11).toFixed(2),
        'text-anchor': 'start',
        'dominant-baseline': 'central',
        fill: PALETTE.ink,
        'font-size': fontSize + 1,
        'font-weight': 700,
        'font-family': PALETTE.fontSans,
      });
      yl.textContent = String(yLabel);
    }
    if (xLabel) {
      const xl = el(axesG, 'text', {
        x: (plot.x + plot.w / 2).toFixed(2),
        y: (plot.y + plot.h + 41).toFixed(2),
        'text-anchor': 'middle',
        'dominant-baseline': 'central',
        fill: PALETTE.ink,
        'font-size': fontSize + 1,
        'font-weight': 700,
        'font-family': PALETTE.fontSans,
      });
      xl.textContent = String(xLabel);
    }

    const allSeries = [];

    function addSeries(points = [], sOpts = {}) {
      const {
        color = PALETTE.blue,
        strokeWidth = 3,
        smooth = true,
        dash = null,
        areaOpacity = 0,
        id: sid = null,
      } = sOpts;
      const mapped = points.map(([vx, vy]) => [sx(vx), sy(vy)]);
      const d = smooth
        ? smoothPathD(mapped)
        : mapped.map((pt, i) => `${i ? 'L' : 'M'}${pt[0].toFixed(2)} ${pt[1].toFixed(2)}`).join(' ');

      const clipId = nextUid('clip');
      let clipRect = null;
      if (defs) {
        const cp = el(defs, 'clipPath', {id: clipId});
        clipRect = el(cp, 'rect', {
          x: (plot.x - 4).toFixed(2),
          y: (plot.y - 8).toFixed(2),
          width: (plot.w + 8).toFixed(2),
          height: (plot.h + 16).toFixed(2),
        });
      }

      const sg = el(seriesG, 'g', {
        id: sid,
        'clip-path': defs ? `url(#${clipId})` : null,
      });

      if (areaOpacity > 0 && mapped.length >= 2) {
        const baseY = (plot.y + plot.h).toFixed(2);
        const areaD = `${d} L${mapped[mapped.length - 1][0].toFixed(2)} ${baseY} L${mapped[0][0].toFixed(2)} ${baseY} Z`;
        el(sg, 'path', {d: areaD, fill: color, opacity: areaOpacity});
      }

      const path = el(sg, 'path', {
        d,
        fill: 'none',
        stroke: color,
        'stroke-width': strokeWidth,
        'stroke-linecap': 'round',
        'stroke-linejoin': 'round',
        'stroke-dasharray': dash,
      });

      function setProgress(prog = 1) {
        const q = ease(clamp(prog));
        if (clipRect) {
          clipRect.setAttribute('width', ((plot.w + 8) * q).toFixed(2));
        } else {
          sg.setAttribute('opacity', q.toFixed(3));
        }
        return handle;
      }

      function valueAt(prog = 1) {
        if (!points.length) return [xDomain[0], yDomain[0]];
        const q = clamp(prog);
        const idx = q * (points.length - 1);
        const i0 = Math.floor(idx);
        const i1 = Math.min(points.length - 1, i0 + 1);
        const f = idx - i0;
        return [lerp(points[i0][0], points[i1][0], f), lerp(points[i0][1], points[i1][1], f)];
      }

      const handle = {g: sg, path, points, color, setProgress, valueAt};
      allSeries.push(handle);
      return handle;
    }

    function markerAt(vx, vy, label = '', mOpts = {}) {
      const {color = PALETTE.orange, r = 5.5, dx = 10, dy = -14} = mOpts;
      const mg = el(markersG, 'g', {'data-pk': 'chart-marker'});
      const dot = el(mg, 'circle', {
        r,
        fill: color,
        stroke: PALETTE.cardBg,
        'stroke-width': 2,
      });
      const labelEl = label !== null
        ? el(mg, 'text', {
            'dominant-baseline': 'central',
            fill: color,
            'font-size': fontSize + 1,
            'font-weight': 700,
            'font-family': PALETTE.fontMono,
          })
        : null;

      function move(nvx, nvy, nextLabel = label) {
        const px = sx(nvx);
        const py = sy(nvy);
        dot.setAttribute('cx', px.toFixed(2));
        dot.setAttribute('cy', py.toFixed(2));
        if (labelEl) {
          const text = String(nextLabel ?? '');
          labelEl.textContent = text;
          const onRight = px < plot.x + plot.w * 0.72;
          const anchor = onRight ? 'start' : 'end';
          const lx = px + (onRight ? Math.abs(dx) : -Math.abs(dx));
          const ly = clamp(py + dy, plot.y + 10, plot.y + plot.h - 10);
          labelEl.setAttribute('text-anchor', anchor);
          labelEl.setAttribute('x', lx.toFixed(2));
          labelEl.setAttribute('y', ly.toFixed(2));
        }
        return mApi;
      }

      function setVisible(visible) {
        mg.setAttribute('opacity', visible ? '1' : '0');
        return mApi;
      }

      const mApi = {g: mg, dot, labelEl, move, setVisible};
      move(vx, vy, label);
      return mApi;
    }

    function setProgress(prog = 1) {
      for (const s of allSeries) s.setProgress(prog);
      return api;
    }

    const api = {
      g,
      plot,
      sx,
      sy,
      addSeries,
      markerAt,
      setProgress,
      box() {
        return {x, y, width: w, height: h};
      },
    };
    return api;
  }

  function LineChart(parent, opts = {}) {
    const {series: seriesSpecs = null, points = null, color = PALETTE.blue, smooth = true, ...rest} = opts;
    const specs = seriesSpecs || (points ? [{points, color, smooth}] : []);
    let xDomain = rest.xDomain;
    let yDomain = rest.yDomain;
    if (!xDomain || !yDomain) {
      const allPts = specs.flatMap(s => s.points || []);
      if (allPts.length) {
        const xs = allPts.map(pt => pt[0]);
        const ys = allPts.map(pt => pt[1]);
        if (!xDomain) xDomain = [Math.min(...xs), Math.max(...xs)];
        if (!yDomain) {
          const ymin = Math.min(...ys);
          const ymax = Math.max(...ys);
          const pad = (ymax - ymin) * 0.08 || 1;
          yDomain = [Math.min(0, ymin), ymax + pad];
        }
      }
    }
    const chart = Chart2D(parent, {...rest, xDomain: xDomain || [0, 10], yDomain: yDomain || [0, 1]});
    const paletteCycle = [PALETTE.blue, PALETTE.orange, PALETTE.positive, PALETTE.negative];
    const series = specs.map((spec, idx) =>
      chart.addSeries(spec.points || [], {
        color: spec.color || paletteCycle[idx % paletteCycle.length],
        strokeWidth: spec.strokeWidth ?? 3,
        smooth: spec.smooth ?? smooth,
        dash: spec.dash || null,
        areaOpacity: spec.areaOpacity || 0,
        id: spec.id || null,
      }),
    );

    // Optional compact top-right legend when series carry labels
    const labeled = specs.filter(s => s.label);
    if (labeled.length) {
      const lg = el(chart.g, 'g', {'data-pk': 'chart-legend'});
      const ly = chart.box().y + 11;
      let rightEdge = chart.plot.x + chart.plot.w;
      for (let i = labeled.length - 1; i >= 0; i--) {
        const spec = labeled[i];
        const sColor = spec.color || paletteCycle[specs.indexOf(spec) % paletteCycle.length];
        const lbl = el(lg, 'text', {
          x: rightEdge.toFixed(2),
          y: ly.toFixed(2),
          'text-anchor': 'end',
          'dominant-baseline': 'central',
          fill: sColor,
          'font-size': 13,
          'font-weight': 700,
          'font-family': PALETTE.fontSans,
        });
        lbl.textContent = String(spec.label);
        const tw = measureTextWidth(lbl, spec.label, 13);
        el(lg, 'line', {
          x1: (rightEdge - tw - 18).toFixed(2),
          y1: ly.toFixed(2),
          x2: (rightEdge - tw - 6).toFixed(2),
          y2: ly.toFixed(2),
          stroke: sColor,
          'stroke-width': 3,
          'stroke-linecap': 'round',
        });
        rightEdge -= tw + 34;
      }
    }

    return {
      g: chart.g,
      chart,
      series,
      sx: chart.sx,
      sy: chart.sy,
      setProgress(p = 1) {
        chart.setProgress(p);
        return this;
      },
      markerAt: chart.markerAt,
      box: chart.box,
    };
  }

  // ── 7. Histogram ──
  function Histogram(parent, opts = {}) {
    const p = resolveParent(parent);
    const {
      x = 60,
      y = 60,
      w = 480,
      h = 260,
      values = [],
      labels = [],
      highlight = null,
      accent = PALETTE.orange,
      baseFill = PALETTE.blueTint,
      baseStroke = PALETTE.blue,
      yDomain = null,
      showValues = true,
      valueFormat = formatTick,
      fontSize = 13,
      padLeft = 20,
      padRight = 20,
      padTop = 28,
      padBottom = 34,
      barGap = 0.24,
      id = null,
    } = opts;

    const plot = {
      x: x + padLeft,
      y: y + padTop,
      w: Math.max(40, w - padLeft - padRight),
      h: Math.max(40, h - padTop - padBottom),
    };

    const g = el(p, 'g', {id, 'data-pk': 'histogram'});
    el(g, 'line', {
      x1: plot.x.toFixed(2),
      y1: (plot.y + plot.h).toFixed(2),
      x2: (plot.x + plot.w).toFixed(2),
      y2: (plot.y + plot.h).toFixed(2),
      stroke: PALETTE.ink,
      'stroke-width': 1.8,
    });

    const barsG = el(g, 'g', {'data-pk': 'histogram-bars'});
    const valuesG = el(g, 'g', {'data-pk': 'histogram-values'});
    const labelsG = el(g, 'g', {'data-pk': 'histogram-labels'});

    let currentValues = [...values];
    let bars = [];

    function isHighlighted(idx, hl) {
      if (hl === null || hl === undefined) return false;
      if (typeof hl === 'function') return Boolean(hl(idx, currentValues[idx]));
      if (Array.isArray(hl) || hl instanceof Set) return new Set(hl).has(idx);
      return idx === hl;
    }

    function rebuild() {
      barsG.innerHTML = '';
      valuesG.innerHTML = '';
      labelsG.innerHTML = '';
      bars = [];

      const n = currentValues.length;
      if (!n) return;
      const maxVal = yDomain ? yDomain[1] : Math.max(...currentValues.map(Math.abs), 1e-6);
      const minVal = yDomain ? yDomain[0] : 0;
      const span = maxVal - minVal || 1;

      const slotW = plot.w / n;
      const bw = Math.max(6, slotW * (1 - barGap));
      const offset = (slotW - bw) / 2;

      for (let i = 0; i < n; i++) {
        const val = currentValues[i];
        const frac = clamp((val - minVal) / span, 0, 1);
        const bx = plot.x + i * slotW + offset;
        const targetH = frac * plot.h;
        const rect = el(barsG, 'rect', {
          x: bx.toFixed(2),
          y: (plot.y + plot.h - targetH).toFixed(2),
          width: bw.toFixed(2),
          height: targetH.toFixed(2),
          rx: Math.min(6, bw * 0.2),
          fill: baseFill,
          stroke: baseStroke,
          'stroke-width': 1.6,
        });

        let valEl = null;
        if (showValues) {
          valEl = el(valuesG, 'text', {
            x: (bx + bw / 2).toFixed(2),
            y: (plot.y + plot.h - targetH - 12).toFixed(2),
            'text-anchor': 'middle',
            'dominant-baseline': 'central',
            fill: PALETTE.ink,
            'font-size': fontSize,
            'font-weight': 700,
            'font-family': PALETTE.fontMono,
          });
          valEl.textContent = valueFormat(val);
        }

        let lblEl = null;
        if (labels[i] !== undefined && labels[i] !== null && String(labels[i]).length) {
          lblEl = el(labelsG, 'text', {
            x: (bx + bw / 2).toFixed(2),
            y: (plot.y + plot.h + 18).toFixed(2),
            'text-anchor': 'middle',
            'dominant-baseline': 'central',
            fill: PALETTE.muted,
            'font-size': fontSize,
            'font-family': PALETTE.fontSans,
          });
          lblEl.textContent = String(labels[i]);
        }

        bars.push({index: i, value: val, targetH, rect, valEl, lblEl});
      }
    }

    function setProgress(prog = 1, activeHighlight = highlight) {
      const q = ease(clamp(prog));
      for (const bar of bars) {
        const curH = Math.max(0, bar.targetH * q);
        const topY = plot.y + plot.h - curH;
        bar.rect.setAttribute('y', topY.toFixed(2));
        bar.rect.setAttribute('height', curH.toFixed(2));
        const hl = isHighlighted(bar.index, activeHighlight);
        bar.rect.setAttribute('fill', hl ? PALETTE.orangeTint : baseFill);
        bar.rect.setAttribute('stroke', hl ? accent : baseStroke);
        bar.rect.setAttribute('stroke-width', hl ? '2.4' : '1.6');
        if (bar.valEl) {
          bar.valEl.setAttribute('y', (topY - 12).toFixed(2));
          bar.valEl.setAttribute('fill', hl ? accent : PALETTE.ink);
          bar.valEl.setAttribute('opacity', q > 0.12 ? clamp((q - 0.12) / 0.35).toFixed(3) : '0');
        }
      }
      return api;
    }

    const api = {
      g,
      get bars() { return bars; },
      setProgress,
      setValues(nextValues, nextHighlight = highlight) {
        currentValues = [...nextValues];
        rebuild();
        setProgress(1, nextHighlight);
        return api;
      },
      box() {
        return {x, y, width: w, height: h};
      },
    };
    rebuild();
    setProgress(1, highlight);
    return api;
  }

  // ── 8. PixelGrid ──
  function PixelGrid(parent, opts = {}) {
    const p = resolveParent(parent);
    const {
      x = 60,
      y = 60,
      cellSize = 24,
      gap = 2,
      matrix = [[0]],
      palette = 'grayscale',
      showValues = false,
      valueFormat = v => (Number.isInteger(v) ? String(v) : Number(v).toFixed(1)),
      fontSize = null,
      rx = 3,
      border = PALETTE.border,
      highlightColor = PALETTE.orange,
      id = null,
    } = opts;

    const g = el(p, 'g', {id, 'data-pk': 'pixel-grid'});
    const cellsG = el(g, 'g', {'data-pk': 'pixel-cells'});
    const valuesG = el(g, 'g', {'data-pk': 'pixel-values'});
    const hlRect = el(g, 'rect', {
      'data-pk': 'pixel-highlight',
      fill: 'none',
      stroke: highlightColor,
      'stroke-width': 2.5,
      rx: rx + 1,
      opacity: 0,
    });

    const step = cellSize + gap;
    const textSize = fontSize || Math.max(9, Math.min(14, Math.floor(cellSize * 0.38)));

    function colorFor(v) {
      if (typeof palette === 'function') return palette(v);
      if (palette === 'diverging') {
        const c = clamp(v, -1, 1);
        return c >= 0 ? mixHex('#ffffff', PALETTE.positive, c) : mixHex('#ffffff', PALETTE.negative, -c);
      }
      return mixHex('#ffffff', PALETTE.ink, clamp(v, 0, 1));
    }

    function textColorFor(v) {
      if (palette === 'diverging') return Math.abs(v) > 0.55 ? '#ffffff' : PALETTE.ink;
      return v > 0.52 ? '#ffffff' : PALETTE.ink;
    }

    let cells = [];
    let rows = 0;
    let cols = 0;

    function build(mat) {
      cellsG.innerHTML = '';
      valuesG.innerHTML = '';
      cells = [];
      rows = mat.length;
      cols = rows ? mat[0].length : 0;

      for (let r = 0; r < rows; r++) {
        const rowCells = [];
        for (let c = 0; c < cols; c++) {
          const val = Number(mat[r][c] ?? 0);
          const cx = x + c * step;
          const cy = y + r * step;
          const rect = el(cellsG, 'rect', {
            x: cx.toFixed(2),
            y: cy.toFixed(2),
            width: cellSize.toFixed(2),
            height: cellSize.toFixed(2),
            rx,
            fill: colorFor(val),
            stroke: border,
            'stroke-width': 1,
          });
          let textEl = null;
          if (showValues) {
            textEl = el(valuesG, 'text', {
              x: (cx + cellSize / 2).toFixed(2),
              y: (cy + cellSize / 2).toFixed(2),
              'text-anchor': 'middle',
              'dominant-baseline': 'central',
              fill: textColorFor(val),
              'font-size': textSize,
              'font-weight': 600,
              'font-family': PALETTE.fontMono,
            });
            textEl.textContent = valueFormat(val);
          }
          rowCells.push({r, c, rect, textEl});
        }
        cells.push(rowCells);
      }
    }

    function setValues(mat) {
      if (!mat || mat.length !== rows || (mat[0]?.length || 0) !== cols) {
        build(mat || []);
        return api;
      }
      for (let r = 0; r < rows; r++) {
        for (let c = 0; c < cols; c++) {
          const val = Number(mat[r][c] ?? 0);
          const cell = cells[r][c];
          cell.rect.setAttribute('fill', colorFor(val));
          if (cell.textEl) {
            cell.textEl.textContent = valueFormat(val);
            cell.textEl.setAttribute('fill', textColorFor(val));
          }
        }
      }
      return api;
    }

    function highlightCell(r, c, hOpts = {}) {
      if (r === null || r === undefined || c === null || c === undefined || r < 0 || c < 0 || r >= rows || c >= cols) {
        hlRect.setAttribute('opacity', '0');
        return api;
      }
      hlRect.setAttribute('x', (x + c * step - 1.5).toFixed(2));
      hlRect.setAttribute('y', (y + r * step - 1.5).toFixed(2));
      hlRect.setAttribute('width', (cellSize + 3).toFixed(2));
      hlRect.setAttribute('height', (cellSize + 3).toFixed(2));
      if (hOpts.color) hlRect.setAttribute('stroke', hOpts.color);
      if (hOpts.strokeWidth) hlRect.setAttribute('stroke-width', String(hOpts.strokeWidth));
      hlRect.setAttribute('opacity', '1');
      return api;
    }

    function highlightRegion(r0, c0, r1, c1, hOpts = {}) {
      if (r0 == null || c0 == null || r1 == null || c1 == null) {
        hlRect.setAttribute('opacity', '0');
        return api;
      }
      const rx0 = x + c0 * step - 2;
      const ry0 = y + r0 * step - 2;
      const rw = (c1 - c0 + 1) * step - gap + 4;
      const rh = (r1 - r0 + 1) * step - gap + 4;
      hlRect.setAttribute('x', rx0.toFixed(2));
      hlRect.setAttribute('y', ry0.toFixed(2));
      hlRect.setAttribute('width', rw.toFixed(2));
      hlRect.setAttribute('height', rh.toFixed(2));
      if (hOpts.color) hlRect.setAttribute('stroke', hOpts.color);
      if (hOpts.strokeWidth) hlRect.setAttribute('stroke-width', String(hOpts.strokeWidth));
      hlRect.setAttribute('opacity', '1');
      return api;
    }

    build(matrix);

    const api = {
      g,
      get cells() { return cells; },
      setValues,
      highlightCell,
      highlightRegion,
      box() {
        return {
          x,
          y,
          width: cols ? cols * step - gap : 0,
          height: rows ? rows * step - gap : 0,
        };
      },
    };
    return api;
  }

  // ── 9. LayerGraph ──
  function LayerGraph(parent, opts = {}) {
    const p = resolveParent(parent);
    const {
      x = 60,
      y = 60,
      w = 560,
      h = 340,
      layers = [3, 4, 2],
      weights = null,
      activations = null,
      layerLabels = [],
      nodeRadius = null,
      positiveColor = PALETTE.positive,
      negativeColor = PALETTE.negative,
      nodeFill = PALETTE.cardBg,
      nodeStroke = PALETTE.ink,
      activeFill = PALETTE.blueTint,
      fontSize = 13,
      id = null,
    } = opts;

    const g = el(p, 'g', {id, 'data-pk': 'layer-graph'});
    const edgesG = el(g, 'g', {'data-pk': 'lg-edges'});
    const nodesG = el(g, 'g', {'data-pk': 'lg-nodes'});
    const labelsG = el(g, 'g', {'data-pk': 'lg-labels'});

    const maxNodes = Math.max(1, ...layers);
    const labelBand = layerLabels.length ? 30 : 8;
    const usableH = Math.max(40, h - labelBand - 16);
    const r = nodeRadius || clamp(Math.floor(Math.min(usableH / (maxNodes * 2.8), 20)), 7, 20);
    const padX = r + 14;
    const padY = r + 10;

    const positions = layers.map((count, l) => {
      const lx = layers.length === 1 ? x + w / 2 : x + padX + (l / (layers.length - 1)) * (w - padX * 2);
      const pts = [];
      const spanY = Math.max(0, usableH - padY * 2);
      for (let i = 0; i < count; i++) {
        const ly = count === 1 ? y + usableH / 2 : y + padY + (i / (count - 1)) * spanY;
        pts.push([lx, ly]);
      }
      return pts;
    });

    const edges = [];
    for (let l = 0; l < layers.length - 1; l++) {
      for (let i = 0; i < layers[l]; i++) {
        for (let j = 0; j < layers[l + 1]; j++) {
          const wVal = weights?.[l]?.[i]?.[j] ?? deterministicWeight(l, i, j);
          const [x1, y1] = positions[l][i];
          const [x2, y2] = positions[l + 1][j];
          const line = el(edgesG, 'line', {
            x1: x1.toFixed(2),
            y1: y1.toFixed(2),
            x2: x2.toFixed(2),
            y2: y2.toFixed(2),
            stroke: wVal >= 0 ? positiveColor : negativeColor,
            'stroke-width': clamp(0.8 + Math.abs(wVal) * 3.0, 0.8, 5.2).toFixed(2),
            'stroke-linecap': 'round',
            opacity: '0.78',
          });
          edges.push({layer: l, from: i, to: j, weight: wVal, el: line});
        }
      }
    }

    const nodes = layers.map((count, l) => {
      const col = [];
      for (let i = 0; i < count; i++) {
        const [cx, cy] = positions[l][i];
        const act = activations?.[l]?.[i];
        const fill = act !== undefined ? mixHex(nodeFill, activeFill, clamp(act, 0, 1)) : nodeFill;
        const circle = el(nodesG, 'circle', {
          cx: cx.toFixed(2),
          cy: cy.toFixed(2),
          r: r.toFixed(2),
          fill,
          stroke: nodeStroke,
          'stroke-width': 2,
        });
        col.push({layer: l, index: i, cx, cy, el: circle});
      }
      return col;
    });

    if (layerLabels.length) {
      for (let l = 0; l < layers.length; l++) {
        if (!layerLabels[l]) continue;
        const lx = positions[l][0][0];
        const lbl = el(labelsG, 'text', {
          x: lx.toFixed(2),
          y: (y + h - 12).toFixed(2),
          'text-anchor': 'middle',
          'dominant-baseline': 'central',
          fill: PALETTE.muted,
          'font-size': fontSize,
          'font-weight': 600,
          'font-family': PALETTE.fontSans,
        });
        lbl.textContent = String(layerLabels[l]);
      }
    }

    function setState({weights: nextW = null, activations: nextA = null, progress = 1} = {}) {
      const q = ease(clamp(progress));
      if (nextW) {
        for (const edge of edges) {
          const val = nextW?.[edge.layer]?.[edge.from]?.[edge.to];
          if (val !== undefined) {
            edge.weight = val;
            edge.el.setAttribute('stroke', val >= 0 ? positiveColor : negativeColor);
            edge.el.setAttribute('stroke-width', clamp(0.8 + Math.abs(val) * 3.0, 0.8, 5.2).toFixed(2));
          }
        }
      }
      if (nextA) {
        for (let l = 0; l < nodes.length; l++) {
          for (let i = 0; i < nodes[l].length; i++) {
            const act = nextA?.[l]?.[i];
            if (act !== undefined) {
              nodes[l][i].el.setAttribute('fill', mixHex(nodeFill, activeFill, clamp(act * q, 0, 1)));
            }
          }
        }
      }
      edgesG.setAttribute('opacity', q.toFixed(3));
      return api;
    }

    function focusNode(layerIdx, nodeIdx, {dimOpacity = 0.14} = {}) {
      if (layerIdx === null || layerIdx === undefined || nodeIdx === null || nodeIdx === undefined) {
        for (const col of nodes) {
          for (const n of col) {
            n.el.setAttribute('opacity', '1');
            n.el.setAttribute('stroke', nodeStroke);
            n.el.setAttribute('stroke-width', '2');
          }
        }
        for (const edge of edges) edge.el.setAttribute('opacity', '0.78');
        return api;
      }
      const relatedNodes = new Set([`${layerIdx}:${nodeIdx}`]);
      for (const edge of edges) {
        const hit =
          (edge.layer === layerIdx - 1 && edge.to === nodeIdx) ||
          (edge.layer === layerIdx && edge.from === nodeIdx);
        edge.el.setAttribute('opacity', hit ? '1' : String(dimOpacity));
        if (hit) {
          relatedNodes.add(`${edge.layer}:${edge.from}`);
          relatedNodes.add(`${edge.layer + 1}:${edge.to}`);
        }
      }
      for (const col of nodes) {
        for (const n of col) {
          const isFocus = n.layer === layerIdx && n.index === nodeIdx;
          const isRel = relatedNodes.has(`${n.layer}:${n.index}`);
          n.el.setAttribute('opacity', isRel ? '1' : String(dimOpacity));
          n.el.setAttribute('stroke', isFocus ? PALETTE.orange : nodeStroke);
          n.el.setAttribute('stroke-width', isFocus ? '3.2' : '2');
        }
      }
      return api;
    }

    function focusEdge(layerIdx, fromIdx, toIdx, {dimOpacity = 0.14} = {}) {
      if (layerIdx == null) return focusNode(null);
      for (const edge of edges) {
        const hit = edge.layer === layerIdx && edge.from === fromIdx && edge.to === toIdx;
        edge.el.setAttribute('opacity', hit ? '1' : String(dimOpacity));
      }
      for (const col of nodes) {
        for (const n of col) {
          const hit =
            (n.layer === layerIdx && n.index === fromIdx) ||
            (n.layer === layerIdx + 1 && n.index === toIdx);
          n.el.setAttribute('opacity', hit ? '1' : String(dimOpacity));
          n.el.setAttribute('stroke', hit ? PALETTE.orange : nodeStroke);
          n.el.setAttribute('stroke-width', hit ? '3' : '2');
        }
      }
      return api;
    }

    const api = {
      g,
      nodes,
      edges,
      setState,
      focusNode,
      focusEdge,
      nodePos(l, i) {
        return positions[l]?.[i] ? [...positions[l][i]] : null;
      },
      box() {
        return {x, y, width: w, height: h};
      },
    };
    return api;
  }

  window.PaperKit = {
    PALETTE,
    clamp,
    ease,
    lerp,
    el,
    AutoPill,
    FormulaBox,
    Callout,
    StepHeader,
    FocusGroup,
    FocusLayout,
    Chart2D,
    LineChart,
    Histogram,
    PixelGrid,
    LayerGraph,
  };
})();
