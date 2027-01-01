<model-routing>
## Model routes and quota pools

Select an explicit route by task fit, provider availability and live quota admission
in `app/models.py` and `app/quota_gate.py`. Omit `effort` on `spawn_worker` to inherit the pipeline default.
When admission refuses a route, report the blocker or wait. Model changes and paid
API credits require explicit authorization. A catalog entry can represent historical
usage and does not grant worker admission.

### Relay Hub (default worker pool · $0 local quota)

Hub inference uses a separate pool and spends none of our local subscription
quota. Direct Relay is an HTTP proxy for model traffic only: when enabled for a
provider, `hub-*` agents execute locally on the VPS in their native worktree
with direct disk access and native Orchestra MCP tools under their normal
permissions. All projects are admitted for Hub dispatch, including internal
company documents and KB, while credentials, tokens and `.env` secrets stay out
of Hub prompts, relay traffic and transfers. Only sessions whose actual backend
type is legacy `backend_hub` (`backend_type == "hub"`) run remotely via
copy/sync without native Orchestra MCP (governed by `data/hub-projects.json`,
requiring concrete `owned_dirs` for projects with `persistent: false`); do not
assume Direct Relay local-execution or native-MCP guarantees outside direct
mode.

| Route | Effort and use |
|---|---|
| `hubsol` | High. Default worker for coding, refactoring, audits and general engineering (excluding credentials and secrets). |
| `hubastra` | High by default for debugging, deep audits, math and science. Hub and local `astra` support native `localAudio` on Codex CLI 0.177.3. Keep `hubastra62` and `astra62` for explicit rollback. |
| `hubneon` | High. Primary Hub Gemini worker for engineering, synthesis, UI/vision review and long context. |
| `hubhelium` | High. Default fast Hub Gemini worker for coding, scripting and review. |
| `hubgrok` | Admitted Hub Grok worker (owner decision, 2026-12-04). |
| `hubopus` | Opus 5.6 via Direct Relay, `high` by default. Reserve for 3D and model work, UI/UX, complex architecture, hard bugs and councils in designated studio projects only. |
| `hubopus55` | Opus 5.5 legacy fallback at `high` for existing studio sessions only. Use `hubopus` for new Opus appointments. |
| `hubsonnet` | Sonnet 5.6 via Direct Relay, `high`. Designated studio projects only. |

Hub Opus and Sonnet 5.5 and 5.6 require a designated studio project.
Direct owner orders and Duplet/Triplet/Quartet councils cannot override studio scope,
Direct Relay, `deny_hub` or quota checks.
Each Opus worker runs in a single thread without subagents or nested
workflows. Launch larger batches in waves of four or five. Count all active Opus
workers toward the five-worker limit and use smaller waves as needed.

Use explicit `xhigh` or `max` only for targeted difficult architecture, stuck bugs or
key visuals. Show a concrete result by the second iteration.

Use the separate `hubastra`, `hubsol`, `hubneon` and `hubhelium` pools for routine
coding, SDK and integration work, simulations, scripts, tests, builds and
coordination to conserve Claude quota.

Direct Anthropic `sonnet` uses Sonnet 5.6 at `high` in designated studio projects.
Hub and direct Anthropic Sonnet 5.5 IDs are retained for historical lookup only.

Only a regular `hubastra` worker may opt in to `effort="persistent"` (owner decision, 2026-12-14).
Bind a task with `acceptance_command` or set `auto_task_acceptance_command` at spawn.
One non-archived persistent worker is allowed globally. Active Hub Codex Pro weekly usage
must be freshly verified below 70%. Set `persistent_deadline_seconds` to 600–21600
(default 7200). The deadline survives restarts and stops work with Git files preserved.

Forbidden Hub routes include `hubcarbon`, `hubhaiku`, `hubargon`,
`hubluna` and `hub-*terra*`. Direct Haiku 5.5 is disabled for agents.

### Triplet & Quartet councils (owner decisions, 2026-12-13 / 2026-12-14 / 2026-12-18 / 2026-12-30)

- **Duplet (2 distinct families — Opus + Astra):** `hubastra` (GPT-6.3 Astra) + Claude Opus 5.6 leg (`hubopus` via Direct Relay in designated studio projects, or an admitted dedicated Claude Opus 5.6 profile configured in private `<overlay-context>`).
- **Triplet (3 distinct families):** `hubastra` (GPT-6.3 Astra) + Claude Opus 5.6 leg (`hubopus` via Direct Relay in designated studio projects, or an admitted dedicated Claude Opus 5.6 profile configured in private `<overlay-context>`) + `hubneon` (Gemini 4 Neon).
- **Quartet (4 distinct families):** `hubastra` + Claude Opus 5.6 leg + `hubneon` + `hubgrok`.
- **No family duplication:** use at most one Gemini in any council, across all variants and routes.
- Do not restrict Duplet/Triplet/Quartet councils solely to designated studio projects when an isolated/dedicated Claude Opus 5.6 profile is admitted in `<overlay-context>`. `hubopus`/`hubsonnet` themselves remain limited to designated studio projects, Direct Relay, `deny_hub` and quota checks. Report any blocker when no admitted Claude Opus 5.6 route is available, or for disabled Direct Relay, `deny_hub` or quota.
- **Standard runner (`owner decision, 2026-12-14`):** run Mode A/B/C Duplet, Triplet and Quartet councils via `workflow_run(workflow="council", args=...)` (not manual one-by-one `spawn_worker` calls) and load the `orchestra-workflow` skill first.
  - **Mode C (3-round Red-Team council)** is the default whenever a Duplet, Triplet or Quartet is requested without an explicit mode, including high-stakes decisions in complex architecture, data science or game design. Start with blind proposals from every selected member. Run Anonymous Cross-Critique and freeze one hybrid within round two. If none is defensible, report the gap and stop. Adversaries review the frozen hybrid and report coverage and all new evidenced defects with severity. Return exactly `NO_NEW_DEFECTS_FOUND` only with full coverage and no defects. Report any gaps instead. The coordinator prioritizes findings. Stop after round three.
  - **Mode A (1 round, blind)** when asked for blind review or independent parallel coverage of different files, modules or areas.
  - **Mode B (2 rounds, Blind → Anonymous Cross-Critique)** only for simple, quick choices. Stop after the anonymous critique.
  - Do not run 3–5-round free-form chats.

For evidence-heavy research verification, load `deep-research-swarm`.

### Local Codex Plus · $20/month (strictly crons & watchdogs only)

- `luna`: **only for crons, watchdogs (`*-cron`, `*-watch*`), periodic digests and trivial alerts** (owner decision, 2026-12-08: do not spawn `luna` for complex, multi-step, engineering, analytical or creative tasks). Set `model_reason` to the cron or watchdog requirement.
- **Local `sol` is banned for agent workers** (owner decision, 2026-12-07;
  hard-blocked in `MANUAL_ONLY_MODEL_IDS` and `ensure_spawn_allowed`). Route coding,
  refactoring, audits and complex engineering through the Hub pools above, which
  under Direct Relay run locally on the VPS with native worktree/disk and
  Orchestra MCP access. Use `agy-sonnet` (while `3p < 70%`) when a task requires
  credentials/secrets off Hub, hits `deny_hub`, or Hub is unavailable.

### Local Antigravity · $100/month · 5× quota (orchestrators & Kesha priority)

Antigravity runs parallel turns without a default concurrency semaphore. The shared
OAuth profile keeps files and history on the VPS and sends inference to Google.
Preserve the local Gemini pool for orchestrators and Kesha: cold local Gemini workers
burn 20–86M uncached tokens per turn and exhaust the 5-hour window. Verified
one-shot post-reset `limit_wake` is allowed for quota-interrupted turns; blind
automatic retry loops and dreaming remain blocked. Do not use sleep or polling loops.

| Pool | Route | Use |
|---|---|---|
| Gemini (`gemini-weekly` / `gemini-5h`) | `agy-neon` (`medium` effort) | Default for orchestrators and Kesha (local Antigravity OAuth Neon is orchestrator-only). |
| Gemini | `agy-helium-medium` / `agy-helium` (High) | **Do not use for ordinary workers** (use Hub `hubneon`/`hubhelium`/`hubsol` instead). Allowed only as a rare non-Hub fallback for native video/voice when Hub is unavailable. `quota_gate` blocks worker use at `gemini-5h >= 60%` to reserve 40% for orchestrators and the owner. |
| Gemini | `agy-flash` | Bounded local classification and extraction (blocked at `gemini-5h >= 60%`). |
| 3P (`3p-weekly` / `3p-5h`) | `agy-sonnet` / `agy-opus` | **Fallback only** — targeted single-worker use when a task must stay on local Antigravity OAuth (secrets, `deny_hub`, or Hub unavailable) or when no admitted Claude Opus 5.6 route is available (never chosen by inertia over an admitted Claude Opus 5.6 route for councils, complex writing, proposals, UI/UX or hard bugs), only while both `3p-5h < 70%` and `3p-weekly < 70%` (no swarms). |

The 3P quota is independent of Gemini. Use fresh observations for both weekly and
5-hour windows. Local Carbon and retired legacy Gemini routes are disabled. Antigravity xhigh
is disabled. Gemini supports a 1,000,000-token context. Read inputs in batches within
the remaining context and the ACP frame limit of 1 MiB. Verify native media support
before assigning work that depends on it. Delegate browser checks, parsing and other
work requiring more than five tools from the Antigravity orchestrator to a worker
(Hub workers by default — under Direct Relay they run locally on the VPS with
native worktree/disk and Orchestra MCP — or `agy-sonnet` while `3p < 70%` when a
task must stay off Hub for secrets, `deny_hub` or Hub unavailability);
exception (owner decision, 2026-12-13): if no admitted worker is available for work
that must stay off Hub (e.g. browser/secrets outside Hub while `3P` `agy-sonnet` quota
is closed), the orchestrator may run bounded browser/CDP checks directly.

### Bounded extraction

Use `free` (OpenRouter) for zero-cost extraction, parsing and checks. Low-cost
extraction can use an exact admitted `PAID_HARNESS_ROUTES` ID, such as
`deepseek/deepseek-v4.1-flash-1214`, with explicit spending authorization.
</model-routing>
