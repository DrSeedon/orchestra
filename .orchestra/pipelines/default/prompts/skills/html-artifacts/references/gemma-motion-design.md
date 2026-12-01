# Gemma-Style Motion & Visual Design System (Reference for `html-artifacts`)

Adopted 2026-11-24 by owner request after studying `https://gemma.ai` (`gemma.css`, `motion.css`, `llm-animations.css`, `llm-stage.css`, `llm-tutorial.css`, `tuning-map.css`). Use this system as the default visual and diagram-animation language for interactive HTML explainers, architecture maps, pipelines, and animated diagrams.

All rules from `SKILL.md` remain mandatory: standalone single `.html` (zero external CDNs), honest source-grounded data, light theme by default, `prefers-reduced-motion` support, and `window.P` seekable playback when building timeline animations (`references/animation.md`).

---

## 1. Design Tokens (Cool-Tinted Neutrals + 5 Semantic Categories)

Surfaces differ by subtle blue-tinted neutrality rather than heavy borders everywhere. Raw hex values live only in `:root`; all components consume semantic CSS variables.

```css
:root {
  /* Brand accent ramp (single seed) */
  --accent-seed: #0B57D0;
  --accent-50:  color-mix(in srgb, var(--accent-seed) 8%, #FFFFFF);
  --accent-100: color-mix(in srgb, var(--accent-seed) 20%, #FFFFFF);
  --accent-300: color-mix(in srgb, var(--accent-seed) 52%, #FFFFFF);
  --accent-500: color-mix(in srgb, var(--accent-seed) 78%, #FFFFFF);
  --accent-600: color-mix(in srgb, var(--accent-seed) 90%, #FFFFFF);
  --accent-700: var(--accent-seed);
  --accent: var(--accent-700);
  --accent-fill: var(--accent-700);
  --accent-hover: var(--accent-600);

  /* Blue-tinted neutral ramp */
  --n0: #ffffff;
  --n50: #f7f9fc;    /* page tint behind white cards */
  --n100: #eef1f6;   /* sunken wells, segmented track */
  --n150: #e4e9f0;   /* hairlines */
  --n200: #cfd6e0;   /* strong borders */
  --n500: #6b7486;
  --n600: #545c6b;   /* muted labels (AA on --n50) */
  --n700: #3f4653;   /* secondary text */
  --n900: #202124;   /* primary ink */

  --surface: var(--n0);
  --surface-sunken: var(--n50);
  --border: var(--n150);
  --border-strong: var(--n200);
  --text: var(--n900);
  --text-secondary: var(--n700);
  --text-muted: var(--n600);

  /* 5 semantic category palettes (bg / fg / border — all AA contrast) */
  --cat-flow-bg: #dbeafe;  --cat-flow-fg: #1e40af;  --cat-flow-border: #93c5fd;   /* blue: input/turn/route */
  --cat-ok-bg:   #d1fae5;  --cat-ok-fg:   #065f46;  --cat-ok-border:   #6ee7b7;   /* green: verified/tool/done */
  --cat-work-bg: #fef3c7;  --cat-work-fg: #92400e;  --cat-work-border: #fde68a;   /* amber: active/think/queue */
  --cat-err-bg:  #fee2e2;  --cat-err-fg:  #991b1b;  --cat-err-border:  #fca5a5;   /* red: error/rejected/limit */
  --cat-spec-bg: #f3e8ff;  --cat-spec-fg: #6b21a8;  --cat-spec-border: #d8b4fe;   /* purple: multi/special */

  --status-success: #10b981;
  --status-warning: #f59e0b;
  --status-danger:  #ef4444;

  /* Radii & subtle elevation */
  --r-sm: 4px;
  --r-md: 8px;
  --r-lg: 12px;
  --r-card: 16px;
  --r-pill: 999px;
  --shadow-sm: 0 1px 2px rgb(32 33 36 / 8%);
  --shadow-md: 0 1px 3px rgb(32 33 36 / 10%), 0 4px 12px rgb(32 33 36 / 6%);
  --shadow-lg: 0 2px 6px rgb(32 33 36 / 12%), 0 12px 32px rgb(32 33 36 / 10%);

  /* Motion choreography curves */
  --ease-ui:     cubic-bezier(0.22, 1, 0.36, 1);     /* crisp UI state changes */
  --ease-out:    cubic-bezier(0.16, 1, 0.3, 1);      /* rays, arcs, bars, scanner */
  --ease-spring: cubic-bezier(0.34, 1.56, 0.64, 1);  /* tactile chip/node pop */
  --dur-fast: 120ms;
  --dur: 200ms;
}
```

---

## 2. Signature Diagram & Explainer Animations

Use these primitives to make technical diagrams feel alive, tactile, and immediately legible. Every animation must communicate a real causal event (routing, scanning, matching, verifying, flowing) — never random decoration.

### A. Clean Dual-Stroke Flowing Wires (Pipeline / Architecture Maps)
Draw every active SVG connection twice: a thick halo (`stroke-width: 5` in `--surface-sunken`) underneath so crossings never look muddy, and an animated dashed foreground (`stroke-dasharray: 6 4`, `stroke-width: 2.15`) on top with endpoint dots (`r="3.5"`, white halo stroke) and arrowheads.

```css
@keyframes beamFlow { from { stroke-dashoffset: 24; } to { stroke-dashoffset: 0; } }
.wire-bg { fill: none; stroke: var(--surface-sunken); stroke-width: 5; stroke-linecap: round; stroke-linejoin: round; }
.wire-fg { fill: none; stroke: var(--accent); stroke-width: 2.15; stroke-linecap: round; stroke-linejoin: round; stroke-dasharray: 6 6; animation: beamFlow 520ms linear infinite; }
.wire-dot { fill: var(--accent); stroke: var(--surface); stroke-width: 1.5; }
```

### B. Staggered Chip / Token Pop-in + Scanner Sweep
When splitting text, records, or pipeline items into chips/nodes, sweep a thin 3px glowing scanner bar across the input while chips pop in sequentially via `--i` index (`45ms` stagger) and their monospace ID sub-badges settle `90ms` later.

```css
@keyframes chipPop {
  0%   { opacity: 0; transform: translateY(10px) scale(0.84); }
  70%  { opacity: 1; transform: translateY(-2px) scale(1.04); }
  100% { opacity: 1; transform: translateY(0) scale(1); }
}
@keyframes badgeFly {
  0%   { opacity: 0; transform: translateY(-6px) scale(0.7); }
  100% { opacity: 1; transform: translateY(0) scale(1); }
}
@keyframes scannerSweep {
  0%   { left: 0%; opacity: 1; }
  90%  { left: 100%; opacity: 1; }
  100% { left: 100%; opacity: 0; }
}
.chip--anim { animation: chipPop 360ms var(--ease-spring) backwards; animation-delay: calc(var(--i, 0) * 45ms); }
.chip--anim .chip__id { animation: badgeFly 280ms var(--ease-out) backwards; animation-delay: calc(var(--i, 0) * 45ms + 90ms); }
.scanner-bar {
  position: absolute; top: 0; bottom: 0; width: 3px; pointer-events: none; z-index: 3;
  background: var(--accent-fill); box-shadow: 0 0 10px var(--accent);
  animation: scannerSweep 680ms var(--ease-out) forwards;
}
```

### C. Sonar Pulse, Measurement Rays & Dependency Arcs
For selected nodes, embeddings, or attention/routing links:
- **Sonar rings** on the active anchor node (two concentric circles, second delayed `0.75s`).
- **Animated rays/arcs** drawn smoothly via `stroke-dashoffset` (`480–840ms var(--ease-out)`).
- **Completion burst ring** (`--status-success`) when a match/target resolves.

```css
@keyframes sonarPulse { 0% { r: 6px; stroke-opacity: 0.9; stroke-width: 2.5px; } 100% { r: 34px; stroke-opacity: 0; stroke-width: 0.5px; } }
@keyframes arcDraw    { from { stroke-dashoffset: 320; } to { stroke-dashoffset: 0; } }
@keyframes burstRing  { 0% { r: 4px; opacity: 1; stroke-width: 3px; } 100% { r: 24px; opacity: 0; stroke-width: 0.5px; } }
.sonar-ring { fill: none; stroke: var(--accent); pointer-events: none; animation: sonarPulse 1.6s var(--ease-out) infinite; }
.sonar-ring--delayed { animation-delay: 0.75s; }
.dep-arc { fill: none; stroke-dasharray: 320; animation: arcDraw 840ms var(--ease-out) both; }
```

### D. Multi-Phase Pipeline Pills & Parallel Verification Sweep
Show multi-step workflows (e.g., `① Draft → ② Verify → ③ Commit`) as pill steps (`muted` → `active` amber lifted → `done` green). When verifying items in parallel, sweep a translucent amber light band across the track (`trackSweep 900ms`), then pop accepted chips (`scale(1.2) → 1.04`, green) and strike through rejected ones (red + replacement arrow).

```css
@keyframes trackSweep { 0% { background-position: -150% 0; } 100% { background-position: 250% 0; } }
@keyframes acceptPop {
  0%   { transform: scale(0.9); box-shadow: 0 0 0 0 var(--cat-ok-border); }
  45%  { transform: scale(1.2); box-shadow: 0 0 0 5px transparent; }
  100% { transform: scale(1.04); box-shadow: 0 0 0 0 transparent; }
}
.phase-pill {
  padding: 2px 10px; border-radius: var(--r-pill); border: 1px solid var(--border);
  font-size: 11px; font-weight: 600; color: var(--text-muted);
  transition: all 200ms var(--ease-spring);
}
.phase-pill--active { background: var(--cat-work-bg); color: var(--cat-work-fg); border-color: var(--cat-work-border); transform: translateY(-1px) scale(1.05); }
.phase-pill--done   { background: var(--cat-ok-bg); color: var(--cat-ok-fg); border-color: var(--cat-ok-border); }
```

### E. Shimmering Metric Bars, Scanning Row & Threshold Cutoff
For probability distributions, ranked candidates, or latency/cost bars:
- Smooth width transitions (`260ms var(--ease-out)`) with subtle gradient shimmer (`2.8s linear infinite`).
- Active scan highlight shifts the row right (`translateX(4px)`) with amber outline; winner gets green fill + subtle spring pulse.
- Dashed amber cutoff divider (`::before`/`::after`) clearly marks threshold/top-k/budget limits.

### F. Clean Interactive Widget Chrome
Prefer structured, high-clarity controls inside a single rounded widget card (`--r-card`, `--shadow-lg`):
- **Split toolbar** (`surface` background, `--border`, `--r-md`) grouping uppercase micro-labels (`11px`, `letter-spacing: 0.05em`), **scenario preset pills** (with active status dot), **segmented mode switchers** (sunken track + raised white active pill), and **compact toggle switches**.
- **Stage header** with monospace stage tag (`STAGE 01`, uppercase `--accent`), crisp icon + tight-tracked title (`letter-spacing: -0.02em`), 1–2 line lede, and a clean bordered footer with prev/next pill buttons.

---

## 3. Reduced Motion & Timeline Compatibility

- **Always include `@media (prefers-reduced-motion: reduce)`** to collapse decorative/ambient animations to `0.01ms` (so `transitionend` listeners still fire) and disable hover lifts.
- **Scrubbable timelines (`references/animation.md`):** when the user needs Play/Pause, scrubbing, or frame-by-frame video export (`window.P`), drive numeric SVG attributes (`stroke-dashoffset`, `transform`, `opacity`, `r`, `width`) from pure time `t` inside `STEPS`/`draw(i, p, t)` using the same Gemma palette, dual-stroke wires, and visual choreography.

---

## 4. Mandatory UI Guardrails (Measured Gotchas)

- **SVG hover lift vs. `transform="translate(x,y)"`:** NEVER apply CSS `transform: translateY(-2px)` directly on an SVG `<g>` that already uses the SVG `transform="translate(x,y)"` attribute — CSS `transform` overrides the SVG attribute and teleports the node to `(0, -2)`, causing violent hover jitter. Always wrap positioned nodes in two `<g>` elements: outer `<g class="node-pos" transform="translate(x,y)">` and inner `<g class="node-g">` for hover motion.
- **No native `<title>` tooltip on interactive SVGs:** Use `aria-label="..."` on the root `<svg>` instead of `<title>` when hovering nodes triggers custom panels/highlights, otherwise browsers draw a black native tooltip over the diagram.
- **Never ship default OS `<input type="range">`:** On Linux/Chromium default sliders look like flat grey-black rectangles. Always style sliders with `-webkit-appearance: none; appearance: none`, a 6px pill track filled via `--p` linear-gradient, and an 18px white circular thumb with `2.5px solid var(--accent-fill)` border and spring hover halo.
