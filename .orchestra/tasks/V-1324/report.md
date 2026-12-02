# V-1324 report
1. `app/backend_antigravity.py`: steer-cancel settle timeout 5s -> 20s (`ORCHESTRA_ACP_STEER_CANCEL_TIMEOUT_S`, read per call). Any input that reached `_run` already passed `ensure_interactive_input`, so a quarantined session now recovers on it (child/peer/bg/restart) instead of raising "ACP recovery requires a new explicit user message".
2. `app/routes/system.py`: `restart_orchestra` (wake_caller) path persists `restart_orchestra_wake` first, schedules `restart_server` detached after `RESTART_WAKE_DELAY_S=2.5s`, returns 200 `scheduled=True` immediately; detached failure clears the wake marker.
3. Tests: steer (timeout config, quarantine recovery on child report), restart wake (prompt return, failure clears marker); audit_fixes slow-cancel test sets env timeout 0.3.
Unrelated pre-existing failure: tests/test_antigravity_audit_fixes.py::test_new_models_manual_only_aliases_and_prices (MANUAL_ONLY_MODEL_IDS).
Not activated: needs orchestra restart.
