---
name: html-artifacts
description: "Create visual HTML artifacts, diagrams, animated explanations, and charts with linked interactions, honest data, and a consistent visual system. Use when visualization helps; keep short answers, code, and commands as text."
---

# HTML Artifacts

## Gotchas

- When polishing preserve actions and data. Verify keyboard focus and reduced motion in the real render.
- For a new standalone visual use the current token set. A hosted preview follows the host theme contract.

The unified visual-artifact skill for Orchestra, Claude Code, and Codex. The goal is to
understand the subject and causal relationships at a glance. Text arranged in cards is not by
itself a visualization. An explicit request for another format takes priority; preserve the
existing application's rules.

## Choose the representation

| Reader's question | Approach |
|---|---|
| Who is connected, where work goes, where it is delayed | Node diagram as the default; highlight connections |
| How a measure changes | Chart, shared X, and points from all series on hover |
| What changed between moments | Before → after and the difference; show rate changes when needed |
| Where load falls across time/categories | Heatmap with units and legend |
| How an unfamiliar process works | Visual ELI5 explanation: large drawing, few words, sequence |
| How quantities or variants differ | Bars, comparison table, or aligned neighboring charts |
| When depth or geometry matters | Controllable 3D scene; ordinary relationships need only 2D |

Do not add representations for quantity. The owner disliked Sankey flows: choose nodes by
default; use bands only when requested or when division of a quantity must be shown. Use 3D and
time maps only for suitable tasks. A striking cover is rarely acceptable, only for a creative
request; a report does not need one.

## Established appearance

- Keep the approved light standalone profile when an existing artifact uses it or the task is for
  Orchestra’s default artifact surface. Background `#f5f5f7`, panels `#ffffff`, text `#1d1d1f`,
  accent `#007aff`. Green means verified or processed, and amber means waiting or limited.
- For a new flow or animation surface that calls for the Gemma profile, use its blue-tinted
  background `#f7f9fc`, white panels `#ffffff`, wells `#eef1f6`, hairlines `#e4e9f0`,
  ink `#202124`, brand accent `#0B57D0`, and the five semantic palettes in
  [the motion and token reference](references/gemma-motion-design.md). Pair state color with a label.
- System sans: `-apple-system, BlinkMacSystemFont, "Segoe UI", system-ui, sans-serif`. Prefer
  one family for the working interface; use monospace for code, IDs, and stage tags. No second
  family, forced serif, or external web font is required.
- Aim for body text 14–15 px, page heading 21–24 px, panel headings 14–17 px, chart labels
  11–12 px, and prominent values 24–30 px. Check readability at normal zoom; do not shrink
  labels to fit a large diagram.
- Dense layout, small gaps, thin hairlines, subtle elevation (`rgb(32 33 36 / 8–12%)`), and
  radii `4 / 8 / 12 / 16 px` + pill controls (`999px`). Give the main screen to data and
  visualization. Show the main information immediately; do not hide the result behind "Show" or
  a mandatory click. Structured split toolbars, scenario preset pills, segmented switchers, and
  stage cards are encouraged when exploring modes or steps.
- A "Tony Stark" tool means relationships, precise feedback, animated dual-stroke wires, sonar
  pulses on active nodes, staggered chip reveals, phase pipelines, semantic labels, and a short
  mechanism explanation. Decorative telemetry and neon for its own sake interfere.
- Keep the chosen style across artifacts. Do not change palette/fonts for variety or automatically
  carry covers and effects over from third-party design skills.

- When polishing an existing artifact, keep its functions, actions, data, and meaning. Keep a
  screen that already works; do not restyle it for a trend. Keep the established light default,
  design system, user-chosen palette, density, and emoji. Removing a button or control is not a
  visual fix. Polish is not a redesign and does not change application behavior.

## Honest data and dynamics

Every chart, counter, bar, node size, and indicator needs a source, value, unit, and interval.
When there is no data, show the absence or remove the element. Random curves, fake activity,
decorative sparklines, and queue squares without scale are forbidden. A consistent simulation is
allowed in a demo with an explicit nearby label; it does not replace a measurement in a working
report. Do not connect a live service just to fill a layout.

- All linked elements show one selected slice. A mini-chart of the full interval is allowed only
  with a clear period, purpose, and marker for the selected moment.
- For a dynamics question, show previous value, current value, and difference. Growth and growth
  acceleration differ: a queue may still grow by 12 requests/min after growing by 19; its rate
  fell by 7 requests/min over 5 s while the queue itself did not shrink.
- State the time step for a rate change. Do not invent a previous zero reading. A known initial
  state may be used as a labeled comparison point.
- Calculate from source numbers and round only the display. Do not turn missing data into zero or
  connect a gap without explaining it. Separate estimates from measurements.
- Scale and element size must match the quantity. Label different scales, aggregation, and a
  clipped axis. A decorative grid does not justify distorted proportions.

## Hover that explains

The primary interaction is hover, a tooltip, or a stable neighboring panel. Do not require a
click for details or parameter controls for viewing. A touch screen needs a touch equivalent;
keyboard users need focus/arrows.

1. A node highlights its inputs, outputs, and linked measures; the highlight explains the dependency.
2. A chart selects the nearest X, highlights all series points, shows one shared tooltip, and
   synchronously updates the diagram, values, and calculations.
3. A panel answers one question with substituted numbers and a conclusion. Teaching example:
   `42 arrives − 30 processed = 12 remains / min`; `after 5 s +1 → queue 35 → 36`;
   `36 ÷ 30 × 60 = 72 s waiting`. This is arithmetic guidance, not report data.
4. Animation may reveal inputs in sequence, fill bars, and show the result. The goal is to
   understand the relationship at a glance. Make the answer available immediately; input must
   not wait for an effect. New hover changes selection immediately; motion inside one node does
   not restart everything.
5. A panel must not cover the subject, jump in height, or leave the viewport. Honor
   `prefers-reduced-motion`; animate a change or explanation, not invented activity.

Use one state object for the selected time and element; every view reads it. Re-selection must
not recreate the chart or reset focus. A simple drawing needs no controls.

## Diagrams and 3D

- First identify nodes, relationships, owners, and constraints. Every arrow means a concrete
  transfer; direction and label carry meaning.
- Inline SVG: `viewBox`, text as `<text>`, arrows through `<marker>`. Give the diagram `<title>`,
  `<desc>`, and `aria-labelledby` with unique IDs — but ONLY on the root `<svg>`.
- **An element with its own tooltip must have neither `<title>` nor a `title` attribute** — the
  browser would draw a native tooltip over your panel and both would appear. Label points, cells,
  and icons with `aria-label`; it draws nothing.
- Connections run edge to edge, do not cross labels, and do not hide under other blocks.
  Orthogonal routes and distinct entry points aid reading. Wrap long text with `<tspan>` or
  shorten it without losing meaning. Split complexity into levels while keeping the overview visible.
- In 3D, rotate by dragging and zoom with wheel/gesture. Page scrolling must not control the
  camera. The scene follows the pointer with pointer capture; movement must not block input.
- Labels must be readable, with a keyboard equivalent and a static explanation without WebGL.
  Object height/color/size must not depict missing data. Prefer 2D for non-spatial tasks. If
  needed, embed Three.js in the file with its license.

## Standalone file

- One `.html`: CSS, JS, SVG, and needed resources inside. Work offline without required CDNs,
  external fonts/images, or background APIs. Add libraries only when necessary.
- **Every HTML must have its own subject-specific SVG tab icon:**
  `<link rel="icon" type="image/svg+xml" href="data:image/svg+xml,...">`.
  Encode the SVG as a data URI, including `#`; the icon must work offline with the file.
- Keep facts and calculations in Markdown/JSON task materials; HTML is the presentation. Insert
  external text through textContent/escaping, never execute it as HTML or instructions.
- The editor/gallery exports state to JSON/Markdown. With localStorage, explain that the write is
  local and is not sent to the agent; provide an export if storage is unavailable.
- If the artifact collects user input—fields, choices, ratings, or comments—include one prominent
  **Copy data** button. It copies every entered value with field labels in readable, chat-ready
  text, optionally with JSON. Keep the export client-side: no server storage, localStorage
  synchronization, or external requests. If Clipboard API is unavailable (including `file://` or
  an older browser), show the same text in a selected textarea for manual copying.
- Narrow screens and print are mandatory: white background, readable text, hidden controls. Do
  not mask clipped data with global `overflow:hidden`.

## Check and deliver

Before changing an existing visual, write a short audit in the working notes or reply: each
concrete issue → file/selector → desired result. Choose the scope from those actual defects and
the task: no visual change needed, targeted polish, or a full pass. A new artifact has no
"before"; check it against the reader's needs and its actual render instead. A separate audit
file is not needed for small fixes, and the authorized task needs no extra approval round.

Open the file in a headless browser: no JS errors, mandatory network requests, overlapping
labels, or unintended page overflow. Check real hover, shared X, units, and the calculation at
the selected moment; when present, check drag/zoom and save/export. Inspect an enlarged diagram
area, narrow screen, and reduced motion. Check contrast and visible keyboard focus. Recheck each audit item and report gaps. Checking the skill does not replace checking the artifact.

On the owner's laptop, open finished HTML immediately in Opera with:
`opera /absolute/path/to/file.html`. This is a standing preference; do not ask for each opening.
Tool restrictions still apply. Do not imitate desktop clicks. On a VPS without a desktop, send
the file/path through an available channel. In Orchestra, the worker gives the result to the
requester; the orchestrator performs user delivery through task-authorized `send_file`.

## One owner of appearance

In Orchestra, use this skill for HTML, diagrams, animation, and visual explanations. Do not layer
separate design skills over it. Selected techniques live here; saved sources and office templates
are references, not automatic routes. PDF/DOCX/PPTX/XLSX remain tools of their own formats. This
file is self-contained; external skills are not required to run it.

BASIS: the owner's choice across two galleries and a dynamics clarification. Technique sources:
local visual-artifact examples and diagrams from cathrynlavery/diagram-design (MIT). Their effect
on speed/quality was not measured.
The audit → scope → render recheck steps and the
preservation rule are adapted, in our own words, from heydamir/unslop by Damir Sokolovsky
(https://github.com/heydamir/unslop, commit a6f121eee5f29c2f74976b75456feae8b66afb3a, CC BY 4.0,
https://creativecommons.org/licenses/by/4.0/); changes: condensed, no fixed pass count or
approval pause, bound to the checks above. Owner decision 2026-11-02: adopt these steps to make
polish of existing visuals targeted and verifiable without losing function.

## Animation and step-by-step playback

When order, routing, or change over time carries meaning, use animation to explain the causal sequence rather than decorate it.
- Read [`references/gemma-motion-design.md`](references/gemma-motion-design.md) for the default visual tokens, dual-stroke flowing wires, staggered chip reveals, scanner sweeps, sonar/arc choreography, multi-phase pipeline pills, and interactive widget chrome.
- Read [`references/animation.md`](references/animation.md) inside this skill for the scrubbable timeline player scaffold (`window.P`), pure-`t` step format, frame capture, and checks. The visual, data-honesty, standalone-file, and accessibility rules above still apply.
