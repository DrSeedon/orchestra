# V-1326 — dashboard polish (4 live flaws from V-1322)

## Changes
- **One left sidebar**: `#orch-sidebar` now holds tabs `Проекты | Инфо | Файлы | Задачи | Задания` (old second column `#file-panel` moved inside, resize handle removed), 280px, collapsible via `☰`. `🎼 Orchestra` title sits next to `☰` in the top strip; duplicated sidebar header and `«` removed. Default tab = Projects (orchestrator list + `+ Новый`).
- **Settings popover**: footer = `активных: N` + one `⚙ Настройки ▾` (`position:fixed`, z-index 9999, flips above, clamped). Rows with icon + label: Язык, Режим просмотра (+ «Только ответы ИИ»), Каталог моделей, Аналитика, Профили Claude (owner), Статус прокси, Обновить (перезапуск сервера), Профиль, Выход. All original element IDs/handlers kept; clicking a row label proxies to the original button.
- **Действия ▾**: `position:fixed`, placed by `getBoundingClientRect()`, clamped to `[8, innerWidth-width-8]`, z-index 9999, min-width 280.
- **Usage popovers**: `ⓘ` and the 3-column dump removed from UI. Gemini and Claude/3P buckets inside the Antigravity chip, plus Codex, Claude, Grok, OpenRouter chips each open one single-provider card (≈520px, anchored under the chip, clamped) with that provider's metrics (5h/7d windows, reset, pace, gate) + its quota-lines chart (`gemini`, `3p`, `codex`, `claude` panels). Toggle on same chip / outside click / Escape. Gate chip keeps its compact rules card. `window.openUsageOverview()` keeps the all-provider view for programmatic/tests only.
- Chart note: the quota-lines chart is the existing 7d pool timeline + threshold chart filtered to the provider; 5h appears in the metrics and history sparklines, not as a separate 5h chart.

## Tests
- New `tests/test_v1326_dashboard_polish.py`: 8 passed (single sidebar/title/footer/collapse, settings popover bbox, actions menu bbox+hit-testing at 1440/1100/800, per-chip single-provider+chart, narrow clamp).
- Updated legacy tests that used `#usage-info-btn`, `#sidebar-collapse`, header controls now in the popover.
- Run (7 usage/i18n files + test_frontend.py): 22 failed before my test fixes; 17 of these fail identically on a clean `git archive HEAD` copy (pre-existing: tool-result/history/image tests). After fixing 4 of mine (restart x2, tool-view-mode, sidebar), remaining mine-vs-base difference: `test_codex_view_image_retries_after_initial_load_failure` passes on the /tmp base copy but fails in this worktree (`/api/files/raw` image from `docs/dashboard-real.png`; same family as the other pre-existing image failures — path/sandbox dependent, not touched by this change; not proven).
- `node --check` OK on usage.js, layout.js, app.js, quota-lines.js, i18n.js. Env needed GIT_AUTHOR_*/COMMITTER_* vars for the fixture server.
- Screenshots (1440x900): 01–04 PNG in this directory (inspected: no clipping).

## Not activated
Static assets on disk only; no deploy/restart done.
