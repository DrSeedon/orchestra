# Opt-in acceptance contracts

The server permits new v2 contracts only when `ORCHESTRA_GOAL_V2_WRITES=1`.
An unset flag or any other value leaves the writer off. Enable it only after
the tolerant reader and downgrade tool are deployed and verified on every
node sharing the task repository. Keep that reader as the rollback floor.
Turning the flag off stops contract edits and creation. Existing v2 records
remain readable and unrelated task edits preserve them. Older readers require
a separate, reviewed offline export via `scripts/downgrade_task_acceptance.py`.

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
keeps the v2 contract. Clearing a v2 command or downgrading in place fails.
Explicit required oracles retain their complete manifest requirements.

Creation resolves the local spawn base branch or the task project's Git HEAD
once. The record stores the commit, the blob IDs for selected existing inputs,
applicable pytest configuration and conftest files, and separate paths for
new test files. Use explicit repository-relative test selectors or a manifest.
Selectors such as `tests/test_example.py::test_case` pin the file. The writer
does not execute the command, infer paths from shell scripts or confer a
verification result. A missing test at the base is never proof of a change.

Repeat the same delivery ID or task request key and inputs after a lost
response. Git movement does not change the stored baseline. Contract edits
advance the revision and keep the original base. Changing selected paths
requires the repository containing that commit to remain available.
