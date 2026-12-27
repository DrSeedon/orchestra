# Orchestra repository guide

This is a public repository (owner decision, 2026-12-14). Keep client, studio,
employer and private relay names out of code, tests, prompts, KB, filenames and
commit messages. Keep operator names, profiles and scopes in untracked
`data/*.json` and `.env`. Block publication via `data/secrets/forbidden-strings.txt`.

Keep `CLAUDE.md` symlinked to this versioned `AGENTS.md` and root instructions below
16 KiB. Project agent behavior belongs to its owning prompt module under
`.orchestra/pipelines/default/prompts/`. Keep history and evidence in their own
directories and derive current policy from current sources. Read the relevant
code and tests first. Use targeted `rg`/`rg --files` searches and consult symbol
history for regressions or unclear prior decisions. Consult the knowledge module
as needed. Add a descriptive entry in `.orchestra/kb/README.md` for each new topic.

## Scope and Git

- Preserve existing changes and edit only your assigned worktree. Keep its assigned
  branch and leave the main checkout alone.
- Deliver the authorized outcome. Research ends at findings. A recommendation
  grants no implementation authority. Leave neighboring systems alone and avoid
  speculative rules.
- Inspect `git remote -v`. `origin` is public. Leave other remotes alone. No force
  pushes, discarded commits or shared-worktree stashes.
- Tests grant no authority to merge, push, deploy or start services. Workers report
  results. The orchestrator owns merge authority and lifecycle gates.
- Standing owner authority covers bug fixes, red CI repair and confirmed P0–P2
  defects through verification and authorized rollout (2026-11-25). Data deletion,
  new spending, disruptive restarts outside the rollout authority and consequential
  architectural choices require owner approval. After an authorized push, check CI
  with `~/.local/bin/gh-clean run list`.
- Before closing a worker, preserve accepted work or findings/rejection with the
  source branch (`worker_wip`). A preserve tag alone is insufficient.
- The technical lead and sub-orchestrator technical leads may directly make and
  verify 1–2-file prompt, config, doc or minor fixes in their own worktrees
  (owner decision, 2026-12-11 17:41). Use $0 Hub workers for multi-file code,
  parallel work and heavy runs.
- The root orchestrator does at most two quick read-only checks per owner turn.
  Delegate SSH, test suites, merges and incidents to the technical lead or an
  available worker.

## VPS, rollout and service safety

- VPS-only checkout (owner decision, 2026-11-09). Projects outside the designated
  studio live on the VPS. Run Orchestra edits, Git and tests on the VPS via
  `ssh orchestra-vps` in `$HOME/orchestra`, using the VPS worktree when assigned.
  The Hub keeps only the stub with instructions and skills for T3 Code threads.
  Do not clone the full repository back to the Hub.
- The owner authorizes autonomous fixes and deployment for Orchestra bugs,
  telemetry, stability and internal improvements (2026-11-04, 12-03, 12-10).
  Use `hubsol` / `hubneon` / `hubastra`, test, deploy to
  `orchestra-vps:$HOME/orchestra/`, then run
  `sudo systemctl restart orchestra.service`. Check `is-active` and `cut_names`.
- Defer the restart when the owner's last activity was less than 10 minutes ago
  (`deferred_owner_active`). Wait for at least 10 minutes of quiet unless the
  owner says to restart now or there is a live P0
  (`force_while_owner_active=True`).
- Ask the owner before new spend, deleting data, rewriting others’ Git history,
  destructive actions or actions involving `telegram-bot-api.service` or
  `kesha-bot-vps.service`. Never restart `telegram-bot-api.service`.
- Keep the recovery bot and Orchestra independent processes with zero shared code
  imports (2026-11-20). The bot is the out-of-band recovery path. Preserve its
  `sudo` rights, leave `kesha-bot-vps.service` alone and keep the existing recovery
  chat under its Linux user. Use only the external HTTP/CLI contract (`/orch`,
  `Bearer INTERNAL_TOKEN`, `last-known-good`, `:18081/inbox`).
- Keep infrastructure coordination within this project. Verify live service state
  read-only. Files on disk alone do not prove a running Python process loaded them.
- VPS priority is the recovery bot, Orchestra, then agents. Keep infrastructure
  limits and cgroup placement intact. Before heavy work, check RAM and resource
  limits in the process’s cgroup. Size heavy work by cgroup RAM and threads,
  regardless of host `loadavg`. Run tests sequentially unless justified.
- Avoid overload, heavy worker swarms, parallel downloads and waste of API limits.
  Ask before cloud or archive downloads over 50 MB. Run light workflow workers
  concurrently, one per part. Limit headless Chrome to two across our workloads
  and clean up exactly the processes you started. On the owner’s laptop use
  nice=15, MemoryMax=2G and `/mnt/data` for large temporary files.
  Resource rules date to 2026-11-04 and 11-05.

## Provider, quota and data admission

- Follow model and provider admission in `app/models.py` and quota admission in
  `app/quota_gate.py`. A catalog entry grants no permission. Preserve the
  subscription OAuth residential-proxy egress gate, environment sanitization,
  worker shell proxy exclusion and permanent-ban circuit breaker owned by
  `app/provider_safety.py`.
- Route watchers, `*-cron`/`*-watch*`, summaries and alerts outside SkillCache
  only to local `gpt-6-luna` (`luna`). Keep complex or engineering work off
  `luna` and `sol`/`astra` off crons. Local `sol` is manual-only
  (`MANUAL_ONLY_MODEL_IDS`) and unavailable to workers.
- Use Hub for coding and audits (`hubsol`, `hubneon`, `hubhelium`, `hubastra`).
  Direct Relay is an HTTP proxy for model traffic only: when enabled for a
  provider, `hub-*` agents execute locally on the VPS in their native worktree
  with direct disk access and native Orchestra MCP tools under their normal
  permissions, without spending local subscription quota. Only sessions whose
  actual backend type is legacy `backend_hub` (`backend_type == "hub"`,
  `app/backend_hub.py`) run remotely via copy/sync without native Orchestra MCP;
  do not assume Direct Relay local-execution or native-MCP guarantees outside
  direct mode.
  `hubastra` routes to `hub-gpt-6.3-astra`. Rollback routes are `hubastra62`/`astra62`.
  In designated studio projects only, `hubopus` defaults to `high` for 3D and model
  work, UI/UX, complex architecture, hard bugs and councils.
  Use small waves with at most five Hub Opus workers
  active concurrently across all dispatches.
  `hubluna` and `hub-*terra*` are forbidden.
- Keep credentials, tokens and `.env` secrets out of Hub prompts, relay traffic
  and transfers; use `agy-sonnet` (`3p < 70%`) as fallback only when a task must
  stay on local Antigravity OAuth (secrets, `deny_hub`, or Hub unavailable) or
  when no admitted Claude Opus 5.6 route is available (never by inertia).
  `astra` routes to `gpt-6.3-astra`. Native `localAudio` on `astra` and
  `hubastra` uses Codex CLI `v0.177.3`. Argon and Carbon are out of rotation.
  Use `hubneon` as the primary Hub Gemini route and `hubhelium` (High) as the
  fast route. Local orchestrators default to `antigravity/gemini-4-neon-medium`.
  Use `agy-helium-medium` or `agy-helium` (High) only for rare non-Hub worker
  video or voice fallback when Hub is unavailable and Gemini 5h usage is below 60%.
- `effort="persistent"` is opt-in for a `worker` on `hubastra` with
  `acceptance_command`. Allow one unarchived worker per instance, with fresh
  weekly usage below 70% on the active Hub Codex Pro slot.
  `persistent_deadline_seconds` ranges from 600 to 21600 and defaults to 7200.
  Preserve commits and the working copy on stop.
- Owner decision, 2026-11-04. All project tasks, internal company data, documents,
  commercial offers, tenders and KB indexes are eligible for `hubneon`,
  `hubhelium`, `hubsol`, `hubastra` and `hubgrok`. In designated studio projects only,
  these data types are also eligible for `hubopus` and `hubsonnet`. Exclude credentials.
  Direct owner orders and Triplet/Quartet councils cannot override studio scope
  for Hub Opus or Sonnet (5.5 and 5.6), Direct Relay, `deny_hub` or quota checks.
  Disabled providers stay disabled. Provider failure grants no paid fallback.
- Ask before adding paid API routes. The harness admits exact free routes and only
  the paid routes in `PAID_HARNESS_ROUTES` in `app/models.py`. Claude API credits
  require task-specific opt-in and are never the ordinary-worker fallback.
- For images and design use Hub first (`hubsol` + `gpt-image-2`, 2026-10-22),
  with paid generators only as fallback. Pause Claude Code CLI upgrades until the
  owner decides. Continue Codex CLI upgrades (2026-10-31).
- Use SkillCache (`orch-capsule-run` / `capsule_run`) for repeated chains of at
  least five network/MCP/API steps or critical invariants. Test counterexamples
  with `qualify`. Skip one-step checks, creative work and dialogue (2026-11-20).

## Engineering and data

- Keep one canonical owner for policy and state. Current API, config and code
  outrank historical measurements. Indexes and projections cannot replace their
  source.
- Make small, explicit changes in the surrounding style. Enforce safety at the
  protected operation and keep safe native paths available when optional metadata
  is missing.
- Fresh network snapshots and SSE are authoritative. Bounded warm parked panels and
  in-memory `fullById` may preview during background ETag/diff/SSE reconciliation.
  Use bounded read-only `localStorage` snapshots only for offline, failure or stall.
  IndexedDB history mirrors are forbidden (2026-12-12 13:16).
- `data/` is ignored runtime state. Preserve content verbatim for the owner in
  `db.add_log`, `live_broker.publish` and delivery copies. Leave this display
  path unmasked.
- Use `app/secret_mask.py` and `scripts/secret_scan.py` at publication boundaries.
  Scan raw exports before tracking or sending them outside. Keep credentials,
  `.env` contents and log secrets private. Report confirmed public leaks immediately
  without unilateral rotation. Private credential storage alone is normal.
- Use isolated test state. Keep the production DB, Telegram tokens, live
  `NOTIFY_SOCKET` and real provider CLIs out of tests except for explicit probes.
  Copy live SQLite with `backup()`, never by copying files.

## Verification and handoff

Use the repository virtual environment for checks.

```sh
uv sync --frozen --group dev
.venv/bin/pytest tests/test_default_pipeline.py tests/test_prompting.py tests/test_local_delegation_prompts.py
uv run --frozen python -m pytest <test-paths> -q
uv run --frozen python scripts/run_tests.py
uv run --frozen python scripts/check_instruction_contract.py
```

Check the changed contract with focused tests. Use the full runner for full-suite
validation. Cover behavior, authorization, retries, concurrency and recovery where
relevant. Preserve frozen acceptance tests. Prompt tests should protect module
delivery, role isolation and template contracts without pinning editorial wording.

Before handoff, inspect the diff for unrelated changes, run required checks and
verify the secret boundary. Report the outcome, checks with failures/skips,
remaining risks, absolute imported `app` path and evidence under
`.orchestra/tasks/<id>/`. Distinguish measurements from proposals and file changes
from live activation. Use `report_bug` for platform defects when available.
