# V-1321: Auto-wake cut Antigravity sessions & `restart_orchestra` MCP tool

## Summary of Changes

1. **Auto-wake cut Antigravity/Gemini sessions after server restart**
   - **`app/antigravity_acp.py` (`ensure_interactive_input`)**:
     - Added `"restart"` and `"restart_wake"` to `blocked` so user/agent/background_task callers cannot launder restart subtypes.
     - Admitted `origin="system", senders=("system",), subtype="restart"` only when `allow_child_agent=True` and SQLite `restart_cut_turns` holds a live (`status != 'archived'`) row for `target_session.id`.
     - Admitted `origin="platform", senders=("Orchestra",), subtype="restart_wake"` only when `allow_child_agent=True` and `kv["restart_orchestra_wake"]` matches `target_session.id` and `provenance.ref == wake["wake_id"]`.
     - Admitted `direct_message_recovery` alongside `direct_message` for non-orchestrator workers when backed by a verified `message_deliveries` receipt (`source_session_id` and `target_session_id`), enabling `requeue_cut_turn_steers` recovery for Antigravity workers.
     - Kept `rate_limit_retry`, `server_error_retry`, `limit_wake`, `dreaming`, and `scheduler` blocked.
   - **`app/session.py` (`_flush_pending`)**:
     - Deferred clearing `restart_cut_turns` / `restart_orchestra_wake` if the notice was queued into `_pending_acp_provenance`, acknowledging them once `_flush_pending()` actually submits the turn.

2. **`restart_orchestra(reason: str = "")` MCP tool (Orchestra-orchestrator only)**
   - **`app/db.py`**:
     - Added `RESTART_ORCHESTRA_WAKE_KEY` (`"restart_orchestra_wake"`), `save_restart_orchestra_wake`, `get_restart_orchestra_wake`, and `clear_restart_orchestra_wake`.
   - **`app/tool_scoping.py` & `app/mcp_stdio.py`**:
     - Added `"restart_orchestra"` to `_ORCHESTRATOR_ONLY_TOOLS` and registered deferred `@mcp.tool() restart_orchestra(reason: str = "")` (not in `EAGER_ORCHESTRA_TOOLS`).
     - Scoped `restart_orchestra` in `OrchestraMCP._offered_names` strictly to `ROLE == "orchestrator"`, `WORKER_NAME == "Orchestra-orchestrator"`, and `SCOPE` matching `ORCHESTRA_SCOPE` (no `app.db` import at stdio startup).
   - **`app/routes/system.py` (`restart_server`, `restart_server_route`, `_abort_restart`)**:
     - Extended `POST /api/restart` to accept optional `wake_caller` / `notify_after_restart` + `reason`, enforce `_actor(request)` + `_is_orchestra_orchestrator(actor)` whenever `x-orchestra-session-id` or `wake_caller` is present (403 otherwise), persist `kv["restart_orchestra_wake"]` before scheduling `SIGINT` via `BackgroundTasks`, and clear the marker if `_abort_restart` cancels the attempt.
   - **`app/manager.py` (`auto_resume_all`, `_inject_restart_orchestra_wake`, `_inject_restart_notice`)**:
     - Included `restart_orchestra_wake["session_id"]` in `resumable` even if `status='idle'` or `session_id IS NULL`.
     - Replaced duplicate cut-turn notice with a single `_inject_restart_orchestra_wake` delivery containing confirmation, `MainPID={os.getpid()}`, `cut_names`, and `reason` (plus `restart_notice_text` if `was_cut`), clearing `restart_orchestra_wake` and `restart_cut_turns` upon submission (preserving across `asyncio.CancelledError`).
   - **UI/Wire tool lists**:
     - Added `restart_orchestra` to `app/acp_tools.py`, `app/static/js/tool-renderers.js`, `app/static/js/chat.js`, and `tests/antigravity_tools_v1288_node.cjs`.

## Verification (`app` imported from `/home/kesha/orchestra/worktrees/home-kesha-orchestra/restart-wake-v1321/app/__init__.py`)

- `ORCHESTRA_ACP_OFFLINE=1 /home/kesha/orchestra/.venv/bin/pytest tests/test_restart_wake_v1321.py -v --timeout=10`: **7 passed** (in 6.84s).
- `ORCHESTRA_ACP_OFFLINE=1 /home/kesha/orchestra/.venv/bin/pytest tests/test_antigravity_acp_steer.py tests/test_gemini_g1_routing.py -q`: **133 passed** (in 11.78s).
- `ORCHESTRA_ACP_OFFLINE=1 /home/kesha/orchestra/.venv/bin/pytest tests/test_mcp_wave37.py tests/test_backend_harness_wave37.py tests/test_prompt_prefix_and_stack_v1110.py tests/test_restart_cut_recovery_1057.py tests/test_restart_continuation_919.py tests/test_system_restart.py tests/test_routes_surface.py -q`: **56 passed, 4 subtests passed** (in 8.51s).
- `ORCHESTRA_ACP_OFFLINE=1 /home/kesha/orchestra/.venv/bin/pytest tests/test_mcp_stdio.py -q --timeout=15`: **141 passed** (in 8.92s).
- `ORCHESTRA_ACP_OFFLINE=1 /home/kesha/orchestra/.venv/bin/pytest tests/test_hot_apply.py tests/test_fd_adopt.py -q`: **35 passed** (in 10.62s).
- `ORCHESTRA_ACP_OFFLINE=1 /home/kesha/orchestra/.venv/bin/pytest tests/test_restart_generation_liveness.py -q`: **19 passed** (in 4.53s).
- `ORCHESTRA_ACP_OFFLINE=1 /home/kesha/orchestra/.venv/bin/pytest tests/test_antigravity_tools_v1288.py -k "node or renderer" -v`: **9 passed, 28 deselected** (in 3.64s).
- `/home/kesha/orchestra/.venv/bin/python scripts/check_instruction_contract.py`: **OK**.
