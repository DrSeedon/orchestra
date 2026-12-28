# Opt-in acceptance contracts

The server permits new v2 contracts only when `ORCHESTRA_GOAL_V2_WRITES=1`.
An unset flag or any other value leaves the writer off. Enable it only after
the tolerant reader and downgrade tool are deployed and verified on every
node sharing the task repository. Keep that reader as the rollback floor.
Turning the flag off stops contract edits and creation. Existing v2 records
remain readable and unrelated task edits preserve them. Older readers require
a separate, reviewed offline export via `scripts/downgrade_task_acceptance.py`.

With the writer off, execution also stops by default. To finish existing
assignments, explicitly set `ORCHESTRA_GOAL_V2_DRAIN=1`. This allows verification,
verified completion and merge admission for current v2 contracts, including
declaration-only merges. All existing evidence and assignment checks still
apply. Drain alone cannot create, edit, clear or rebase a v2 contract. Unset
drain after the remaining work has landed. Only the exact value `1` enables
either switch.

An authenticated orchestrator or sub-orchestrator can supply flat strings to
`spawn_worker`, `task_create` and `task_update` or their HTTP equivalents.

| Field | Meaning |
| --- | --- |
| `accept_criterion` | Describe the expected result. A criterion alone declares a goal without verifying it. |
| `accept_command` | Register a literal acceptance command for later verification. |
| `accept_env` | The only supported profile is `default`. Environment assignments and mappings are rejected. |

Use at least a criterion or a command to create a goal. To edit an existing
task use `task_update`. Spawn fields apply to newly allocated worktree tasks.
The legacy command names are `auto_task_acceptance_command` on spawn and
`acceptance_command` on tasks. Conflicting aliases fail. Legacy-only creation
retains its original format. Updating a v2 command through a legacy alias
keeps the v2 contract. Legacy clear fields cannot remove a v2 contract.
Explicit required oracles retain their complete manifest requirements.

Creation resolves the local spawn base branch or the task project's Git HEAD
once. The record stores the commit, the blob IDs for selected existing inputs,
applicable pytest configuration and conftest files, and separate paths for
new test files. Use explicit repository-relative test selectors or a manifest.
Selectors such as `tests/test_example.py::test_case` pin the file. The writer
does not execute the command, infer paths from shell scripts or confer a
verification result. A missing test at the base is never proof of a change.

Pinned tests that import numeric limits from unpinned product code can falsely
earn `pinned` + `red_green` when only the limit changes. Use a literal in the
pinned test so the unchanged measurement still fails (`candidate_failed`), or
list the limits file in `acceptance_manifest` so edits trigger `oracle_input_mutated`.

Repeat the same delivery ID or task request key and inputs after a lost
response. Git movement does not change the stored baseline. Contract edits
advance the revision and keep the original base. Changing selected paths
requires the repository containing that commit to remain available.

## Changing a live assignment

When adding a goal to an assigned worker, the parent uses `task_update` as
usual. The server pins the unique merge base of the worker branch and the
assignment's recorded local target branch. The current checkout of the
project does not select the base. Missing or conflicting bindings fail closed.

For an explicit change, read `task_get(par="V-1")` first. Use its
`task_revision` as `expected_revision` in one standalone request. Only the
current parent can change a bound goal. A merge reservation blocks either
action. The server records the actor, action and time in Git, increments
the acceptance revision and invalidates earlier proof.

```python
task_update(par="V-1", accept_action="rebase_base",
            expected_revision=task_revision, rebase_base=upstream_commit_id)
task_update(par="V-1", accept_action="clear", expected_revision=task_revision)
```

Choose one action per revision. For `rebase_base`, pass the full commit ID
of a strict descendant of the old base reachable from the assigned target.
The server refreshes the pinned inputs and absent paths. A worker-only
commit, tag or branch expression is refused. Reconcile the worker with the
new base and submit fresh verification before merging.

`clear` removes the entire goal, including its command and required gate,
and leaves an empty audited v1 contract. The task identity and original
creation key stay unchanged. Before assignment, the current goal author
can also clear a new or backlog task. Rebasing requires an assigned target.
After a lost response, read the current revision and action before retrying.
