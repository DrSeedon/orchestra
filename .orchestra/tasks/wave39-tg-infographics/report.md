# Wave 39 — Telegram infographics

Scope: isolated worktree wave39-tg-infographics from 1ef7066c6 on VPS. No remote push, service restart or live Telegram delivery.

- Pipeline: tg-metrics-charts is a default skill with a native Markdown entrypoint and executable Chromium renderer.
- Injector: references and scripts use the same tracked-file checks, symlink guards, atomic copy with preserved execute bits, and info/exclude handling.
- MCP: flat pipeline entrypoints expose sibling sidecars. Search, get and skill://tg-metrics-charts verified through MCP.
- Telegram: the durable [HH:MM TG] marker is added before live delivery or restart buffering. Dashboard and Telegram display strip the generated prefix with the existing provenance/timestamp behavior.
- Prompts: routing to send_chart or PNG cards, visual verification and clean captions.

## Validation

Imported app: /home/kesha/orchestra-worktrees/wave39-tg-infographics/app/__init__.py.
Python and pytest: /home/kesha/orchestra/.venv/bin/.

- 436 passed: default pipeline, prompting, local delegation prompts, unified HTML skill, HTML scaffold extraction 1080, MCP Wave 37, all test_tg_bridge*.py and test_user_message_display*.py.
- 193 passed: full test_manager.py and test_message_provenance_migration_433.py. Initial run had one failure from the retired hub-gpt-6.1-sol fixture in the single-flight test; updated only that fixture to hub-gpt-6.2-sol and repeated the whole group.
- 2 passed, 144 deselected: test_frontend.py user-message display for both timestamp formats.
- Instruction contract PASS. Pipeline skill strict-ops audit: 11 skills, 100% Gotchas, zero errors, warnings or drifts.
- Live Playwright smoke on VPS: valid PNG 2160×2422, 88,732 bytes, non-uniform pixels and PIL verification. Missing input exit 1. Retry produced the same dimensions and size. No browser PIDs remained in the smoke SSH session after any of the three runs. An initial global PID comparison observed an unrelated concurrent browser; the follow-up isolated the session cgroup. Temporary smoke files removed.

The renderer and test MCP calls were local. Real bot delivery and production activation are pending owner/orchestrator integration.
