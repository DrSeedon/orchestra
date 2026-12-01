# V-1318: Ban Hub Luna and Hub Terra (`hub-gpt-6-luna`, `hub-*terra*`)

Owner decision (2026-12-01): MultiCode Hub Codex workers admit only `hubsol` (`hub-gpt-6.2-sol`) and `hubastra` (`hub-gpt-6.2-astra`). `hubluna` / `hub-gpt-6-luna` and any `hub-*terra*` routes are forbidden on Hub; local `luna` (`gpt-6-luna`) remains allowed for VPS watchdogs/cron jobs. Hub Gemini and Hub Claude routes are untouched.

## Modified Files

- `app/models.py`:
  - Removed `HUB_LUNA_MODEL` from `ALLOWED_HUB_WORKER_MODELS` (confirming no `hub-*terra*` entry exists and both fail closed via `ensure_hub_worker_allowed` and `ensure_spawn_allowed`).
  - Set `default_agents=False` on `hub-gpt-6-luna` in `SELECTABLE_MODEL_SPECS` so default agent-enabled Hub models stay equal to `ALLOWED_HUB_WORKER_MODELS`.
  - Removed `hubluna` from Hub route lists in `hub_alternative_hint`, `ensure_hub_worker_allowed`, `ensure_spawn_allowed`, and `recommend_task_route` (`aliases = ("hubsonnet",)` for `runtime == "hub"`).
- `app/mcp_stdio.py`:
  - Removed `hubluna` from `spawn_worker` and `change_worker_model` tool descriptions; documented that Hub Codex admits only `hubsol` and `hubastra`.
- `app/hub_outbox.py` & `app/backend_hub.py`:
  - Updated Hub orchestrator outbox default/example `spawn_worker` model from `hub-gpt-6-luna` to `hub-gpt-6.2-sol` so Hub orchestrator spawning does not default to a forbidden route.
- `app/static/js/app.js`:
  - Removed `"hub-gpt-6-luna"` from `allowedHubModels` in `_modelReasonForSelection` to match `ALLOWED_HUB_WORKER_MODELS`.
- `.orchestra/pipelines/default/prompts/modules/model-routing.md`:
  - Updated route table, Hub passport, 6.2 effort policy, and Hub data authorization to state `hubluna` and `hub-*terra*` are forbidden on Hub (2026-12-01), only local `luna` is used for watchdogs/cron, and Hub Codex admits only `hubsol` and `hubastra`.
- `AGENTS.md`:
  - Updated the `gpt-6-luna` watchdog/cron rule to local `luna` only, noted `hubluna` and `hub-*terra*` are forbidden on Hub, and replaced `hubluna` with `hubastra` in the Hub data authorization list (`13,386` bytes < `16,384` bytes).
- `tests/`:
  - Updated tests that expected `hubluna` / `hub-gpt-6-luna` to be admitted on Hub (`test_models.py`, `test_hub_sol_only_v1240.py`, `test_hub_model_reason.py`, `test_quota_wait_queue.py`, `test_local_luna_route.py`, `test_agent_hub_routing.py`, `test_hub_orchestrator_outbox.py`, `test_context_optimizations_v1104.py`, `test_mcp_quota_gate.py`, `test_seedon_v1031.py`, `test_pipeline_manifest.py`, `test_wave19_all_pools_models.py`, `test_hub_model_reason_frontend.py`).
  - Added explicit V-1318 assertions in `tests/test_models.py`, `tests/test_wave19_all_pools_models.py`, `tests/test_mcp_quota_gate.py`, and `tests/test_hub_model_reason_frontend.py` verifying `hubluna`, `hub-gpt-6-luna`, and `hub-gpt-6.1-terra` are rejected while `hubsol`, `hubastra`, Hub Gemini/Claude, and local `luna` remain allowed.

## Checks

- `uv run --frozen python -m pytest tests/test_models.py tests/test_gemini_specialist_v1257.py tests/test_context_optimizations_v1104.py tests/test_hub_orchestrator_outbox.py tests/test_wave19_all_pools_models.py tests/test_hub_model_reason_frontend.py tests/test_default_pipeline.py tests/test_prompting.py tests/test_local_delegation_prompts.py -k "not browser" -q`: **287 passed, 4 deselected** (0 failed).
- `uv run --frozen python -m pytest tests/test_hub_sol_only_v1240.py tests/test_mcp_quota_gate.py tests/test_quota_wait_queue.py tests/test_hub_model_reason.py tests/test_local_luna_route.py tests/test_hub_effort.py -q`: **227 passed, 35 failed** — all 35 failures are pre-existing baseline failures unrelated to V-1318 (retired `hub-gpt-6.1-sol`/`gpt-6.1-sol`, admitted `hub-claude-haiku-5-5`, and `NATIVE_CODEX_AGENT_MODELS` admission in older tests); every V-1318 and `hubluna`/`hub-gpt-6-luna`/`hub-*terra*`/`hubsol`/`hubastra` check passed.
- `scripts/check_instruction_contract.py` is not included in this hub workspace copy, so it could not be executed here; verified directly that `AGENTS.md` size is `13,386` bytes (`< 16,384` bytes / 16 KiB). Run `uv run --frozen python scripts/check_instruction_contract.py` on the VPS checkout before merge.
