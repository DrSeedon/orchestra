# Antigravity: persistent ACP runtime

The ACP parallelism change was checked on `agy 1.5.17` with an isolated profile
and synthetic MCP fixtures. Consumer-plan deployment is unresolved: the [Google FAQ](https://antigravity.google/docs/faq)
says third-party application wrappers are unsupported under consumer plans, and
[additional terms, section 6](https://antigravity.google/terms) restrict third-party
access. Official [ACP editor support](https://antigravity.google/docs/ide/extensions/acp/)
does not establish permission for an Orchestra server relay. Offline success cannot
predict account eligibility, internal CLI requests or suspension risk.

## Runtime ownership

`app/antigravity_acp.py` owns one persistent stdio JSON-RPC process for each resolved
canonical profile HOME. All backend instances share that owner. Turns for the same
native session acquire its own lock.
A lifetime nonblocking flock refuses another application process using that profile;
it does not silently start a second daemon. Individual backend disconnect does not
close the shared process. Application shutdown closes all profiles and their exact
owned process groups.

`connect()` only registers the profile. An explicit user prompt starts the process,
initializes ACP v1 as **Orchestra**, optionally authenticates once with the advertised
personal OAuth method, creates/resumes an independent session, selects the requested
advertised model, then submits one prompt. ACP configOptions are preferred; the
legacy models/session-set-model surface remains supported. Config-option selection
must return matching current-model metadata before prompt; mismatch or unknown is a
session-local refusal, with no substitution or fabricated confirmation. No unadvertised model,
paid API, auth method or provider fallback is selected. Unsupported resume fails
without creating a new conversation. This shared multi-session process is our design;
T3's installed source demonstrates a persistent process per session runtime, not a
proven account-wide singleton.

Role instructions travel as first-turn content because ACP v1 does not guarantee a
system-instruction setter. They are not written to a shared profile agent file.
MCP stdio servers and environment values travel in the session setup request. Client
filesystem/terminal capabilities are not advertised, and ACP permission requests are
cancelled. Current implementation supports stdio MCP configuration only. Delta chunks stream live;
one assembled final text is persisted. Tool progress/results retain names, IDs and
actual content; only terminal completed/failed updates become tool results.

Orchestra registers a distinct MCP server name per app session and authorizes its tools
against the set of active app sessions before dispatch. The mux has no Orchestra MCP
grant. Separate sessions can have active prompts on the same transport. A confirmed
RPC result belongs to its native session. An unconfirmed timeout quarantines that
session and revokes its app grant. An explicit recovery can retire the transport when
idle or replace the uncertain native session while siblings continue.

### Local Orchestra MCP rollout

The local ACP adapter identifies `app/mcp_stdio.py` by its file contents. When
those contents change, the direct owner or the upgraded external mux retires its
idle native ACP transport and resumes the same native conversation. The built-in
server runs as a Python script, so its entrypoint is read from source. An active
turn keeps its transport. A reattached turn on an earlier revision can finish
or be stopped, and new inputs wait for a fresh lease.

For the first deployment of revision checking, drain the old local mux's active
runs and start the mux from the same release as the app before enabling new
local turns that use Orchestra MCP. Restarting the app alone leaves the old
external mux running. Its protocol cannot confirm which release its cached
MCP child uses, so new prepares with Orchestra MCP are refused. Status,
reattach, stop, and sessions without Orchestra MCP remain available.

Before restarting the app, an authorized local mux peer can send
`mux/hello` with `{"versions":[2],"mcpRevision":true}` on the profile socket.
The response must include the `mcpRevision` feature and a `mcpRevision` SHA-256
equal to the target release's `app/mcp_stdio.py`. This check starts no native
session. If the mux uses a pinned release directory, bring that release forward
whenever the app's MCP source differs. A mux already serving the same updated
source refreshes its native child the next time it can prepare an idle profile.

`ANTIGRAVITY_MAX_CONCURRENT_TURNS` defaults to `0` for unlimited active turns. A
positive value sets the exact profile limit, including uncertain prompts until their
terminal response or transport exit. `ANTIGRAVITY_PROMPT_START_INTERVAL` sets the
minimum seconds between ACP prompt writes per profile. Its default is 0.30 seconds,
with up to another 0.10 seconds of jitter. Setting it to `0` disables the pacing.
Setups, cancellation and client replies can write during the pacing wait.

### Local personal ACP auto-compaction

With `agy` 1.5.32 or newer and the updated Orchestra IPC launcher installed, an
operator can set the native auto-compaction threshold in a systemd drop-in for
the local personal `agy-acp-mux.service`.

```ini
[Service]
Environment=ORCHESTRA_AGY_AUTO_COMPACT_OVERRIDE=750K
```

Scope the drop-in to the mux serving the intended personal profile. The setting
is process-wide. A mux serving multiple personal profiles applies the override
to each personal ACP child it starts. The mux forwards the validated value as
`AGY_CLI_AUTO_COMPACT_OVERRIDE`. Accepted values are ASCII decimal integers from
`80K` through `750K` inclusive, with an uppercase `K` and no leading zeros, spaces
or signs. `K` equals 1,000 tokens. Unset or invalid values leave the CLI default
in effect. Hub relay, isolated accounts and tool subprocesses are outside the
scope. Automated Orchestra prompts are unaffected.

The new setting takes effect when the mux receives the updated environment and
spawns a new ACP child. Installing the drop-in and restarting processes are
separate rollout steps. No restart was performed for this change.

## Passive observation and credentials

Readiness, usage API polls, forced refresh and background usage collection never run
version/models/quota commands and never call the network-capable egress verifier.
Live quota stays unknown unless there is a separately obtained observation. Reading
an existing observation never updates its timestamp. Model availability is cached
only from ACP session metadata returned during an explicit turn. Local conversation
SQLite history is historical use, not remaining live quota.

Each canonical profile uses `--gemini-dir <HOME>/.gemini --app-data-dir antigravity-acp`.
Python only checks credential-file presence in that ACP directory; it does not read,
deserialize, copy, refresh or harvest OAuth tokens. Before starting, the profile must
already have explicit `useG1Credits: false` in its ACP settings and `useAiCredits:
false` in common user settings. The adapter refuses missing/permissive settings and
never rewrites them. No automatic migration from legacy per-session HOMEs exists.
The old `scripts/antigravity-login.sh` validation flow is not compatible with the
retired active probe API; it is not an activation procedure for this backend.
No login/account remediation was attempted or authorized here. The retired utility
now refuses before launching a CLI or creating an authentication directory.
Runtime BROWSER is a no-op and canonical file storage is explicit.

## Dispatch and failure boundaries

Only server-authored user provenance may submit consumer ACP input. Agent messages,
cron/timer events, dreaming, retry/auto-continuation and unattributed internal backend
sends are rejected at execution boundaries. Native timer events remain durable and do
not load/wake an Antigravity recipient. Other provider and worker admission policies
are unchanged. Current dreaming code is deterministic local memory curation and has
no model dispatch.

Transport/auth failures, invalid or oversized streams and daemon death close the
profile. Prompt deadlines and unconfirmed cancellation are handled per session.
Already submitted prompts are never replayed. A new caller can reopen a dead
transport through the existing startup guards. Session-local absent-model/unsupported-resume refusals leave
healthy siblings alive. Definite account/ToS bans persist through the existing provider
circuit-breaker with a fixed safe reason. Operator-only manual compact carries
authenticated user provenance through its summary/ack and uses one attempt. Its
per-turn ACK reader is started after send and consumes the actual typed context.
Unknown ACK receipt measurements stay null; refusal restores the prior ID/context.
Cancellation sends session/cancel, holds the profile lock until
the prompt settles, and closes the profile if acknowledgement does not arrive within
two seconds. Cancelling a queued turn never cancels another session. Raw RPC error
bodies and stderr are not published. Missing token/cost telemetry remains unaccounted;
context usage is accepted only from ACP usage_update semantics. USD cumulative cost
is converted to per-turn deltas with a session-owned baseline, including failed turns.
A resumed session with no known baseline first establishes one without charging its
historical total again. Credits are never converted to USD. Standard ACP context
counts do not supply billed input/output/cache totals; these stay explicitly unknown.

## Reproduce offline checks

On the isolated remote worktree, using the existing repository virtual environment:

```sh
scripts/run_antigravity_offline.sh tests/test_antigravity_acp.py tests/test_antigravity_acp_review.py tests/test_antigravity_acp_r2.py tests/test_always_on_agents.py tests/test_runtime_registry.py tests/test_usage_contract.py -q
scripts/run_antigravity_offline.sh --instructions
```

The wrapper needs passwordless sudo for an ephemeral network namespace. It leaves
production networking untouched, enables loopback only, drops back to kesha with an
empty environment, and runs nice=10. Python audit guards additionally reject external
DNS/connections, any executable except the exact fake peer, production checkout/data
and private-home access, including native sqlite3.connect URI/path checks. The fake
is controlled code, not a filesystem sandbox, and does not inherit Python audit hooks.
The interpreter's existing `.venv` is read-only input.
Failure to establish isolation aborts verification; there is no live fallback.

The mock HTTP stand runs on 127.0.0.1:18889 inside that namespace, uses independent
SQLite, actual Orchestra POST send, AgentSession event handling, usage/chat SSE routers and
the real backend adapter, with synthetic operator authorization. It
replaces the production lifespan with a short-lived test lifespan; Telegram, cron,
bootstrap and automatic recovery are not started. The stand is stopped after testing.
It is not an assertion that the full production bootstrap was exercised.

Evidence, including red legacy acceptance results, is under
`.orchestra/tasks/agy-acp-safe-20261116/`. Existing frozen tests were not weakened or
rewritten; legacy NDJSON/token-copy expectations still require a reviewed migration
before merge readiness.

## Interface alternatives

- [Direct ACP](https://antigravity.google/docs/cli/acp/) exposes official CLI sessions,
  streamed updates, model metadata and cancellation. It fits the technical adapter;
  protocol support does not resolve consumer-plan authorization.
- [Continuous stream-json CLI](https://antigravity.google/docs/cli/headless) is a
  technical multi-turn alternative. It was not implemented alongside ACP.
- [Official Antigravity Python SDK](https://antigravity.google/docs/sdk/overview)
  manages agent state/tools with a compiled runtime. Documented API-key, Enterprise
  ADC and local-model auth do not establish a personal Pro OAuth replacement. Calling
  it merely a wrapper around the installed agy CLI is inaccurate.
- [Google GenAI SDK](https://ai.google.dev/gemini-api/docs/libraries) targets programmatic
  Gemini/Vertex APIs with separate auth, quotas and billing. It is not an authorized
  automatic fallback. No API route, key, subscription or billing change was added.

Latest bounded correction/checks and unresolved timeout: `.orchestra/tasks/agy-acp-safe-20261116/r2/report.md`. Overall acceptance remains RED.

## Receipt submission boundary (focused R3 correction)

For ACP receipt sends, profile/model preflight precedes the canonical DISPATCHING
hook. That hook runs directly before session/prompt bytes enter stdin. SUBMITTED
requires local write+drain completion, not merely scheduling _run; it does not mean
model acceptance or turn success. Failed preflight stays FAILED_BEFORE_SUBMIT;
missing write proof after dispatch stays DELIVERY_UNKNOWN with no replay. The real
per-turn reader runs while submission waits outside the session lifecycle lock,
so queued/backpressured input stays interruptible. Direct/initial receipt state
machines are unchanged. Evidence: task submission/report.md; overall gate remains RED.

## Foreground mock wave (2026-11-17)

Native permission/interaction choice RPCs now bridge to operator chat/TG callbacks,
not deferred mailbox approvals or new model prompts. Ordered segments/tool snapshots
are stored by the ACP-only journal path; canonical receipts remain unchanged. Primary
TG delivery has an immutable chunk outbox and durable cursor; unknown external sends
block, never auto-replay. Exact supported/unsupported capabilities are exposed through
AntigravityBackend.foreground_capabilities and authenticated native-request capabilities.

This remains MOCK ONLY, overall RED. Latest248scoped checks passed, but full browser
renderer acceptance remains OPEN after bounded fixture failures; static selector fix
was not rerun. No claim of system-priority role append, keyring autodetection, account
switch detection, v2, background/swarm or complete T3 parity. Detailed matrix, command,
raw failures and cleanup: .orchestra/tasks/agy-acp-safe-20261117/report.md.
