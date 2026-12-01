## 6. Vertical Reels / Shorts (`9:16`, `1080×1920`): Scenario & Storyboard Canon

Every vertical Reel / Short in `content-factory` MUST strictly follow the `explainer-craft` dramaturgy and visual rules below. **Never dump internal project telemetry or ungrounded benchmark scores on a cold audience.**

### 6.1. Six-Act Dramaturgy of a Reel (`45–60 s`, `8–10 STEPS`)

1. **Act 1 — Signature Opening (`night-desk`) + Personal Viewer Pain (`0–4 s`):**
   - Visual: Signature atmospheric header card (`night-desk`: midnight coding desk, warm lamp, coffee mug, dual monitors) + bold hook headline.
   - Voice: Hit a pain every viewer has felt personally (e.g., *"Why does asking ONE 'smartest' neural network to fix 10 lines of code end with 5 pages of polite water and a broken project?"* or *"Why in 99% of survival games do you chop a pine tree by clicking a health bar until it vanishes into thin air?"*).
   - **Strict Ban:** Zero internal jargon, zero model version dumps, zero benchmark numbers in the hook.

2. **Act 2 — The Skeptic Enters (`4–9 s`):**
   - Visual: The **Skeptic character** (round face, glasses, raised eyebrow, static SVG arc mouth — **never** animate the mouth with a sine wave!) steps in with a speech bubble.
   - Voice: The Skeptic voices the viewer's exact naive belief (*"Wait — just buy the most expensive flagship model and use it for everything!"* or *"Wait — why calculate real physics for a tree if a health bar works?"*).

3. **Act 3 — Everyday Analogy & The Essence on Fingers (`9–22 s`):**
   - Visual: Clear visual metaphor with **brand-new custom illustrations** (`imagegen`) or **real 3D engine footage** + animated SVG cause-and-effect diagram.
   - Voice: Explain **HOW and WHY** the mechanism works on fingers, using ONE concrete through-example:
     - *For AI models / multi-agent reels:* Explain the **essence of how different AI brains are trained**. Model Type A is a **"Talkative Writer-Philosopher"** (trained to sound smart and polite; writes 5,000 words of water, invents non-existent functions to please you, and burns budget). Model Type B is a **"Dry Surgeon-Coder"** (zero small talk, zero hallucinations, cuts exactly 20 lines of code by spec, 10× cheaper). Model Type C is a **"Heavy Math Professor"** (slow and expensive, called only when you hit a wall with physics, math, or a deep bug).
     - *For game dev / Поляна POLUS reels:* Show ONE real axe blow (`150 J`) in the **real Godot 4.7.2 3D engine**: pine across the grain holds `10 J/cm³` (`15 cm³` cut), while along the grain it splits `13×` easier (`192 cm³` flying woodchips = `207 cm³` real notch). Show the real 3D notch growing, the trunk tilting at `2°`, and `526 kg` of pine crashing down at `75%` diameter!

4. **Act 4 — The Trap / Contrast on the Same Through-Example (`22–34 s`):**
   - Show what happens when you violate the principle on the **exact same task** (e.g., putting the "Talkative Writer" on production code vs splitting the work; or hitting granite `750 J/cm³` head-on in the middle of a boulder where `150 J` leaves `0.2 cm³` dust vs striking `25 cm` from a free edge where `13 J` cleaves off a `3.7 L` slab!).
   - **Rule of Numbers:** Every single number on screen MUST be born from this through-example (`150 J → 15 cm³ + 192 cm³`, or `1 task → 5,000 words of water vs 20 exact lines`). Never throw raw benchmark scores (`26/40`, `GPQA 96.4%`, `IOI 100%`) out of nowhere!

5. **Act 5 — The Working System / Payoff (`34–46 s`):**
   - Show the complete working architecture or live gameplay payoff:
     - *In AI reels:* The 3-role studio pipeline (**Architect-Visionary** with 1M context & native eyes → **Dry Surgeon-Coder** writing 90% of code → **Math Special Forces** on hard science/bugs).
     - *In POLUS reels:* Real 3D gameplay across the `76.7 × 71.1 km` Krasnoyarsk terrain in Godot 4.7.2 (`3.6M` pines at `119+ FPS`, real Yenisei hydrology).

6. **Act 6 — Signature Closing (`cafe`) + Provocative Question + CTA (`46–55 s`):**
   - Visual: Warm atmospheric closing card (`cafe`: morning sunlit cafe, laptop, latte, notebook) + large Telegram CTA badge `@seedon_ru` (`t.me/seedon_ru` — **never** write personal `@DrSeedon` in Reels!).
   - Voice: Ask a sharp question for comments + clear voice CTA (*"забирайте в нашем Телеграм-канале Сидон — ссылка в шапке профиля!"*).

### 6.2. Non-Negotiable Visual Rules for Reels

1. **100% Brand-New Unique Illustrations per Video (`imagegen`):**
   - **NEVER reuse generated illustrations (`assets/*.png`) from previous Reels!** Reusing the same 4 robot cards across different videos looks cheap and breaks visual storytelling. Every new Reel must generate its own dedicated set of illustrations tailored to its specific metaphors and steps.
2. **Game Reels (`Поляна POLUS`, etc.) = ONLY REAL 3D Gameplay from Godot 4.7.2:**
   - **NEVER build fake Three.js / Canvas / WebGL "simulations" pretending to be the game!**
   - Always capture and embed **real 3D gameplay videos and screenshots directly from the Godot 4.7.2 game** (`/home/kesha/hub-projects/polus`, captured headlessly or with a hidden no-focus window per `polus/AGENTS.md`) combined with clean `explainer-craft` overlays (like the canonical reference `/home/kesha/hub-projects/polus/.orchestra/tasks/57/video/scene.mp4`).
3. **Word-by-Word Running Karaoke Highlight (`#facc15`):**
   - Bottom subtitle bar must synchronize word highlights (`<span class="w" data-w="i">`) to the real spoken duration in `out/<name>.timing.json`, with no orphan punctuation marks wrapped on a new line.
4. **Strict 3-Stage Pipeline (`AGENTS.md` §5):**
   - Stage 1: Scenario & storyboard check against this checklist.
   - Stage 2: Visual scene assembly with unique illustrations / real 3D gameplay + visual verification via `read_file`.
   - Stage 3: Final ElevenLabs `eleven_v4_turbo` synthesis (`rate 1.12`) after visual approval.
