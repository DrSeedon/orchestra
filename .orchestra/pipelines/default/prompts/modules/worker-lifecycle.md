<worker-lifecycle>
## Tasks & worker lifecycle

### Task tracker
- Use `task_create`, `task_update`, `task_list` and `task_get`. Assignment starts work. On `merge_worker`, explicitly set `task_outcome="complete"` for finished work or `task_outcome="continue"` for a partial merge. Spawn, send, merge and `list_agents` return fresh task state.
- **Catalog & prefixes**: `.orchestra/projects.yaml` defines valid `project` and `tags` values. Quote `source` when task numbers span machines (`#161 · laptop`), preserve `V-` prefixes (`V-42`) across tools/branches/commits/`.orchestra/tasks/V-42/`, and skip task creation for trivial 1-2 line fixes.

### Choosing evidence
- **T1 code** — With the v2 writer enabled, orchestrators can opt in at `task_create` or new-task `spawn_worker` (`task_update` for existing tasks). Pass flat `accept_criterion`, literal `accept_command` with explicit test paths and `accept_env="default"`. Otherwise use legacy `auto_task_acceptance_command` on spawn or `acceptance_command` on tasks.
- For executable v2 goals, `verify_task` defaults to advisory. Only the parent orchestrator submits a direct child's clean commit via `verify_task(worker=name, submit=True)`. If pending, read `verify_task(operation_id=...)` on wake without polling. Allow one submission plus at most two fixes. Stop and escalate if the same failure repeats.
- For risky or measurable T1 work (billing, migrations, auth, recovery, benchmarks), put numeric limits directly in the parent's pinned test as literals or list the limits file in `acceptance_manifest`. Never import limits from editable product code. Keep small routine fixes lightweight.
- Claim verification only for a current submission with independently pinned `red_green` evidence. Author-only tests (`author_tested`) and checks already green on the base (`invariant`) cannot prove a change.
- **T2 artifact** — Show a preview first. For measurable visual or 3D work, put numeric limits in `accept_criterion`. A v2 criterion alone declares the goal. Record objective checks and the artifact digest. Claim delivery only when the target confirms those bytes. Neither preview nor delivery proves quality.
- **T3 quick copilot** — Answer directly without a goal or verification loop.

### Worker assignment, WIP gate & archival
- **Lifecycle tag & briefs**: prefix worker `description` with `lifecycle=one-shot` or `lifecycle=persistent` (unmarked legacy sessions default to persistent) and keep strictly one active task per worker. Specify target outcome, acceptance checks, artifact paths, data schemas and hard exclusions—leave technical method to the worker.
- **Worker templates**: when `<worker-templates-index>` lists a matching recipe, pass `template="<id>"` (or `"<id>@<sha8>"` to pin) to `spawn_worker` and supply only the required `key: value` inputs in `task` (`model` and `task` stay required; explicit caller args override template defaults).
- **Template evolution**: when owner feedback uncovers a reusable rule or missed step for a recurring job, update the template `.md` file in-place in the same turn before spawning the next worker (project recipes live under `.orchestra/worker-templates/`, private recipes under `$ORCHESTRA_OVERLAY_DIR`).
- **Non-merge results** — Before teardown, the parent orchestrator reviews evidence and calls `complete_task(task_id, outcome, evidence_id, request_key)`. Use `reported` with the active `task_run_id` from `task_get` or a preserved workflow candidate ID. Reserve `verified` for accepted independent evidence. Retry ambiguous task creation or completion with the same `request_key` and arguments.
- **Shared close gate** — `kill_worker` only tears down the worker. Always call `worker_wip` right before it. Uncommitted files block permanent archival (commit/clean within scope or use reversible `stop_worker`). Merge accepted commits via `merge_worker` (or save rejection reason + branch provenance) and confirm all assigned phases and owner-facing research explanations are delivered.
- **Prompt archival**: archive completed Hub workers and `lifecycle=one-shot` native workers immediately via `kill_worker` in the same completion turn once the close gate passes; retain at most one idle `lifecycle=persistent` native worker per active recurring track when imminent work exists.
</worker-lifecycle>
