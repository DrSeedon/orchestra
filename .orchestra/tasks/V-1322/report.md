# V-1322 report

Changes (app/static, app/templates, tests only):
- Left collapsible sidebar (`#orch-sidebar`): orchestrator list, `+`, global controls (stats, lang, catalog, status, analytics, view mode, restart, user, logout). Collapse state persisted in localStorage (`orchestra_sidebar_collapsed`); auto-collapsed under 1200px. Right panel toggle (`#inspector-toggle`, `orchestra_inspector_collapsed`). Top row reduced to a 34px strip. Info/Files/Tasks/Jobs tabs: sentence-case sans pills.
- Right session panel: one `Actions ▾` dropdown (icon + label + 1-line description); original button IDs/handlers kept.
- Quota chips in `#usage-bar` are clickable (hover glow, keyboard), open the usage popover focused on that provider, with that provider's 7d/5h chart embedded. Gate chip inline after OpenRouter opens the allowance-rule popover (`#quota-lines` is now a hidden host, no separate row). Gate chip no longer falls to "no data" on degraded connection or one failed refresh (keeps last good quota map; shows `gate: ok` / `workers stopped`).
- "AI replies only" toggle moved next to the view-mode toggle in sidebar controls.
- Bug A: API timeout 2s→5s, heartbeat 2s→8s, slow-timeout banner needs 3 consecutive failures (ignored on hidden tab), SSE banner after 3 consecutive errors.
- Bug B: no `location.reload` exists in connection flow (only language switch). The "self restart" was recovery re-render triggered by a first-visit/`recentFirstStart` heuristic and repeated generation changes; removed first-visit trigger, added 30s cooldown.

Verification: node --check OK on all JS. tests/test_frontend.py + i18n/usage/tailwind suites: 17 failures identical to baseline HEAD (pre-existing, verified on a clean HEAD copy); 7 new v1322 tests pass. Screenshots: desktop-1440.png, collapsed-sidebar-1440.png.
Not covered: per-chip split of Gemini vs 3P (single Antigravity chip shows both pools); live Windows/real-server check.
