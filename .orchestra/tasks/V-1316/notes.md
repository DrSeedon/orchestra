# V-1316: Telegram `/gemini` and `/codex` model switch commands

## Summary
- Added `/gemini` (`antigravity/gemini-4-neon-medium`) and `/codex` (`gpt-6.2-sol`) commands in `app/tg_bridge.py` (`handle_model_switch`), registered before `handle_group_message`.
- Supports case-insensitive commands and `@<bot>` mentions; ignores mentions addressed to a different bot username when `bot.me().username` is known.
- Restricts execution strictly to the primary Orchestra group (`msg.chat.id == config["group_id"]`) and its Telegram `creator` (`_is_primary_group_owner`); mirrors, foreign chats, non-creators, bots, `sender_chat`, and `get_chat_member` failures fail closed with a refusal reply and do not forward the command to the agent.
- Uses the standard model-switch path: `mutating_admission_open()` check, `_resolve_orch(msg)` (which loads unloaded/hibernated sessions via `_manager.ensure_loaded_any`), `resolve_model`, `MODELS`, `ensure_hub_worker_allowed`, `ensure_dashboard_visible`, `session.change_model(new_model)`, optional `tg_topic` preservation for former-argon workers, `tg_topic_updater`, and `quota_queue.release_waiting()`.
- Short-circuits with an informational reply if the session is already on the requested model; catches validation errors, `running`/`compacting`/handoff refusals, and exceptions from `change_model` without crashing the bridge.
- Verified `set_my_commands` and `/help` are not present in `app/tg_bridge.py` or elsewhere in `app/`.

## Verification
- `.venv/bin/pytest tests/test_tg_bridge_model_switch.py -v` — 24 passed.
- `uv run --frozen python -m pytest tests/test_tg_bridge_model_switch.py tests/test_tg_bridge.py tests/test_tg_bridge_instance_guard.py tests/test_tg_project_channels.py tests/test_change_model_unloaded.py -q` — 273 passed, 5 skipped (pre-existing skips in `tests/test_tg_bridge.py`).
