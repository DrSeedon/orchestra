---
name: video-artifact
description: "Create and deliver a 30–90 s MP4 explainer in the light paper style (painted opening/closing pictures, large real numbers on flat diagrams, a quiet music bed), using an animated HTML scene or Manim with local Russian or English voice-over, phrase synchronization, and checks. Когда использовать: при запросе на описанную здесь процедуру."
---

# Explainer Video

## Gotchas

- Picture-only preview uses no speech credits. Check the generation cache and outstanding request markers before retry.
- Check the exact spoken text, timing and full render after a voice or engine change.
- Keep strictly one active focal zone per frame (zero duplicated formula/calculation across card + bottom banner + subtitles; dim inactive elements) and log every owner video-review lesson back into local rules and global skills (owner decision, 2026-12-10).

A video is a scene voiced step by step: load `html-artifacts` and read its
`references/animation.md` for HTML diagrams, or use Manim for charts and mathematics in motion.
This skill adds voice, the 16:9 frame (or 9:16 with `--format vertical`),
and video-specific checks. **Load `explainer-craft` before writing `STEPS`**: it covers what to
say and show, in what order and at what pace (script, storyboard, pauses, the "from the viewer's seat"
check); this skill does not repeat it. Numbers and facts come from a source (report, data, or code), as in
every artifact.

**Voice sets the timing.** Each step has a `say` phrase; the tool synthesizes the phrases, then sets
step duration to intro + the real length of the decoded WAV + pause (0.35 and 0.55 s
divided by `--rate`, default 1.0; `hold: seconds` replaces the default end pause on any step to give the viewer time). Do not write `d` in
steps: it is replaced. State changes are constructed to begin with the phrase. The phrase fills
almost the whole step, so `w: {id: [a, b]}` approximates its fraction: an object mentioned in
the middle uses `[.4, .6]`. For a second precise accent, split the phrase into two steps rather
than tuning windows. HTML renders each ordered step as soon as its phrase is ready; Manim waits
for all phrases because `construct()` needs the complete timing plan.

**Narration engine (owner decision, 2026-10-25): ElevenLabs `eleven_flash_v2_5` for Russian and English.**
The voice is the owner's saved voice **Sergey - Rich, Engaging and Captivating**, ID
`XuEV9VY3VUASYgJVNBh0`, for both languages (the English voice is not switched automatically).
Override with `--voice ID`, else `ELEVENLABS_VOICE_ID`, else Sergey; after changing the voice or the
plan, re-check the character rate (some library voices carry a surcharge). Checked on the account
on 25.10.2026: Flash is supported with model character multiplier 0.5, `cost_discount_multiplier` 1.0,
Sergey `sharing.rate` 1.0; `token_cost_factor` is not the price per character. There is no automatic
fallback to a costlier model or another paid provider, and a failed ElevenLabs request never falls
back to a local engine. The local Tera, Vosk and Kokoro engines are no longer defaults; they run only
when chosen with `--tts-engine` (see "Local engines" below), and their stress rules apply only to them.

- **Secret:** `ELEVENLABS_API_KEY` only, from the environment or the `.env` in the root of the checkout
  that holds `make.py` (read lazily, an exported variable wins). Never print it, never pass it as an
  argument, never put it in a scene, code, cache, settings or report.
- **No paid call without a purpose:** tests, help and previews never need the key. `--preview-step` and
  `--preview-range` synthesize nothing and do not read `.env`; `--stills` and `--timing-only` do
  synthesize (and spend). Do not generate audio "to see what happens".
- **Cache and failures:** the cache key is text + model + voice + settings + language (not the key), in
  `<out>/.tts-cache`; do not delete it between visual edits, a new directory or a deleted cache means
  a new paid generation. The request marker `<hash>.request.json` is written before each POST. After a
  timeout, transport error, 5xx or an invalid success response the tool does not resend, not even in a
  later run: check the result with the provider through the orchestrator and do not delete the marker
  by hand. An accepted `<hash>.mp3` is stored before decoding, so a failed ffmpeg step is repaired
  locally without a new POST.
- Details: `scripts/video_artifact/README.md`.

- **Scene:** for HTML, use the player scaffold in `html-artifacts`, with `<svg id="stage" viewBox="0 0 1200 520">`.
  Immediately after `STEPS`, include `STEPS.forEach(s => s.x ??= s.sub ?? s.say); window.voice?.(STEPS);` — without it the tool stops. The video label is subtitles (Telegram's feed plays without sound): use `say`; if it contains transliteration or numbers written as words, use `sub` with the screen form (for example "Together", "7 680"); `t` is a short step heading.
- For `along` with a `w` window, also set the markup attribute (`<circle along="path">`): before
  the window the scaffold uses the initial value and otherwise falls back to `getPointAtLength`.
- **The tool sets frame and theme:** 1920×1080 (scene CSS 1280×720), no buttons, no step
  headings, Manrope and JetBrains Mono (`class="mono"`). The default theme is `paper` (below);
  `--theme dark` restores the former dark frame (`#0b0e14`, 3Blue1Brown palette) for old scenes.
  Do not override the theme with your own `!important` CSS. The theme styles only the scaffold
  (`.mv`, `.cap`, `#stage`): a scene with its own layout keeps its colors and gets only the
  progress bar; a scaffold scene drawn for the dark frame stays readable on paper but looks
  mixed, so build it with `--theme dark` or recolor it.
- Build repeated structures (grid, byte row) with a JS loop up to `STEPS`, and generate steps.

- **`say` phrase (ElevenLabs):** plain Russian or English text; digits, Latin names and `#2` are accepted
  and no `+` stress marks, RUAccent or `<name>.stress.txt` are needed (old intra-word `+` and combining
  acute marks are stripped before sending). Do not assume that numbers, dates, units, abbreviations
  and Latin names will be read correctly: the tool sends no text-normalization option and Flash on the
  Starter tier is not guaranteed to normalize. Check every such reading before the full build, and where
  it matters (case endings, years, units, acronyms) write the spoken form in `say`
  (Russian numbers as words with the right case) and keep the digits in the screen `sub`. Hear or
  Deepgram-check the result; a wrong reading is fixed by rewriting `say`, there is no stress dictionary
  for ElevenLabs. Use 1–2 sentences, 2–6 s at rate 1.0, and 30–90 s total. The model itself
  intonates commas, colons and dashes. `[0.6]` in `say` is an explicit pause of exactly 0.05–10 s of
  local silence between speech segments (never sent to the API, not scaled by `--rate`); a silent beat
  is `say: ""` with a positive `hold`. One speech segment is at most 40,000 characters. Avoid
  officialese; write as spoken.
- **English video:** `make.py … --lang en` uses the same ElevenLabs Flash and Sergey voice, and Deepgram
  with `language=en`. English `say` may contain digits and names; the same reading check applies.
  `--rate` is passed to ElevenLabs as speed and accepts 0.7–1.2 (also `--tts-stability` and
  `--tts-similarity`, 0–1); the default stays 1.0 (owner decision, 16.10.2026).

## Execution environment

- On Orchestra VPS use the repository build procedure below.
- For a remote/hub production context consult your local host production notes (kept outside the public repository) before choosing an engine. Resource limits take precedence over historical benchmark job counts in examples.

## Paper style (default)

Owner decision, 2026-10-17: after comparing the NIST-curves video with our demos (V-904, V-912)
the owner chose its light paper look as our standard style instead of the dark one. Source
analysis and before/after frames: `.orchestra/tasks/V-904/report.md`.

- **Two registers.** A painted picture opens and closes the story (a room, a desk, people:
  the human situation); everything in between is a flat diagram on the light background. The
  opening picture ends by pushing the camera into the object the diagram starts from (a
  monitor, a sheet), and the diagram appears at exactly that place: a match cut, not a jump.
- **Few objects, large & single point of focus (owner decision, 2026-12-10).** Two or three objects in a frame, with strictly ONE active zone of attention at any moment (dim inactive elements). Never duplicate the same formula or calculation simultaneously in 2–3 zones (e.g., right card + bottom banner + subtitles) — the viewer loses where to look. Data in JetBrains Mono at 32–40 scene units (≈48–60 px in the video), labels at least 30 units; the caption is one line. Shorten rows instead of shrinking type: 8 bytes, not 16; one hex word, not a paragraph. When a new idea needs room, fade or move the previous block away first.
- **Two meaning colors only.** Blue `#0e5e9c` (tint `#d6e8f4`) = known, matched, confirmed;
  orange `#c9551b` (tint `#fde4d0`) = hidden, wrong, unexplained. Everything else is ink
  `#16171b`, muted `#6b7280`, cells `#eef0f3`, lines `#d9dce3` on background `#f6f7f9`.
  No green/red pair. The palette is also in `Paper.BLUE`, `Paper.ORANGE`, … .
- **Real models, real data, readable display (owner decision, 2026-12-10).** Every value comes from a real source or actual code run (real bytes/sizes/counts in reports; real pixels, weights, activations, gradients, mini-batches and epochs in ML/engineering explainers — the 3Blue1Brown pattern, never childish made-up 2-node toy graphs like `x=2 → w=3 → h=6` or abstract metaphors). Keep the real multi-layer system scale on the wide shot and zoom into **one concrete node/edge** (strictly one point of focus, zero duplication), rounding displayed ML floats to **2 decimal places** for readability (no walls of 4-decimal fractions) while explicitly voicing signs ("minus times minus gives plus") and `bias` (`input = 1`); see `explainer-craft` (canon `v-dense-softmax`).
- **Order of presenting data:** show the raw value → split it into parts → highlight the one
  part that matters → verdict mark ✓ (blue) or ✗ (orange) → the next step reuses the
  marked part. Text appears by typing with a block cursor when a person or program "writes" it.
- **Motion is quiet.** Appearances fade (the caption blurs in by itself); objects move to
  their next place with the scaffold's spring; no bounces, spins or flying in.

**Paper kit** (`scripts/video_artifact/paper.js`, injected by `make.py`; pure functions of `t`,
call them from `draw(i, p, t)`):

```js
Paper.install();                                   // filters, gradients, markers #paper-arrow, #paper-arrow-orange
const pic = Paper.picture('room', {x: 96, y: 18, w: 1088, h: 556});   // torn edge, grain, vignette, wobble
const VIEW = {from: [640, 252], to: [640, 170], scale: 4.2};          // monitor centre → diagram centre
function draw(i, p, t) {
  const st = []; let at = 0; for (const s of STEPS) { st.push(at); at += s.d; }
  Paper.brush(pic, t, 0, 1.2);                                         // roller-stroke reveal
  Paper.camera(pic, t, {...VIEW, t0: .5 * STEPS[0].d, t1: st[1] - .15}); // push-in, done before step 2
  $('room').setAttribute('opacity', 1 - Paper.fade(t, st[1] - .1));    // crossfade into the diagram
  $('dia').setAttribute('opacity', Paper.fade(t, st[1] - .15));
  Paper.type($('alarm'), 'тревога → оркестратору', t, st[3] + .4, st[3] + 2.6);  // typing, block cursor
}
```

Call `Paper.install()` and `Paper.picture()` in the scene script after the SVG, before
`STEPS`; compute step starts in `draw` from `STEPS[k].d` as above (`P` does not exist yet
during the first `draw`). For the match cut, place a `<use href="#cards"
transform="${Paper.miniature(VIEW)}">` copy of the diagram inside the picture: after the zoom it
lands exactly on the original. Keep text inside that copy as large as the diagram's; small text
in the zoomed monitor is unreadable. Reference a group that is itself visible (`#agents`
inside a faded `#agentsLayer`): a `<use>` copies the referenced element's own `opacity`. The
progress bar and caption blur are added by the tool.

**Opening and closing pictures come from a scene library** (`scripts/video_artifact/scenes/`,
`index.json`; owner decision, 2026-10-17: a video series must not start and end with the same
room every time). `Paper.picture('pic', box, {scene: 'board'})` fills the picture; `Paper.view(scene)`
gives the camera view onto the scene's screen; `Paper.mini(pic, 'agents', view)` places the
matching copy there; `Paper.live(pic, t)` turns clocks and moves steam. Bundled scenes:

| scene | picture | fits |
|---|---|---|
| `night-desk` | night room, monitor, desk lamp | the problem, someone working late |
| `board` | bright office, whiteboard, plant | rules, processes, agreements, summing up |
| `cafe` | morning window, laptop and coffee | "now it works", light features, a calm ending |

Pick by the topic and use a different scene (or the same one reversed) for the ending; a closing
can zoom out (`camera` with mirrored time) or wipe away (`Paper.brush(pic, t, t0, dur, {out: true})`).
A new scene is an SVG fragment with ids prefixed by its name, one `.paper-mini` group on its
screen, and a line in `index.json` with `screen: [x, y, w, h]`.

**Objects stand on supports.** Mark every prop that must rest on something with
`data-on="<support id>"` (the lamp and the monitor on the desk top, the chair on the floor, the
pot on the sill). `make.py` stops the build when a marked object's bottom is not on its support or
its centre is beside it: a lamp hanging in the air read as a mistake to the owner (V-929). The
check does not judge good placement; look at the unzoomed opening frame yourself (the chair in
front of the desk, not beside it). Working scenes: `.orchestra/tasks/V-917/demo/scene.html`,
`.orchestra/tasks/V-935/openings/openings.html`.

### Component kit (`paper-kit.js`) and pre-render linter (`scene_lint.py`)

- **Reusable light-theme SVG kit (`scripts/video_artifact/paper-kit.js`):** auto-injected on
  `window.PaperKit` by both `make.py` and `scene_lint.py` (and usable standalone via `<script>`).
  Every helper is pure in `t` and auto-measures real SVG text bboxes so labels never clip:
  `AutoPill`, `FormulaBox`, `Callout`, `StepHeader`, `FocusGroup`/`FocusLayout` (enforces the
  single-point-of-focus rule by dimming inactive zones to ~0.22), `Chart2D`/`LineChart`,
  `Histogram`, `PixelGrid`, and `LayerGraph` (green positive / red negative weighted edges with
  `focusNode`/`focusEdge` single-node zoom).
- **Pre-render lint before spending TTS/render time (`scripts/video_artifact/scene_lint.py`):**
  run a single 5–10 s headless Chromium pass with synthetic durations (`0` TTS credits):
  ```sh
  uv run --frozen python scripts/video_artifact/scene_lint.py scene.html --out <folder>
  ```
  Checks `STEPS`/speech validation, JS/console errors, `P.seek(t)` determinism (forward vs backward
  re-seek), 1-line `.cap` wrap/overflow, SVG `viewBox` bounds, visible text-vs-text collisions,
  text-overflowing-backing-`<rect>`, and `Paper.supportIssues()`, and writes a labeled
  `<name>-lint-contact.png` (red border on failed steps). Pass `--json` for structured output,
  `--contact-sheet PATH` for an explicit sheet path, or `--strict-warnings` to fail on warnings.

## Second engine: Manim

Manim is the library used by 3Blue1Brown. Grant works on ManimGL; use Community Edition
(ManimCE 0.20.1, MIT), which is more stable and documented at docs.manim.community. A scene is a
Python class, Cairo renders frames, and Manim writes the video.

**What to choose.** Use animated HTML scenes for diagrams, flow diagrams, tables, text, and
existing HTML artifacts; they are fast to edit and can capture any frame. Use Manim for mathematics and data in
motion: axes and function plots (`Axes`, `plot`), drawn curves (`Create`), changing numbers
(`ValueTracker` + `always_redraw`), shape transformations (`Transform`), polar/radial charts,
and LaTeX formulas with substituted values. Choose Manim for smooth morphing and growing charts.

**Scene:** a `.py` file with one `VoiceScene` subclass from
`scripts/video_artifact/manim_voice.py` (beside `make.py`). The contract is the same as the
HTML scene: `STEPS` with `t`/`say`/`sub`/`hold`, and the same `say` rules. Each step is a
`with self.step(i):` block containing ordinary `self.play(...)`. Set animation durations as
fractions of the remaining step, `run_time=self.left() * 0.4`, so phrase and rate changes stay
synchronized; overrunning a step stops the build with a clear error. `VoiceScene` draws heading
and subtitles; style comes from its constants and `text()` (`BLUE_`, `GOLD_`, `PANEL`). `VoiceScene`
uses `MovingCameraScene`; its palette and font follow `--theme` (paper: Manrope on `#f6f7f9`
with the paper colors in `BLUE_`/`GOLD_`/`FG`; dark: CMU Serif on black, OFL fonts in `fonts/`);
captions wrap by measured width and an unknown font name fails the build; subclasses may override
`TEXT_FONT` and `BACKGROUND_COLOR`, or call `self.text(..., font="CMU Serif")`. Minimal example:

```python
from manim import *
from manim_voice import BLUE_, GOLD_, VoiceScene, text

class Growth(VoiceScene):
    STEPS = [
        {"t": "Growth", "say": "Квадрат растёт быстрее прямой.", "sub": "x² grows faster than x"},
        {"t": "Result", "say": "После единицы парабола уходит вверх.", "hold": 1.5},
    ]

    def construct(self):
        ax = Axes(x_range=[0, 3, 1], y_range=[0, 9, 3], x_length=7, y_length=4.5)
        with self.step(0):
            self.play(Create(ax), run_time=self.left() * 0.3)
            self.play(Create(ax.plot(lambda x: x, color=BLUE_)),
                      Create(ax.plot(lambda x: x * x, color=GOLD_)), run_time=self.left() * 0.6)
        with self.step(1):
            self.play(Indicate(text("x > 1", 30).next_to(ax, UP)), run_time=self.left() * 0.5)
```

Build with `make.py scene.py --out <folder>`; the engine is selected by extension. Preview
early with `--preview-step N` or `--preview-range A:B`; it writes a contact sheet without loading
TTS. Send that draft to the owner before starting the full build. Run
`--timing-only` next: voice durations and statically supported animation lengths are checked
before frames render; unsupported scenes use Manim `--dry_run`. Fix timing/layout issues, then build
the full video. Build output reports voice/frame/step counts and ETA; builds default to a
per-`--out`-directory lock so independent videos render in parallel safely (pass `--global-lock`
to serialize on one host-wide lock).

**Formulas are LaTeX.** `MathTex` (math) and `Tex` (text with `$…$`) render through TeX and look
like textbook typesetting. `manim_voice` puts the project's TinyTeX on PATH and installs a
Cyrillic-capable template, so `\text{запись}` and Russian `Tex` work. Split formulas into parts
so they can be colored, bracketed, and transformed when numbers are substituted:

```python
f = MathTex(r"\Delta q", r"\approx", r"0{,}6", r"\cdot", r"W", font_size=64)
f[4].set_color(GOLD_)
note = Brace(f[2:5], DOWN)
g = MathTex(r"\Delta q", r"\approx", r"0{,}6", r"\cdot", r"0{,}362")
self.play(TransformMatchingTex(f, g), run_time=self.left() * 0.4)
```

Use `0{,}6` for a decimal comma; without braces TeX adds space after the comma. The first
formula in a build compiles in ~1–2 s, then `media/Tex` is cached. For `latex error converting to
dvi`, read the `!` line in the indicated `.log`: usually a missing package (`tlmgr install
<package>`, see Environment) or an unescaped `%`/`&` in `Tex`. Formula example:
`.orchestra/tasks/V-685/compact55.py`. Frame is 14.2×8 units centered at (0, 0); subtitles use
about one unit below and heading is upper-left: keep objects in y ∈ [−2.6, 3].

## Vertical 9:16 (Shorts, Reels, VK Клипы), opt-in

`make.py scene.html --out DIR --format vertical --hook "Claim with a number"` renders 1080×1920
(CSS 720×1280); without `--format` nothing changes (1920×1080). Design the scene for the tall
frame, do not crop a 16:9 one:
- The stage gets about 720×728 CSS px and the caption sits above the platform UI, so stack
  diagrams in a column (rows of full-width cards, vertical flows, big numbers left, labels right)
  and write at font-size 30+ in SVG units. Keep `viewBox` 720 wide: `viewBox="0 0 720 720"`, or reuse
  the painted scenes, which live in 1280-wide world coordinates, with `viewBox="280 0 720 720"`
  (the strip around the monitor, x 280…1000; picture box `{x: 280, y: 20, w: 720, h: 600}`).
- Captions are 38 px (57 px in the video), up to four lines. The build fails when any caption or
  the hook leaves the safe area (x 120…960, y 250…1580 in video pixels), so shorten `sub` text.
- `--hook` is a short on-screen claim with a digit (refused without one), shown over the first
  2.6 s, before the voice has told the story: the first frame is the claim, not the painting.
  Numbers are tinted. Prefer a statement with a number ("Night request answered in 40 seconds").
- Aim for 45–60 s and 8–10 steps (V-947: best reach at that length). The contact sheet is six
  frames per row. Manim: `--format vertical` renders `-r 1080,1920` (frame 4.5×8 Manim units), and
  `wrap_caption` follows the narrow width; lay the scene out for that frame yourself.

## Build

Run from the repository root with the project environment, outside the platform cgroup (Chromium
frame writers need ~2 GB; ElevenLabs needs no local model). Pass the Deepgram key through stdin so it
does not appear in the command line; `ELEVENLABS_API_KEY` comes from the root `.env` or the
environment and is never written on the command line:

```
printf '%s\n' "$DEEPGRAM_API_KEY" | ssh -o BatchMode=yes kesha@localhost \
  'read -r K; cd <repository root> && DEEPGRAM_API_KEY=$K uv run --frozen python \
   scripts/video_artifact/make.py <scene.html or scene.py> --out <folder>'
```

Add `--lang en` for an English scene. Always use `bg_create(type="run")`: a 69 s video took 9.5 min
(six parallel Chromium frame writers via `--jobs`; one thread took 25 min). `--tts-only` runs speech
validation, synthesizes TTS and writes `<name>.timing.json` with zero Chromium/frame rendering;
`--stills` skips video and produces phrase timing/contact sheets (it synthesizes); `--timing-only`
checks phrase and animation lengths without launching Chromium or rendering frames (it synthesizes
too); `--check-only` checks an existing MP4 against the matching `<name>.timing.json` and generates
no speech. Builds lock per `--out` directory by default (safe parallel renders across distinct
`--out` folders; `--global-lock` restores a single shared lock). `--rate` defaults to 1.0; the
pauses the tool adds scale with it, `hold` and explicit `[sec]` do not.

### Local engines (explicit choice only)

`--tts-engine tera|vosk|kokoro` selects a local engine; it is a deliberate choice, never a fallback
for a failed ElevenLabs request. Their environments and rules are unchanged and apply only to them:
- **Tera** (Russian): `--voice m1|m5|f1|f2` (`m1` default, `f2` the alternate female voice). Tera
  expands numbers but not their grammatical case (`в 2026 году` becomes «две тысячи двадцать шесть
  году»): write Russian numbers as words with the required case, and Latin names as Cyrillic
  pronunciation («Дип Инфра»). Each sentence is synthesized whole, so the model intonates commas,
  colons and dashes; between sentences the tool adds the missing silence up to 0.42 s divided by
  `--rate`; a sentence of three vowels or fewer is glued to the next one. `--rate` maps to Tera's
  inverse `duration_scale`. The weights have no declared license; check
  [the model-license discussion](https://huggingface.co/TeraSpace/TeraTTSv2/discussions/1) before
  public or commercial use.
- **Vosk** (Russian): `--speaker 0..4` (1 default; 0–2 female, 3–4 male), its own RUAccent worker.
- **Kokoro** (English): `--lang en --tts-engine kokoro --voice af_heart|am_michael`; rejects Cyrillic.
- **Stress** (these engines only; ElevenLabs needs none). Tera applies its bundled RUAccent-derived
  stress pass; to correct a word put `+` before the stressed vowel (`лим+ита`): a manual marker wins
  for that word, the other words are still stressed automatically. `--stress-only` prints the
  normalized text without synthesis and warns when more than two numerals are consecutive (it refuses
  to run for ElevenLabs); `--no-stress` disables automatic stress but keeps manual markers. If Tera's
  stress pass or the Vosk RUAccent worker fails to load, stop and report the broken environment; do
  not use `--no-stress` as a workaround and do not replace automatic stress with hand-marking.

**Stress dictionary and homograph gate** (Tera/Vosk only; `scripts/video_artifact/stress_ru.json`, V-935). The
automatic pass marks words one at a time and cannot see meaning: in V-929 it said «ход+а» for
«хо́да», «ст+оит» in «блок сто́ит в конце» and «з+амка» for the lock «замка́». `fixed` words are
corrected before synthesis automatically; a word from `homographs` without a manual `+` stops the
build with the step number. Every Tera build writes `<name>.stress.txt` next to the video. When
you hear or find a new mistake, add the word to `fixed` (one stress for every meaning) or
`homographs` (stress depends on meaning).

**Check stress yourself before the build (Tera/Vosk only).** Automatic stress can make mistakes: in V-696 RUAccent marked
«посл+е» instead of «по́сле» once in five edits. The owner hears every such word. Before a full
build, run `make.py scene.html --out <folder> --stress-only`. Read every phrase in the output
(also `<folder>/<name>.stress.txt`) and check every `+`
against Russian pronunciation. Pay attention to homographs («за́мок/замо́к», «уже́»), loanwords,
terms («репозито́рий», «оркестра́тор»), and names. Fix likely errors manually in scene `say` with
`+`; repeat `--stress-only` until every `+` is correct, then build. Report the words changed.

Output: `<name>.mp4`, `<name>.timing.json`, `<name>-contact.png` (last frame of each step), and
`<name>.check.json` (Deepgram nova-2 recognition per phrase and its start offset from the plan).

## Sound layer

**A quiet music bed plays under the voice by default**: the first `bed` default of the sound
kit (`bed/fs-254856-long-ambient-pad`, "Long Ambient Pad" by indigo.cloud, CC0, Freesound
254856, first 2 s trimmed because it fades in). It loops with a crossfade and ducks during
speech. `--music path` uses any audio file (yours, generated, or someone else's); `--music-source` and
`--music-license` are optional notes for the credits side file. `--no-music` builds voice only
(then without events). For a sound-enabled step,
declare real actions in `STEPS` as `events: [{id, at, sound, weight, visual}]`. `at` is seconds
from that step's start; `sound` is a picked kit id or layer expression, `weight` is `support` or
`hero`, and `visual` is `cut`, `move`, `land`, or `appear` only when the picture has that motion.
`make.py` maps the event through `timing.json` to its exact frame/time; never type frame numbers.
Events play over the bed; `--no-music` with events is rejected. Cues may be kit recordings, any
file you choose, or generated `synth:pluck` / `synth:bell` accents. Basis (owner decision,
2026-10-18): our videos are personal use only and never shown publicly, so no license
restriction applies to music or effects and nothing is credited on the video. A best-effort side
note `<name>.credits.md` lists the music and the kit recordings used; it never blocks a build.

Install the kit only at `~/.local/share/orchestra-sfx/` with `uv run --script
scripts/video_artifact/sound/sfx.py kit`. Review candidates with `sfx.py browse --type <type>
--like "<material, weight, mood>"`; look in the CC0 kit first, then `search` Openverse (any
license and source by default; `--source jamendo` for music, `--license cc0` to narrow) and `add`
what you pick. Inspect the chosen recordings' waveform and spectrogram. Do not call a sound good: report
the measured `qa.py` checks and leave the final ear check to a person. To make that check
targeted, `qa.py` writes `<name>.sound/ear-check/` from the encoded MP4: a frame just before and
just after every event (`<id>-before.png`, `<id>-after.png`) and `ear-check.md` with at most five
timestamps for headphones (hero events and the sharpest music duck), each with a reason. Hand that
folder to the owner with the video. The
sound scripts and MIT attribution are in `scripts/video_artifact/sound/`; downloaded sounds and
their `CREDITS.md` stay in the external kit directory. `make.py` runs sound QA automatically.

## Check before sending

- Open the contact sheet and inspect every frame: nothing is clipped or overlaid, the step result
  is visible, text is readable, and each frame keeps strictly ONE active focal zone (no formula or
  calculation duplicated across side card, bottom banner and subtitles; inactive elements dimmed).
  Inspect a doubtful `frames/<name>/stepNN.png` at full size.
- The build prints a short `check.json`. `onset_offset_max_abs_s` is where phrase audio actually
  begins in the MP4 versus the plan; it must be ≤ 0.1 s. `offset_s` is the first recognized-word
  start: ±0.3 s is normal; one large negative after a pause can be a Deepgram artifact stretching
  the first word into silence when audio started on time. `recall` is the share of phrase words
  found in recognition (from `say` or `sub`; Deepgram writes numbers as digits and names in
  Latin). Below 0.85, or a missing name/key word, means unclear synthesis: rephrase. A number
  written differently («два» → «2») is not a problem. Recognition does not score intonation.
- Send inline video with `send_file(path=path_to_mp4)`. Omit `event_id` on ordinary sends.
  Reuse the same `event_id` and inputs only when retrying an ambiguous send.
- **Continuous skill feedback loop (owner decision, 2026-12-10):** after every owner video review,
  immediately log concrete "what worked / what confused" findings in the project's local video rules
  and escalate universal lessons into the global `explainer-craft` and `video-artifact` skills.

## Environment (already on VPS; restore if missing)

ElevenLabs needs the project dependencies (`uv sync --frozen`: `httpx`, `python-dotenv`, Playwright),
`ffmpeg` and `ELEVENLABS_API_KEY` in the environment or the root `.env`; no local TTS model.

### Local engine environments (only for an explicit `--tts-engine`)

TeraTTSv2 uses local CPU ONNX inference; the distilled sampler needs about 0.4 GB of weights.
The app pins revision `f05ea799094571a3553904a555df3834fb0b963b`, defaults to `ru_m1`, and loads
one model with six ONNX threads for two concurrent phrase workers. Model/code cache stays under
`~/.local/share/orchestra-tts/tera/`; once installed, synthesis uses local files only. Install an
isolated environment and fetch the pinned assets (including bundled Russian stress assets, but
excluding the unused teacher sampler):

```sh
T=~/.local/share/orchestra-tts/tera
uv venv --python 3.12 "$T/venv"
uv pip install --python "$T/venv/bin/python" torch==2.14.1 --index-url https://download.pytorch.org/whl/cpu
uv pip install --python "$T/venv/bin/python" transformers==4.57.1 onnxruntime==1.23.2 \
  huggingface_hub==0.36.0 num2words==0.5.14 numpy
"$T/venv/bin/python" -c 'from pathlib import Path; from huggingface_hub import snapshot_download; p=snapshot_download(repo_id="TeraSpace/TeraTTSv2", revision="f05ea799094571a3553904a555df3834fb0b963b", cache_dir=str(Path.home()/".local/share/orchestra-tts/tera/hub"), allow_patterns=["README.md","config.json","configuration_teratts.py","modeling_teratts.py","teratts.py","teratts_ruaccent.py","RUACCENT_NOTICE.txt","unicode_indexer.json","models/duration_predictor.onnx","models/sampler_distilled_cfg3_8step.onnx","models/text_encoder.onnx","models/vocoder.onnx","styles/ru_m1/*","styles/ru_m5/*","styles/ru_f1/*","styles/ru_f2/*","ruaccent/**"]); print(p)'
```

Set `ORCHESTRA_TERA_HOME` or `ORCHESTRA_TERA_PYTHON` only when using a different default path.
Vosk remains in `~/.local/share/orchestra-tts/` (`venv` with `vosk-tts` and
`vosk-model-tts-ru-0.9-multi`, Apache 2.0); see `.orchestra/tasks/V-681/report.md`.

English voice: `~/.local/share/orchestra-tts/en/` (`ORCHESTRA_TTS_EN_HOME`), with `kokoro-onnx`
(MIT), `soundfile`, `kokoro-v1.0.onnx` (310 MB), and `voices-v1.0.bin` (28 MB; Kokoro-82M,
Apache 2.0) from `thewh1teagle/kokoro-onnx` release `model-files-v1.0`. Install:

```
D=~/.local/share/orchestra-tts/en; mkdir -p $D && cd $D && uv venv --python 3.12 venv
uv pip install --python venv/bin/python kokoro-onnx soundfile
for f in kokoro-v1.0.onnx voices-v1.0.bin; do curl -sSfL --retry 5 -o $f \
  https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/$f; done
```

`~/.local/share/orchestra-manim/`: micromamba in `bin/`, `env/` with Python 3.12 and ManimCE
0.20.1 from conda-forge (Cairo, Pango, and ffmpeg included; apt/root unnecessary). The path is
`ORCHESTRA_MANIM_HOME`; if missing:

```
mkdir -p ~/.local/share/orchestra-manim/bin && cd ~/.local/share/orchestra-manim
curl -sSfL https://micro.mamba.pm/api/micromamba/linux-64/latest | tar -xj -C . bin/micromamba
MAMBA_ROOT_PREFIX=$PWD/mamba ./bin/micromamba create -y -p $PWD/env -c conda-forge python=3.12 manim=0.20.1
./env/bin/manim --version
```

This takes ~2 min and ~0.5 GB. On macOS/Windows use that platform's micromamba build instead of
`linux-64` (mamba.readthedocs.io); the rest is the same.

TinyTeX for `MathTex`/`Tex`: TeX Live 2026, 220 MB, in `~/.local/share/orchestra-manim/tex/`, no
apt/root. `manim_voice` uses it through `ORCHESTRA_MANIM_HOME`; if absent, it uses system `latex`
(the VPS has TeX Live 2023 from apt too). If neither exists:

```
cd ~/.local/share/orchestra-manim
curl -sSfL --retry 5 --retry-all-errors -o /tmp/tinytex.tar.xz \
  https://github.com/rstudio/tinytex-releases/releases/download/v2026.10/TinyTeX-1-linux-x86_64-v2026.10.tar.xz
mkdir tex-unpack && tar -xJf /tmp/tinytex.tar.xz -C tex-unpack && mv tex-unpack/.TinyTeX tex && rmdir tex-unpack
tex/bin/x86_64-linux/tlmgr install standalone preview dvisvgm babel-english babel-russian cyrillic lh \
  doublestroke setspace rsfs relsize ragged2e microtype wasysym physics jknapltx wasy mathastext
```

This takes ~1 min. Latest releases are at `rstudio/tinytex-releases`; GitHub can return 503, so
use `--retry`. Install another package with `tex/bin/x86_64-linux/tlmgr install <name>`. Installer
script and log: `.orchestra/tasks/V-685/install-tex.sh`.

### Chromium on Ubuntu 26.04

HTML builds need a Playwright browser. On Ubuntu 26.04, project Playwright 1.60.0 ends with
`Playwright does not support chromium on ubuntu26.04-x64`; Playwright 1.61.0 adds support. Keep
the project lockfile intact by using a separate environment and that Python for `make.py`; the calling
environment needs Playwright plus `httpx` and `python-dotenv` (`make.py` imports the ElevenLabs
client), while the local TTS engines and Manim stay in theirs:

```
P=~/.local/share/orchestra-playwright
uv venv --python 3.12 "$P"
uv pip install --python "$P/bin/python" playwright==1.61.0 httpx python-dotenv
PLAYWRIGHT_BROWSERS_PATH=/mnt/data/orchestra-playwright \
  "$P/bin/python" -m playwright install chromium
PLAYWRIGHT_BROWSERS_PATH=/mnt/data/orchestra-playwright \
  "$P/bin/python" scripts/video_artifact/make.py scene.html --out video   # from the repository root
```

If `/mnt/data` is unavailable or lacks space, choose another storage location for
`PLAYWRIGHT_BROWSERS_PATH`; the browser directory may occupy hundreds of megabytes.
