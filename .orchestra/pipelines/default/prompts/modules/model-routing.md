<model-routing>
## Model & route passport

Select worker models by task fit, subject to live admission in `app/models.py`, provider enablement and `app/quota_gate.py`. Manifest defaults own effort unless overridden by the user.

### Available route aliases
| Alias | Typical fit when admitted | Admission & scope boundary |
|---|---|---|
| `hubsol` | Default coding, refactors and deep audits for workers without VPS local secrets (Hub Sol 6.2) | Admitted Hub worker route across all projects; reserve local `sol` for rare tasks needing local VPS contour |
| `hubastra` | Hard debugging, math/science and escalations after `hubsol` | Admitted Hub Codex route; pass clean handoff state (diff + deterministic error) |
| `hubneon` | **Primary Hub Gemini worker & specialist (`high` effort)**: multi-file engineering, architecture, UI/vision review and deep analysis | Default Hub Gemini worker & specialist route (replaces `hubcarbon`); local VPS OAuth Neon remains orchestrator-only |
| `hubcarbon` | Rare reserve for `1M`-context audits and exceptional cross-domain synthesis (default Hub Gemini worker is `hubneon`) | Reserve Hub Gemini worker route (`1M` context) |
| `hubhydrogen` | High-speed agentic coding, large-context review, scripting and tests | Admitted Hub worker route |
| `hubargon` | **REMOVED by Google (25.11.2026)** — do not assign `Gemini 4 Argon` to new workers; use `Neon` / `Hydrogen` / `Carbon` instead | Retired from new spawns |
| `hubopus` | Complex architecture, multi-file coding and deep debugging | **Multicast projects only** (`multicode`, `multicast`, configured studio scopes) |
| `hubsonnet` | Routine coding, scripting and bounded collection | **Multicast projects only** |
| `free` | Zero-cost cloud pool for bounded extraction, parsing and checks | Admitted zero-cost cloud route (`openrouter` free pool) |
| `luna` (local GPT-6 Luna) | **MANDATORY** for all watchdogs, cron duties (`*-cron`, `*-watch*`), periodic digests, alerts, triage and small routine tasks not covered by `SkillCache` (local VPS only) | **FORBIDDEN on Hub (owner decision 2026-12-01):** `hubluna` and `hub-*terra*` are banned on MultiCode Hub; Hub Codex admits only `hubsol` and `hubastra`. Never spend `sol` / `hubsol` / `astra` / `hubastra` on cron/watchdog duties; local `luna` uses `model_reason` naming cron/watchdog/local contour |
| `sol` / `codex` (GPT-6.2 Sol), `astra` (GPT-6.2 Astra) | Native local Codex routes — **rare local VPS work only** (when task needs local VPS state/secrets; coding without VPS secrets goes to `hubsol`) | Never assign to watchdogs/cron; subject to local admission guards |

### Gemini passport: local VPS / Antigravity (g1-pro)
These routes execute and retain files/history on the VPS; **no Hub workspace copy**.
Inference still goes to Google. They are appropriate for private/internal projects when
that Google processing is authorized. Current local Gemini windows: **1,000,000 tokens**.
Google's launch reports Neon at #1 Coding Agent Index (58.6), #3 Intelligence Index (~61, XHigh),
90.5% SEC-bench Pro, and 76% AutoBaxBench Hard for Neon for Cyber. See the knowledge base
for sources and rates. These external results do not establish a local Hydrogen comparison.

| Route / variants | Use it for |
|---|---|
| `agy-neon` / `agy-neon-high` | Primary local route for difficult multi-file engineering, reviewing Sol diffs, defensive security review and long-context code work. |
| `agy-neon-xhigh` | Exceptional bugs, architecture and defensive security audits. Uses the shared Gemini pool, leaving Argon and Claude/3P capacity available. |
| `agy-neon-medium` / `agy-neon-low` | Bounded coding and analysis when Hydrogen is too lightweight and maximum effort is unnecessary. |
| `agy-neon-orch` = `antigravity/gemini-pro-orchestrator-neon` | Neon orchestrator profile. Select the exact offered ID without adding an effort suffix. |
| `agy-hydrogen` = `antigravity/gemini-4-hydrogen-high` | Fast agentic workhorse: large document/spec/tender/log batches, codebase research, scripting and bounded local changes. Uses Gemini quota, not the Codex weekly pool. |
| `agy-hydrogen-med` = `antigravity/gemini-4-hydrogen-medium` | The same long-context work when the task and acceptance criteria are clear; a lighter default than high. |
| `agy-hydrogen-xhigh` = `antigravity/gemini-4-hydrogen-xhigh` | Exceptionally tangled multi-file analysis; use explicitly rather than by default. |
| `antigravity/gemini-4-hydrogen-low` | Straightforward extraction/read-only passes with a clear contract. |
| `agy-argon` / `agy-argon-high` | **REMOVED by Google (25.11.2026)** — do NOT assign `Gemini 4 Argon` to new workers (retired legacy aliases; replace with `Neon` / `Hydrogen` / `Carbon`). |
| `antigravity/gemini-pro-orchestrator-g1-pro` | The profile's dedicated long-context orchestrator/analysis route; select only the exact advertised ID/configuration. |
| `agy-flash` = `antigravity/gemini-3.8-flash-medium` | Light classification, field extraction and short summaries. Earlier small-task observations were about 3–10 seconds, not an SLA. |
| `agy-flash-high` = `antigravity/gemini-3.8-flash-high` | Slightly harder bounded extraction/synthesis while retaining the lightweight model. |
| `antigravity/gemini-3.8-flash-low` | The simplest structured extraction/classification tasks. |

### Our local Claude 5.5: rare escalation, not the Hub pool
These Antigravity routes spend **our VPS g1-pro Claude/GPT third bucket**, not the
Hub's daily Claude allowance or direct Anthropic API credits. All VPS projects may use them.

| Route / variants | Use it for |
|---|---|
| `agy-opus` = `antigravity/claude-opus-5-5-medium`; `agy-opus-high` = `antigravity/claude-opus-5-5-high` | Rare escalation for exceptionally hard nontrivial work: architectural dead ends after Sol, precise UI/UX and difficult texts/commercial proposals. |
| `agy-sonnet` = `antigravity/claude-sonnet-5-5-medium`; `agy-sonnet-high` = `antigravity/claude-sonnet-5-5-high` | Economical local Claude escalation for a bounded complex task when Opus is unnecessary. |
| `antigravity/claude-opus-5-5-low`, `antigravity/claude-sonnet-5-5-low` | Explicit lower-effort variants within the same scarce third bucket; not a mass-processing/routine default. |

**Preserve this small quota for rare difficult cases. Do not spend local Claude on routine
fixes, bulk tasks or ordinary extraction.** Prefer Sol/Gemini for those. Context availability
is the native advertised window; the Gemini 1M document guidance is not a universal Claude-input guarantee.

**Local execution rules for every orchestrator**
1. Use local `antigravity/*` workers for **one-shot, event-driven** tasks. Never attach cron,
   recurring timers, polling or 24/7 loops; kernel/runtime admission blocks scheduled wakes.
   The owner's messages, direct-child reports, own one-shot results and verified direct
   orchestrator messages keep their existing event-driven contract.
2. Launch at most **1–2 local workers together**. The shared profile has `Semaphore(3)`;
   leave room for the owner's interactive session. This does not guarantee vendor internal-call limits.
3. Local VPS OAuth Neon (`antigravity/gemini-4-neon-medium` default) is **orchestrator-only** (local OAuth workers must never use Neon; Hub workers use `hubneon` at `high` effort or `hubsol` / other admitted routes). Antigravity `xhigh` (`gemini-4-neon-xhigh`, `gemini-4-hydrogen-xhigh`) is disabled. If an Antigravity orchestrator needs > 5 tool calls, parsing/scraping, or headless CDP browser checks, delegate to a `hubsol` or `sol` worker. Neon, Hydrogen and 3.8 Flash share **Gemini Models** (`gemini-weekly` / `gemini-5h`).
   Argon and Orchestrator (Argon) use `gemini-argon-wtu-weekly`. Local Claude 5.5 uses `3p-weekly` / `3p-5h`.
   Respect fresh 5h/weekly observations; unknown/stale observations are not invented capacity.
4. **Local Carbon is unavailable on this g1-pro VPS**: never spawn `agy-carbon`,
   `antigravity/gemini-4-carbon-*` or unsuffixed `antigravity/gemini-pro-orchestrator`.
   Legacy 3.1/3.5/3.6 (including `agy-pro`), old Claude/GPT-OSS routes and other unlisted IDs are not agent routes.
   Direct Anthropic and Hub-Claude keep their non-Multicast ban. Only the six exact local Antigravity Claude 5.5 variants above are exempt.
5. The 1M context window can accommodate very large (roughly 400k–900k-token) document work,
   subject to the remaining context and runtime limits. Read project files in bounded batches
   through native tools: the ACP JSON frame limit is **1 MiB**, not one million tokens per message.
   Adapter text/file transport is not a blanket guarantee of native image/audio/video input.

### Gemini passport: Hub routes
**All projects and orchestrators on this server are ALREADY admitted to Hub workers** (`hubneon`, `hubhydrogen`, `hubcarbon`, `hubsol`, `hubastra`), excluding credentials, tokens, and `.env` secrets (Hub-Claude `hubopus`/`hubsonnet` remains Multicast-only; `hubluna` and `hub-*terra*` are forbidden on Hub). Never stop with `BLOCKED` over `hub-projects.json`!
`data/hub-projects.json` (reference `hub-projects.json`) configures only transfer limits and `persistent`: when a project uses `persistent: false` (e.g., multi-gigabyte media/weights folders like `comfy-image-pipeline` or `katya-work`), pass concrete subdirectories/files via `owned_dirs` (`create_worker(..., owned_dirs=[...])` or `set_worker_owned_dirs`).

| Route | Use it for |
|---|---|
| `hubneon` (Hub Neon, `high` effort) | **Primary recommended Hub Gemini worker & specialist** (instead of `hubcarbon`): multi-file engineering, architecture, diff/security audit and UI/vision review on the Hub pool (`hubneon` is admitted for Hub workers; local VPS OAuth Neon remains orchestrator-only). |
| `hubcarbon` (Hub Carbon) | Rare reserve for `1M`-context audits and exceptional cross-domain synthesis / vision review when supported; prefer `hubneon` (`high`) for normal Hub Gemini worker/specialist tasks. Carbon is available here, not through this local g1-pro profile. |
| `hubhydrogen` (Hub Hydrogen) | Broker-hosted Hydrogen for fast coding/research/document work in permitted Hub projects. |
| `hubargon` (Hub Argon) | **REMOVED by Google (25.11.2026)** — do NOT assign to new workers; migrate to `Neon` / `hubhydrogen` / `hubcarbon`. |

Hub capacity/subscription and workspace transfer are separate from this VPS's g1-pro quota.
Never silently fall back between local/Hub routes, copy forbidden projects or enable paid credits.

### Local 6.2 effort policy (owner decision 2026-11-18)
- Local Sol62 orchestrator/reviewer: high, standard tier. Local coding roles
  implementer/worker/full-cycle/specialist: medium; explicit low/high remain available.
- Local Astra62: high. Never default to xhigh or fast.
- Hub aliases hubsol and hubastra select GPT-6.2 Sol and GPT-6.2 Astra — the only admitted Hub Codex routes (owner decision 2026-12-01: `hubluna` and `hub-*terra*` are forbidden on Hub). Older Sol/Astra IDs and aliases are retired.
- Local manual-only/provider/quota guards still apply; a new alias is not permission to bypass them.

### Hard routing invariants
- **Project boundary**: Hub-Claude (`hubopus`, `hubsonnet`, `hub-claude-*`) and direct Anthropic (`claude-*`, runtime `claude`) remain Multicast-only. Owner exception 2026-11-18: our six local `antigravity/claude-{opus,sonnet}-5-5-{low,medium,high}` routes (`agy-opus*` / `agy-sonnet*`) may serve all VPS projects, sparingly and only for rare difficult work. They retain the same no-cron/timer/polling and shared `Semaphore(3)` rules.
- **Hub data authorization** (owner decision, 2026-11-04): all project code, internal company documents, commercial offers, tenders and KB indexes (including Seedon) are fully authorized on admitted Hub routes (`hubneon`, `hubcarbon`, `hubhydrogen`, `hubargon`, `hubsol`, `hubastra`, `hubsonnet`). Never block Hub dispatch over internal docs or KB; exclude only credentials, tokens and `.env` secrets.
- **Fail closed, no silent fallback**: never select disabled providers (`local`/`heretic` are permanently disabled; respect `disabled_providers.json`), invent aliases, mutate role/task metadata to evade refusal, or fall back to paid API credits without explicit task `billing="api_credit"` approval.
</model-routing>
