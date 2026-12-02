# V-1320 — Refresh & Beautify Top Quota Bar

## Summary of Changes

1. **Exact provider order in `#usage-bar` (and tooltip details)**:
   - **1st: Antigravity** — vibrant electric sky-cyan brand badge (`--provider-google-antigravity: #38bdf8`), replacing dull muted gray.
     - **Removed `Argon` completely** from `_antigravityUsageBuckets()`, compact top bar, tooltip details, sparkline history filter/palette, and skipped retired `antigravity_argon` without live telemetry in `quota-lines.js`.
     - **Shown 5h & 7d utilization + reset times clearly** in clean 44px pill progress bars inside each bucket chip, with pace-colored fills, 7d norm, and `workers paused` badge when gated.
     - **Visually separated `Claude/3P`** into its own warm Claude amber-orange chip (`--quota-antigravity-3p: #fb923c`, `.usage-agy-bucket-3p`) distinct from the sky-cyan `Gemini` chip (`--quota-antigravity-gemini: #38bdf8`, `.usage-agy-bucket-gemini`).
   - **2nd: Codex** — kept crisp green/mint accent (`--provider-openai`), 5h & 7d progress bars, norms, reset timers, and blocked pill.
   - **3rd: OpenRouter** — kept purple accent (`--provider-openrouter`), daily (`0/1000`) progress bar + reset countdown, and minute (`0/20`) counter.
   - Secondary providers (`claude`, `grok`) render after OpenRouter only when enabled.

2. **Removed `Gemini Web` from the dashboard UI**:
   - Removed `_geminiWebStatus`, `_geminiWebDot`, `_geminiWebDetails`, compact `[data-usage-compact-provider="gemini-web"]`, and tooltip `[data-usage-provider="gemini-web"]` from `app/static/js/usage.js`.
   - Removed `.gemini-web-account-pill`, `.usage-gemini-account`, `.usage-gemini-detail` from `app/static/css/design-system.css` (kept passive `:root` `--provider-gemini-web` token and `_PROVIDER_COLORS['gemini-web']` in `theme.js` so `test_frontend_provider_metadata_is_exhaustive` stays green against `app/models.py`, which is owned by V-1319).
   - Removed `s.provider === 'gemini-web'` pill wiring from `app/static/js/app.js` and Gemini Web UI strings (`Gemini Web account`, `Bound sessions`, `Last model`) from `app/static/js/i18n.js`.
   - Left `app/routes/system.py` and backend `gemini_web` harness contracts intact.

3. **Visual polish (desktop & mobile)**:
   - Unified pill/chip visual hierarchy (`box-sizing: border-box`, consistent 24px desktop chip height, provider-tinted dark glass surfaces & subtle borders, glowing 6px provider dots, tabular numbers, hairline vertical window dividers, rounded 6px pill progress tracks).
   - Clean responsive mobile layout (`@media (max-width: 620px)`): full-width stacked telemetry cards, compact `Antigravity` badge next to `#usage-info-btn`, zero horizontal overflow (`scrollWidth === clientWidth` at 390px, 1280px, 1440px, 1680px, 1920px).

## Changed Files

- `app/static/css/design-system.css`
- `app/static/css/style.css`
- `app/static/js/usage.js`
- `app/static/js/app.js`
- `app/static/js/i18n.js`
- `app/static/js/quota-lines.js`
- `tests/test_antigravity_usage_frontend.py`
- `tests/test_usage_analytics_frontend.py`
- `tests/test_grok_usage_frontend.py`

Forbidden files untouched: `app/models.py`, `app/antigravity_acp.py`, `.orchestra/pipelines/`, `app/routes/*`.

## Visual Evidence

- Before: `.orchestra/tasks/V-1320/before_desktop_1440.png`, `.orchestra/tasks/V-1320/before_mobile_390.png`
- After: `.orchestra/tasks/V-1320/after_desktop_1280.png`, `.orchestra/tasks/V-1320/after_desktop_1440.png`, `.orchestra/tasks/V-1320/after_desktop_1920.png`, `.orchestra/tasks/V-1320/after_mobile_390.png`

## Verification & Environment Notes

- **Hub copy boundary**: This isolated Hub workspace has no `.git` directory or remotes; per worker rules, `git commit`/`git push` were not executed. Orchestra imports these modified files onto `task-V-1320/quota-bar-neon-v1320` on turn completion.
- **Playwright executable note**: `.venv` Playwright looked for `chromium_headless_shell-1223`, while this host has `chromium_headless_shell-1248` cached locally. Browser tests below ran offline via `uv run --frozen python` with `TMPDIR=/tmp` pointing Playwright launch at the local `chromium_headless_shell-1248` binary and `--noconftest` (because `tests/conftest.py` imports `app.task_refs` / `app.db`, which are absent from the sparse hub bundle).
- **Exact checks run**:
  - `node --check` on `usage.js`, `app.js`, `i18n.js`, `quota-lines.js`, `theme.js`, `utils.js`: **6/6 PASS**.
  - `tests/test_antigravity_usage_frontend.py` (with module-level `app/backend_antigravity.py` skipif cleared in runner): **8/8 PASS** (including new `test_v1320_exact_provider_order_and_no_argon_or_gemini_web`).
  - `tests/test_grok_usage_frontend.py` + `tests/test_usage_history_frontend.py` + `tests/test_usage_analytics_frontend.py` (excluding 2 `dashboard.html` template checks & `app.models` import check unavailable in sparse bundle): **43/43 PASS** (2 skipped/failed only due to missing `app/templates/dashboard.html` in sparse bundle).
  - `tests/test_t344_quota_lines_browser.py` + `tests/test_hub_pool_frontend.py` + `tests/test_quota_reset_restart_1105.py` + `tests/test_i18n_formatters.py`: **44/44 PASS**.
  - Static contract check (OpenRouter bar markers, zero Gemini Web / Argon leaks in `app/static/`, CSS `--provider-*` parity with `theme.js`, 568 unique top-level JS globals) + Playwright quota-headroom/blocked-pill check: **PASS**.

## Open Risks / Follow-up on Full VPS Checkout

- After Orchestra imports onto `task-V-1320/quota-bar-neon-v1320` (full repo checkout), run full pytest on:
  `uv run --frozen python -m pytest tests/test_antigravity_usage_frontend.py tests/test_grok_usage_frontend.py tests/test_usage_analytics_frontend.py tests/test_usage_history_frontend.py tests/test_t344_quota_lines_browser.py tests/test_quota_headroom_447.py tests/test_openrouter_counter.py tests/test_static_js_globals.py -q`
  to confirm `app/templates/dashboard.html`, `app/models.py` (`test_frontend_provider_metadata_is_exhaustive`), and `tests/conftest.py` pass together with V-1319.
