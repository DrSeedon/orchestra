---
name: vps-deploy
description: "Deploy or restart Orchestra on VPS or sync the laptop checkout. Use when asked to deploy, restart orchestra.service, or sync code."
---

# Orchestra deployment

owner decision, 2026-10-11: document the current origin-only update and controlled restart flow because the previous unversioned copy targeted an obsolete root SSH path and deployment procedure.

This skill describes operations; it does not grant permission. Before connecting or changing a checkout or service, the active user request must explicitly authorize the exact target and action. A merge, stale VPS, passing tests, urgency, or this skill alone is not authorization. Never restart, stop, or deploy Orchestra on your own. If Python changes need a restart and the owner did not authorize it, report that requirement and stop before the restart.

Use only the current project deployment inventory. The VPS loopback SSH target below is not a pattern for guessing or substituting a host. Do not put an IP, credential, or alternate remote in prompts or logs.

## VPS update

Confirm the authorized change is committed and pushed to the public `origin` main branch. On the VPS, inspect the working tree and remotes; preserve any local changes and do not touch other remotes. Update only by fast-forward from `origin`:

```sh
git -C "${ORCHESTRA_ROOT:-$HOME/orchestra}" status --short --branch
git -C "${ORCHESTRA_ROOT:-$HOME/orchestra}" remote -v
git -C "${ORCHESTRA_ROOT:-$HOME/orchestra}" fetch origin
git -C "${ORCHESTRA_ROOT:-$HOME/orchestra}" merge --ff-only origin/main
```

Run these commands as the Orchestra service user through the local SSH route when operating from the VPS control environment:

```sh
ssh -o BatchMode=yes "${ORCHESTRA_USER:-$USER}@localhost" 'git -C "${ORCHESTRA_ROOT:-$HOME/orchestra}" fetch origin && git -C "${ORCHESTRA_ROOT:-$HOME/orchestra}" merge --ff-only origin/main'
```

If the worktree is dirty, a remote differs from the authorized origin, or fast-forward fails, stop and report the observed state. Do not reset, stash, force, pull from another remote, or deploy untested code.

## VPS restart

Restart only when the active owner command explicitly authorizes this Orchestra VPS restart. The command below schedules the restart a few seconds after SSH exits so the connection can return:

Before submitting it, record the current `MainPID` for comparison.

```sh
ssh -o BatchMode=yes "${ORCHESTRA_USER:-$USER}@localhost" 'nohup sh -c "sleep 5; sudo systemctl restart orchestra" >/tmp/orchestra-restart.log 2>&1 </dev/null &'
```

In the same turn, substitute the task ID and recorded PID in `set_timer(delay_seconds=10, idempotency_key="restart-<task>-<old-pid>", body="Authorized Orchestra restart from PID <old-pid>. NO-OP if already verified. Check service, PID and recovery. Record results in .orchestra/tasks/<task>/restart.md")`. Confirm the receipt and end the turn. On wake, verify the following checks.

- `systemctl is-active orchestra` reports `active`; record `MainPID` and confirm it is a new process.
- `curl -sS -o /dev/null -w '%{http_code}' http://127.0.0.1:8888/` returns `302`.
- Inspect the service journal from the restart for startup errors.
- Verify effective `MemoryHigh=14G` and `MemoryMax=16G` through systemd, then read `memory.high` and `memory.max` in the service's actual cgroup (resolve its path from `ControlGroup`; do not assume a historical path).
- Inspect restart recovery: identify any `cut_names`, confirm the corresponding workers have been restored, and verify background jobs were restored.

If a check fails, report the concrete result. Do not issue another restart unless the owner explicitly authorizes that additional restart.

## Owner's laptop

Use this route only when the owner explicitly authorizes updating the laptop checkout. Identify the exact local Orchestra process and checkout from current state; do not use a broad `pkill` or a saved PID. Send `kill -TERM <verified-pid>` first. If that exact process remains, use the owner's polkit-authorized `kill -INT <verified-pid>` escalation. Do not use `sudo` or target another process. Update the intended checkout only from its configured `origin` with `git fetch origin` followed by `git merge --ff-only origin/main`; preserve dirty changes and stop if fast-forward is unavailable.

## Gotchas

- Check all active turns before a controlled restart. Restart only `orchestra.service`; never restart `telegram-bot-api.service`.
- From the VPS control shell an explicitly authorized local-only deployment can use the tested local commit without fetching. Check effective service PID, HTTP and restart recovery.
- If shutdown or readiness fails, inspect the journal and the known recovery path. Preserve the current commit and ask before any rollback requiring another restart.
