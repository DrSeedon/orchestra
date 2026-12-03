# V-1336 · Orchestra tool-error audit

**Start with `kill_worker` receipt recovery and the `spawn_worker.owned_dirs` schema.** Antigravity recorded 25/27 archive read timeouts and 12/12 ownership schema or encoding failures in 7d/30d. The largest diagnostic gap was 62/137 ACP failures with a blank payload or no diagnostic. Fixing those records will improve attribution. A three-day digest with a silent default would have surfaced four clusters in the last observed window.

## Scope and counts

| Source | Start UTC, inclusive | End UTC, exclusive | Rows or reports |
| --- | --- | --- | ---: |
| `tool_errors`, 7 days | 2026-11-26 19:21:42 | 2026-12-03 19:21:42 | 1,032 |
| `tool_errors`, 30 days | 2026-11-03 19:21:42 | 2026-12-03 19:21:42 | 3,566 |
| Bug report headings, 14 days | 2026-11-19 19:21:42 | 2026-12-03 19:21:42 | 5 |

Queried `/home/kesha/orchestra/data/orchestra.db` using SQLite URI `mode=ro` and `PRAGMA query_only=ON`. The breakdowns and receipt lookups used a consistent read transaction. All scopes and runtimes were included, with no error-row sampling. All 3,566 rows had second-resolution UTC timestamps and a tool-use ID. The collector marker was 2026-08-03 06:29:02 UTC. Actual records in the 30-day window span 2026-11-04 00:42:08 to 2026-12-03 19:21:35 UTC. Counts describe recorded failed tool results. The table lacks successful-call denominators, actual retry costs and operation latency. The collector requires an identified result with `is_error`, retains the first failure for a runtime and tool-use ID, and caps error text at 4,000 characters. [Collector](../../../app/session.py#L3235) · [Storage](../../../app/db.py#L2938) · [Identity index](../../../app/schema.sql#L750)

Source inspected at `9097f9f2004eff0fefa7e57604800a2d464176fe`. Repository Python resolved `app` to `/home/kesha/orchestra/worktrees/home-kesha-orchestra/tool-errors-audit-v1336/app/__init__.py`. The live process cwd was `/home/kesha/orchestra`. Historical rows can reflect older versions. The audit SHA establishes the inspected implementation.

| Runtime | 7d | 30d |
| --- | ---: | ---: |
| `codex` | 492 | 2,519 |
| `hub` | 287 | 635 |
| `antigravity` | 252 | 365 |
| `harness` | 1 | 47 |
| All other runtime values | 0 | 0 |
| **Total** | **1,032** | **3,566** |

### Normalized signatures

Each row enters one bucket. Classification first branches on shell tool, then checks empty payloads, specific field and transport signatures, merge states, and generic validation, permission, missing-resource and connector markers. It matches stable phrases case-insensitively. Shell precedence is no diagnostic, permission, missing path or dependency, timeout, then other. Shell markers can occur in subprocess logs or test output, so they describe the output and do not establish the failure mechanism. The full breakdown by tool follows in the appendix.

| Signature | 7d | 30d |
| --- | ---: | ---: |
| Command / other exit or invocation failure | 444 | 1975 |
| Command / missing path or dependency | 131 | 731 |
| Command / timeout | 148 | 287 |
| Other or unclassified | 31 | 112 |
| External MCP/browser/network other | 35 | 76 |
| Command failure with no diagnostic | 32 | 49 |
| Orchestra failure with no payload | 25 | 48 |
| Other failure with no payload | 5 | 40 |
| Other not found or no worktree | 20 | 39 |
| Command / permission | 8 | 35 |
| Archive transport timeout | 25 | 27 |
| Other merge safety/review/test gates | 19 | 22 |
| Other Orchestra transport timeout | 17 | 21 |
| Quota or rate limit | 16 | 16 |
| Spawn owned_dirs schema/encoding | 12 | 12 |
| Message recipient not found | 10 | 11 |
| Permission/admission/workspace boundary | 3 | 10 |
| Send delivery_id UUID validation | 6 | 9 |
| Merge HEAD drift or busy | 8 | 8 |
| Other schema/input validation | 7 | 8 |
| Spawn task or name collision | 8 | 8 |
| ACP read_file requires absolute path | 7 | 7 |
| Orchestra tool discovery | 7 | 7 |
| Merge dirty worktree | 6 | 6 |
| Hub archive safety gate | 1 | 1 |
| Temporary rule id alias | 1 | 1 |

**Expected or external outcomes.** Shell tools account for 763/3,077 rows (73.9%/86.3%). Codex records a nonzero shell exit as a tool error. The 16/16 spawn quota refusals preserve model admission. The 1/1 Hub archive block was a pending-request condition. Keep that guard and expose a typed reason and safe retry condition if it recurs. The 3/10 explicit permission/workspace denials, ordinary shell results, and unrelated connector or browser failures do not justify weakening permission, quota or isolation. Most missing files are caller or task state. Of the 19/22 other merge-gate rows, nine matched durable test-gate receipts (eight test failures and one mutation-gate failure, all in 7d). Seven publication-guard markers (five in 7d) matched durable failures after passed or skipped tests. The remaining six rows include conflicts and diff-budget or task gates. Dirty, busy and stale-HEAD checks below also preserve safety. Their improvement opportunity is to surface the state earlier. [Codex shell mapping](../../../app/backend_codex.py#L2262) · [Hub archive check](../../../app/manager.py#L1433) · [Merge gate](../../../app/merge_operations.py#L2179) · [Publication guard](../../../app/forbidden_strings.py#L490)

The 11 hypotheses touch 169/254 disjoint rows (16.4%/7.1% of all errors). They cover 169 of 179 screened candidate rows in 7d (94.4%) and 254 of 265 in 30d (95.8%) when the remaining schema/input bucket (7/8) and the explicit `worker_wip` no-worktree signature (3/3) are included for screening. This is coverage of identifiable friction candidates, including observability gaps and valid precondition failures. The 31/112 unclassified rows and missing diagnostics limit any claim about the full underlying defect population.

### Skill papercuts and bug reports

- **Skill papercuts.** No dedicated SQLite table, papercut KV key, or matching `tool_errors` tool name was found. The 30-day window contained 202,934 `logs` rows of type `tool`, `tool_use`, `tool_result` or `tool_update` with zero matches for `skill_papercut` in the tool-name field. A tracked `.orchestra/` text search and live `.orchestra/` filename scan found no papercut entries. The feature was introduced on Dec 3 at 15:37:35 UTC (commit time). Its default `~/.claude/skill-papercuts.jsonl` was absent and the live service process had no `ORCHESTRA_SKILL_PAPERCUTS_LOG` override. Child-specific overrides and provider-side history were outside this check. The recorder can return success after an `OSError`, so absence of the file cannot establish absence of friction. [MCP tool](../../../app/mcp_stdio.py#L571) · [Recorder](../../../app/mcp_skills.py#L221)
- **Bug inbox.** Missing resource `/home/kesha/orchestra/data/bug_reports/` (ENOENT). The current writer resolves its base through `STATE_DIRECTORY`, `XDG_STATE_HOME`, or the user state directory. Both overrides were unset in the live process. The effective source was `~/.local/state/orchestra/bug-inbox/records/`. All 273 Markdown files had parseable UTC headings, spanning Aug 3 through Dec 2. There was no legacy file or heading on either cutoff minute. Five reports fell within the 14-day window. Two mention unknown-tool failures involving spawn or merge (Nov 25, Dec 1). The Dec 2 report mentions message delivery. The other two Nov 25 reports concerned MCP access or visibility. Report themes corroborate affected surfaces. They were not added to the DB counts or joined to individual failures. [State resolution](../../../app/routes/system.py#L3011) · [Writer](../../../app/routes/system.py#L3260)

## Ranked improvement hypotheses

Counts are 7d/30d. Expected reductions are **percentage points of all recorded errors**, using denominators of 1,032 and 3,566. Each range uses its stated prevention assumption under the same workload. Verify future results using attempts as the denominator, plus repeated calls and time to recovery.

### 1. Give worker archival a durable receipt

**25/27, Antigravity `kill_worker`.** Signature `HTTP transport error: ReadTimeout`. The tool inherits the 30 s HTTP deadline. The DELETE route waits for Git preconditions and `manager.remove`, which can include a remote Hub check or archive, backend teardown and worktree cleanup. The failed result does not tell the caller whether archival later completed. The DB identifies the calling runtime and cannot establish the target runtime for the 27 calls. [MCP transport](../../../app/mcp_stdio.py#L845) · [Tool](../../../app/mcp_stdio.py#L2462) · [DELETE](../../../app/routes/sessions.py#L2482) · [Removal](../../../app/manager.py#L1510)

Add a durable archive operation keyed by caller operation ID and persisted target session ID. Return an accepted receipt within 2 s and expose status or a completion wake. Preserve existing checks inside the operation and require exact retry of force and target parameters. As an interim experiment, test a 90 s read budget with phase timings and explicit outcome-unknown recovery via status. Simulate 35 s and 100 s archive tails, duplicate IDs, disconnect, restart after acceptance, newly dirty worktree and Hub pending request. Assert a single archive and an explicit refusal when appropriate. **Effort L, risk M.** At 60–90% prevention, **1.45–2.18 pp / 0.45–0.68 pp**.

### 2. Preserve failure diagnostics through ACP

**62/137, Antigravity.** 32/49 `run_command` rows carry a no-diagnostic marker, 25/48 Orchestra results have an empty payload, and 5/40 other results have an empty payload. The largest blank Orchestra tools were `merge_worker` (13/20), `spawn_worker` (3/10) and `send_message` (1/6). Signature `status=failed; no diagnostic output`. The ACP reducer renders displayable `content` and `rawOutput` and synthesizes fallback text only for one command case. The DB deduplicates by ID, so a first blank failure can remain blank even if a later revision contains detail. The late-revision explanation needs a trace replay. [ACP reducer](../../../app/acp_tools.py#L93) · [Event bridge](../../../app/backend_antigravity.py#L951) · [DB insert](../../../app/db.py#L2938)

Carry a bounded structured code and canonical tool target when present. Record `FAILED_NO_DIAGNOSTIC` with source and revision when absent. On a later terminal failure revision for the same ID, enrich an originally blank diagnostic field and preserve count, timestamp and display history. Replay blank then populated revisions, a failed call with no payload, and a completed empty result. Assert one failure row, correct success semantics and sanitized digest output. **Effort M, risk M. Expected direct reduction 0.00 pp / 0.00 pp.** Target at least 95% mapped to a structured cause or explicit unknown.

### 3. Bound and attribute other local MCP read timeouts

**17/21, Antigravity 17/20 and Harness 0/1.** Signature `ReadTimeout`. Affected calls include `send_message` 5/5, `search_logs` 1/5, `merge_worker` 3/3, `worker_wip` 3/3, `list_agents` 2/2, `send_files` 1/1, and the Antigravity wrapper with unresolved inner target 2/2. Current `worker_wip` does synchronous Git work inside an async route. Log search bounds its candidate scan, list sessions offloads its snapshot, and current merge submission uses a 120 s budget with receipt recovery. The historical blocked phases are unknown. [MCP API](../../../app/mcp_stdio.py#L845) · [Merge recovery](../../../app/mcp_stdio.py#L3263) · [WIP route](../../../app/routes/sessions.py#L4139) · [Search scan](../../../app/db.py#L1883) · [List route](../../../app/routes/sessions.py#L449)

Record endpoint template, connect/read phase, elapsed time and durable acceptance state. Offload WIP Git calls with a per-command deadline and a route budget below the client read budget. For keyed writes, return acceptance after durable admission and recover with the same receipt ID. Replay slow Git, DB and delivery fixtures alongside list/status traffic. Measure per-endpoint timeouts and verify a single mutation under a lost response. **Effort M, risk M.** At 25–60% prevention, **0.41–0.99 pp / 0.15–0.35 pp**.

### 4. Accept native arrays for spawn ownership

**12/12, Antigravity.** Nine direct `spawn_worker` JSON-decoding errors and three wrapper validation errors. Signature `owned_dirs: Input should be a valid string (input_type=list)`. The MCP parameter is `str` and the function decodes a JSON string. The API request already requires `list[str]`. [Spawn schema and parser](../../../app/mcp_stdio.py#L1428) · [API model](../../../app/routes/sessions.py#L280) · [Ownership normalization](../../../app/workspace.py#L3506)

Declare `owned_dirs: list[str] | str | None = None` and advertise native arrays first. Parse legacy JSON string arrays once, require string elements, and pass the array to the existing API and path normalizer. For malformed strings return the field error and a native array example. Exercise direct and deferred MCP calls, valid arrays and legacy strings, empty inputs and invalid encodings. Assert identical normalized ownership and no allocation for malformed input. **Effort S, risk S.** At 75–100% prevention, **0.87–1.16 pp / 0.25–0.34 pp**.

### 5. Show merge readiness and the exact reviewed HEAD in one read

**14/14, Antigravity `merge_worker`.** Six dirty worktree, six accepted-HEAD drift, and two busy rejections. Signature `Worker HEAD changed after explicit work acceptance`. The merge operation correctly pins a full SHA and validates it again. The existing `worker_wip` path has a conditional review summary and a client formatted mostly as text. It lacks a structured snapshot of both worker and target readiness. Merge already supplies recovery actions for dirty or busy conditions. [WIP tool](../../../app/mcp_stdio.py#L3528) · [Live merge recheck](../../../app/routes/sessions.py#L3123) · [Admission](../../../app/merge_operations.py#L2636) · [Recovery codes](../../../app/merge_operations.py#L1322)

Add a read-only readiness payload to WIP or a compact preflight endpoint containing worker/target HEADs, dirty flags, worker state and actionable codes. Attach `worker_head` regardless of review assignment when a worktree exists. Require fresh inspection and explicit acceptance after drift. Test clean and dirty sides, busy or waiting workers, and changes between preflight and apply. Keep mutation-time checks and track repeat rejections with unchanged worker identity and state. **Effort M, risk S.** At 25–50% prevention, **0.34–0.68 pp / 0.10–0.20 pp**.

### 6. Disambiguate native message recipients from Orchestra sessions

**10/11, Antigravity bare `send_message`.** Signature `recipient not found`. The ACP reducer preserves non-MCP native names. Orchestra's delivery builds an authenticated scoped `/api/sessions/{name}/send` request and uses a receipt. The observed wire names suggest native recipient lookup. The table cannot verify the intended namespace. [ACP naming](../../../app/acp_tools.py#L55) · [ACP tool guidance](../../../app/backend_antigravity.py#L1170) · [Orchestra delivery](../../../app/mcp_stdio.py#L1713) · [Scoped route](../../../app/routes/sessions.py#L1136)

Replay native and Orchestra sends from ACP. If the names are ambiguous, include the exact discovered Orchestra schema or lazy invocation in guidance and label the native tool by its namespace. Verify routing and invalid-recipient behavior with separate native and Orchestra recipients. **Effort S, risk S.** At 0–70% prevention pending attribution, **0.00–0.68 pp / 0.00–0.22 pp**.

### 7. Make delivery IDs easy to use correctly

**6/9, Antigravity `mcp__orchestra__send_message`.** Signature `delivery_id must be a UUID`. Omission generates a UUID. An invalid supplied value stops the call before HTTP. On an ambiguous response, the caller needs an identifier it can reuse. [MCP send validation and recovery](../../../app/mcp_stdio.py#L1713)

Describe the optional field as UUID-formatted in the MCP schema, provide an example and explain omission for ordinary sends. Return the generated ID in all ambiguous or accepted responses. If representative clients cannot reliably supply UUIDs, consider a bounded opaque `idempotency_key` deterministically mapped to a UUID scoped to caller and tool. Keep same-key/changed-payload conflict handling. Test omission, canonical UUID, malformed input, timeout plus replay and content mismatch. **Effort S for schema, M for new alias, risk S.** At 50–90% prevention, **0.29–0.52 pp / 0.13–0.23 pp**.

### 8. Give spawn conflicts a usable preflight and recovery target

**8/8, Antigravity `spawn_worker`.** Four name conflicts, three already-assigned tasks and one task lookup failure. Signature `task already assigned to worker`. The API resolves the task in scope and binds it exclusively. The database distinguishes an existing holder from a task revision race. [Spawn contract](../../../app/mcp_stdio.py#L1428) · [API creation](../../../app/routes/sessions.py#L548) · [Task binding](../../../app/db.py#L627)

Surface structured same-scope actions for name in use, task already bound and task missing before allocation. Include an existing worker identity only when visible under current authorization. Teach callers to reuse the existing receipt and worker for the same task and obtain a new task for a new worker. Preserve atomic checks. Test duplicate name, same task or receipt replay, stale task, cross-scope references and concurrent creates. **Effort M, risk S.** At 25–60% prevention, **0.19–0.47 pp / 0.06–0.13 pp**.

### 9. Verify discovery recovery on resumed ACP sessions

**7/7, Antigravity.** Two `task_create` failures and one each for `list_agents`, `send_message`, `set_timer`, `spawn_worker` and `task_update`. Signature `Unknown tool`. Compact discovery exposes eager tools and a deferred wrapper. ACP registrations have a session-derived name and lazy-call guidance. The branch already includes fixes `47816d898` and `4dc4c22b2`. Six rows predate the latter commit time and one follows it. A commit time is a comparison point, with live activation unverified. [Discovery list and dispatch](../../../app/mcp_stdio.py#L300) · [ACP guidance](../../../app/backend_antigravity.py#L1170) · [Registration](../../../app/backend_antigravity.py#L1438)

In a fixture preserving a resumed ACP catalog, verify discovery and invocation for eager and deferred tools. If stale direct calls recur, return the currently valid lazy invocation when the target is offered to the same caller and refresh discovery on reconnect. Replay two distinct sessions and a restricted role. Verify that guidance preserves permission and disabled-tool enforcement. **Effort S for verification, M for remediation, risk S.** At 0–50% historical prevention, **0.00–0.34 pp / 0.00–0.10 pp**.

### 10. Supply the ACP workspace root for native reads

**7/7, Antigravity native `read_file`.** Signature `failed to parse path: path is not absolute`. The native parser rejects the path before the generic reducer can render a helpful message. The ACP client routes filesystem callbacks to registered session handlers. The exact rejection text is outside this repository. [ACP callback dispatch](../../../app/antigravity_acp.py#L586) · [ACP guidance](../../../app/backend_antigravity.py#L1167)

Include the exact session cwd in ACP instructions with an absolute-path example, and surface a one-step correction for the specific parse error. Resolve relative paths only if a verified local relay receives them and can canonicalize under the existing workspace boundary. Test nested paths, traversal, symlink escape and valid absolute paths across fresh and resumed sessions. **Effort S, risk S for guidance.** At 0–70% prevention, **0.00–0.47 pp / 0.00–0.14 pp**.

### 11. Accept the returned temporary-rule ID spelling

**1/1, Antigravity deferred Orchestra wrapper.** Signature `ValidationError: rule_id — Field required (input key id)`. Update and removal require `rule_id`, while the rule-list response uses `id`. The wrapper result identifies the field but does not identify whether update or removal was attempted. [Rule list, update and remove](../../../app/mcp_stdio.py#L2410)

At the MCP boundary for both tools accept `id` as an alias of `rule_id`, reject conflicting pairs and validate before HTTP. Keep the canonical endpoint and scope checks. Exercise direct and deferred calls with both spellings, omitted values, conflicts and a cross-scope rule ID. **Effort S, risk S.** At one prevented row under the observed input pattern, **0.10 pp / 0.03 pp**.

## Three-day digest on `orchestra-cron`

The live session registry showed one idle `orchestra-cron` on local `gpt-6-luna` (Codex backend), with zero rows in the durable timers table for that recipient. This does not inventory operating-system cron. Use a durable scheduled interval of **259,200 seconds**, anchored at a UTC due time, and consume adjacent non-overlapping UTC windows. A deterministic read-only collector aggregates first. Luna summarizes qualifying changes and ends silently when none qualify. A weekly rollup can reuse those counts. Deliver only to the project orchestrator with a window-start idempotency key and an outbox receipt. [Timer tool](../../../app/mcp_stdio.py#L5345) · [Scheduling and outbox](../../kb/always-on-agents.md)

**Exact threshold.** Allowlist owner-controlled failure families with a verified route or a defined telemetry gap. Group by runtime, tool family and normalized signature. Canonicalize aliases and registered wrapper targets when available. Collapse repeat wire results by runtime/tool-use ID and count distinct `(scope, session)` privately. A family qualifies when its current three-day count is **at least 6** across **at least 3 distinct sessions**, and is **at least twice the preceding three-day count and at least 4 rows higher**. Report a qualifying family once, then again only if its current count is at least twice and at least four greater than the last reported count, or it drops below threshold and requalifies. Publish at most five entries per digest, ordered by count increase. Include current/prior count, distinct-session count, runtime, canonical tool, one static sanitized signature and a next verification step. Add errors per 100 attempts when call denominators become available.

Exclude ordinary shell results, external connector failures, expected quota/admission/permission blocks, merge test results, and first-hit dirty, stale or busy refusals. Keep native messaging and native read path counts in private diagnostics until attribution is confirmed. Treat unknown-tool as eligible only when repeated after the discovery fix is verified on live fresh and resumed sessions. Use separate service health checks for outages. Group no-diagnostic outcomes under one ACP diagnostic family and split archive timeouts from other internal timeouts. Publish counts and fixed labels without free-form payloads.

**Retrospective check.** Current `[2026-11-30 19:21:42, 2026-12-03 19:21:42)` had 720 total rows. Prior `[2026-11-27 19:21:42, 2026-11-30 19:21:42)` had 181. Four allowlisted groups qualify.

| Antigravity family | Current | Prior | Current distinct sessions |
| --- | ---: | ---: | ---: |
| ACP failed result without diagnostics | 58 | 3 | 13 |
| Archive transport timeout | 23 | 0 | 4 |
| Other Orchestra transport timeout | 15 | 2 | 6 |
| Spawn ownership schema or encoding | 12 | 0 | 6 |

The UUID cluster had five current rows. Discovery and native read-path failures each had seven rows across two sessions. All three are below a threshold before allowlist decisions. Keep merge and spawn state conflict counts in diagnostics and track repeat attempts once preflight follow-through can be measured. No timer was created.

## Appendix · exact tool counts

The table covers all 66 stored tool names. Registration suffixes are masked and grouped on the last two lines. All three registered wrapper names belong to Antigravity and had 3/3, 3/3 and 1/1 rows. Inner targets are named only where the validation message identifies them.

| Stored tool name | 7d | 30d |
| --- | ---: | ---: |
| `Bash` | 730 | 2993 |
| `mcp__orchestra__merge_worker` | 49 | 59 |
| `read_file` | 22 | 54 |
| `Read` | 3 | 50 |
| `run_command` | 33 | 50 |
| `mcp__orchestra__spawn_worker` | 40 | 47 |
| `bash` | 0 | 34 |
| `mcp__orchestra__kill_worker` | 30 | 34 |
| `mcp__orchestra__send_message` | 18 | 26 |
| `Edit` | 3 | 21 |
| `manage_task` | 4 | 13 |
| `mcp__codex_apps__google_drive.list_folder_page` | 11 | 11 |
| `send_message` | 10 | 11 |
| `read` | 0 | 10 |
| `edit_file` | 5 | 9 |
| `mcp__orchestra__task_create` | 9 | 9 |
| `mcp__codex_apps__google_drive.get_presentation` | 0 | 8 |
| `mcp__codex_apps__google_drive.search` | 3 | 8 |
| `mcp__orchestra__worker_wip` | 7 | 8 |
| `Run manage_task` | 3 | 7 |
| `mcp__orchestra__search_logs` | 1 | 7 |
| `search_web` | 1 | 7 |
| `t3-code.preview_evaluate` | 7 | 7 |
| `t3-code.preview_snapshot` | 6 | 6 |
| `mcp__codex_apps__google_drive.get_profile` | 1 | 4 |
| `mcp__holst__download_assets` | 0 | 4 |
| `t3-code.preview_open` | 0 | 4 |
| `browser navigate` | 3 | 3 |
| `mcp__codex_apps__google_drive.get_file_metadata` | 0 | 3 |
| `mcp__holst__use_holst` | 0 | 3 |
| `mcp__orchestra__list_agents` | 3 | 3 |
| `mcp__codex_apps__google_drive.fetch` | 0 | 2 |
| `mcp__codex_apps__google_drive.get_document` | 0 | 2 |
| `mcp__codex_apps__google_drive.get_presentation_comments` | 0 | 2 |
| `mcp__holst__resolve_board` | 0 | 2 |
| `mcp__orchestra__bg_create` | 2 | 2 |
| `mcp__orchestra__notify_user` | 2 | 2 |
| `mcp__orchestra__publish_artifact` | 0 | 2 |
| `mcp__orchestra__send_file` | 2 | 2 |
| `mcp__orchestra__send_files` | 2 | 2 |
| `mcp_websearch_search` | 0 | 2 |
| `playwright.browser_navigate` | 2 | 2 |
| `schedule` | 2 | 2 |
| `t3-code.preview_navigate` | 2 | 2 |
| `write_file` | 2 | 2 |
| `Run mcp_t3-code_t3_tools_call` | 0 | 1 |
| `browser close` | 1 | 1 |
| `call_mcp_tool` | 0 | 1 |
| `hub` | 1 | 1 |
| `mcp__codex_apps__google_drive.batch_update_presentation` | 0 | 1 |
| `mcp__codex_apps__google_drive.list_file_revisions` | 0 | 1 |
| `mcp__codex_apps__google_drive.list_folder` | 1 | 1 |
| `mcp__holst__get_screenshot` | 0 | 1 |
| `mcp__orchestra__bg_cancel` | 0 | 1 |
| `mcp__orchestra__set_timer` | 1 | 1 |
| `mcp__orchestra__task_update` | 1 | 1 |
| `mcp_orchestra_get_worker_info` | 0 | 1 |
| `mcp_orchestra_worker_wip` | 0 | 1 |
| `read_image` | 0 | 1 |
| `t3-code.preview_hover` | 1 | 1 |
| `t3-code.preview_press` | 1 | 1 |
| `t3-code.t3_thread_read` | 0 | 1 |
| `mcp_orchestra_<registration>_orchestra_tool_call` (3 wire names) | 7 | 7 |
| `mcp_orchestra_<registration>_worker_wip` (1 wire name) | 0 | 1 |

~~~sql
SELECT ts, runtime, tool_name, error_text, session_name, scope, tool_use_id
FROM tool_errors
WHERE ts >= :start_utc AND ts < :end_utc;
~~~

**Verification.** Reconciled SQL aggregates for both windows against the signature and tool tables. Checked matching durable merge receipts and code paths at the audit SHA. Estimates are design hypotheses. The digest rule was replayed on the observed three-day windows. No program code, runtime state, service or production configuration was changed.
