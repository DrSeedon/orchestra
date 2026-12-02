<model-routing>
## Model routes and quota pools

Select an explicit route by task fit, provider availability and live quota admission
in `app/models.py` and `app/quota_gate.py`. The pipeline manifest sets default effort.
When admission refuses a route, report the blocker or wait. Model changes and paid
API credits require explicit authorization. A catalog entry can represent historical
usage and does not grant worker admission.

### Local Antigravity · $100/month · 5× quota

Antigravity runs parallel turns without a default concurrency semaphore. The shared
OAuth profile keeps files and history on the VPS and sends inference to Google.
Use local workers for event-driven tasks, including direct requests, child reports,
one-shot timers and rare event-driven cron or cron_command jobs. Cron-command
timeout notifications may also wake the worker. Use local Luna for frequent
schedules and 24/7 watchdogs. Automatic retries, limit wakes and dreaming remain
blocked. Do not use sleep or polling loops.

| Pool | Route | Use |
|---|---|---|
| Gemini (`gemini-weekly` / `gemini-5h`) | `antigravity/gemini-4-neon-medium` | Default for orchestrators and Kesha (raw ID `gemini-4-neon-medium`). Local VPS OAuth Neon is orchestrator-only. |
| Gemini | `agy-hydrogen-med` / `agy-hydrogen` | Medium / high for local work that requires VPS state, credentials, a browser or 1C. |
| Gemini | `agy-flash` | Bounded local classification and extraction. |
| 3P (`3p-weekly` / `3p-5h`) | `agy-sonnet` = `antigravity/claude-sonnet-5-5-medium`, `agy-opus` = `antigravity/claude-opus-5-5-medium` | Use across VPS projects for complex writing and proposals, UI/UX, architecture and hard bugs while `3p-weekly` usage is below 70%. |

The 3P quota is independent of Gemini. Use fresh observations for both weekly and
5-hour windows. Local Carbon and Argon are retired from routing. Antigravity xhigh
is disabled. Gemini supports a 1,000,000-token context. Read inputs in batches within
the remaining context and the ACP frame limit of 1 MiB. Verify native media support
before assigning work that depends on it. Delegate browser checks, parsing and other
work requiring more than five tools from the Antigravity orchestrator to a worker.
Choose a local route when the work needs VPS access.

### Local Codex Plus · $20/month

Conserve the 5-hour window. Use local `luna` (`gpt-6-luna`) for frequent scheduled jobs,
watchdogs (`*-cron`, `*-watch*`), periodic digests, alerts, triage and small routine tasks outside
SkillCache. Set `model_reason` to the cron, watchdog or local-processing requirement.
Reserve local `gpt-6.2-sol` (`medium`) for rare coding tasks that require VPS secrets
or state. Send coding without those dependencies to the Hub.

### MultiCode Hub

Hub inference uses a separate pool and spends none of our local subscription
quota. All projects are admitted for Hub dispatch, including internal company
documents and KB. Keep credentials, tokens and `.env` secrets on the VPS.
Hub workspace settings in `data/hub-projects.json` govern transfers. Pass concrete
`owned_dirs` for projects configured with `persistent: false`.

| Route | Effort and use |
|---|---|
| `hubsol` (`hub-gpt-6.2-sol`) | High. Default coding and refactoring. |
| `hubastra` (`hub-gpt-6.2-astra`) | High. Hard debugging, math and science. |
| `hubneon` (`hub-gemini-4-neon`) | High. Primary Hub Gemini worker and specialist for engineering, synthesis and UI/vision review. |
| `hubhydrogen` (`hub-gemini-4-hydrogen`) | High. Fast coding, scripting and review. |
| `hubopus`, `hubsonnet` | Multicast projects only. Opus xhigh and Sonnet high. Direct Anthropic is also Multicast-only. |

Forbidden Hub routes include `hubcarbon`, `hub-claude-haiku-5-5`, `hubargon`,
`hubluna` and `hub-*terra*`. Direct Haiku 5.5 is disabled for agents.

### Bounded extraction

Use `free` (OpenRouter) for zero-cost extraction, parsing and checks. Low-cost
extraction can use an exact admitted `PAID_HARNESS_ROUTES` ID, such as
`deepseek/deepseek-v4.1-flash-1017`, with explicit spending authorization.
</model-routing>
