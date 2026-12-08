# Independent startup rollback (V-1383)

The application cannot recover itself if importing it crashes. The optional
`deploy/orchestra-startup-rollback.conf` adds three systemd lifecycle hooks, using
a standard-library-only Python program installed **outside the checkout**. The
existing direct Python/Uvicorn ExecStart, socket activation, service user and
data paths are unchanged. The live unit must not be edited or restarted merely
to test these files.

## Contract

1. ExecStartPre pins the attempted HEAD, branch, cleanliness, and current
   `last-known-good` tag before importing any candidate code. The attempt marker
   is written atomically under a service-owned systemd RuntimeDirectory, with
   the current INVOCATION_ID to reject stale markers.
2. With Type=notify, ExecStartPost runs only after the application sends READY.
   It additionally probes the **direct local HTTP socket** for a successful
   HEAD /static/css/style.css, with bounded retries (90 s). This requires no
   credentials, is compatible with previous releases and tests serving rather
   than just the presence of a listening systemd socket. It does not assert
   Telegram/provider connectivity or completion of background agent wakes.
   Only then may the guard advance the tag, with a compare-and-swap.
3. If startup exits, is killed, hits the systemd startup timeout, or fails the
   post-readiness HTTP probe, ExecStopPost uses SERVICE_RESULT and the pinned
   attempt. A normal stop or a crash after verified readiness never triggers
   startup rollback. If the attempted revision and branch are unchanged and
   tracked files are clean, the guard makes a **forward rollback commit** with
   the exact known-good tree and the rejected attempt as its parent, then
   fast-forwards the current branch. The rejected commit remains in history;
   no reset, force-push, branch switch, clean, or deletion of runtime data is
   performed. The next normal Restart= attempt loads the recovered code.
4. The guard uses the same repository mutation lock as Orchestra, snapshots
   the old tag, refuses unrelated Git history / concurrent checkout or tag
   movement / dirty tracked work, and prevents untracked or ignored
   file collisions. If the recovered tree also fails, it does not generate
   another rollback commit. The unit's established Restart/StartLimit policy
   decides the subsequent retries.

The guard records the pinned tag even if an older application crashes after
self-tagging; the failure hook restores that original tag. New code with
ORCHESTRA_STARTUP_GUARD=1 never self-promotes. Without the drop-in, the legacy
application marker remains but there is **no independent auto-rollback**.

This is a code rollback, not a database or dependency rollback. Deployments
requiring an incompatible schema, dependency environment, external API or
irreversible state change need a separate migration/recovery plan. V-1383's
SQLite index is additive and older code can ignore it.

## Preflight and authorized activation

The files in this repository are staged for review, not installed. At an
operator-authorized maintenance window:

- Confirm the current live systemd service is healthy through the direct socket
  (HEAD http://127.0.0.1:8888/static/css/style.css), confirm the exact loaded
  revision, and check that `refs/tags/last-known-good^{commit}` names a previously
  verified good commit on the active branch. The branch and tag can have the
  same short name but different SHAs: the guard deliberately pins the full tag ref.
  Never seed the tag from an
  unverified candidate. Ensure tracked files are clean and that there is no
  concurrent deployment or Git mutation.
- Inspect `systemctl cat orchestra.service` and `systemctl show orchestra.service
  -p Type -p NotifyAccess -p TimeoutStartUSec -p Restart -p ExecStart -p
  ExecStartPre -p ExecStartPost -p ExecStopPost`. Keep the existing socket
  activation and isolated runtime ExecStart. The effective TimeoutStartSec
  must allow both application startup and the bounded HTTP probe; a failing
  import causes immediate exit, whereas a stuck start may wait the configured
  timeout. Confirm StartLimit allows the fallback attempt.
- Install the script at a stable root-owned path, then install the drop-in
  (the following are **operator commands**, not executed by this task):

  ```sh
  sudo install -D -m 0755 scripts/startup_rollback.py /usr/local/libexec/orchestra-startup-rollback.py
  sudo install -D -m 0644 deploy/orchestra-startup-rollback.conf /etc/systemd/system/orchestra.service.d/95-startup-rollback.conf
  sudo systemd-analyze verify orchestra.service
  sudo systemctl daemon-reload
  ```

- Activate with the project's normal authorized restart procedure. Check
  systemctl is-active, direct HTTP and journal messages from the guard; check
  cut_names and resume interrupted workers as usual. No restart of the
  Telegram Bot API is involved.
- To disable, remove **only** the installed guard drop-in under separate
  operator authority and daemon-reload; keep the log and Git history. A
  rollback commit is deliberately not erased. A corrected deployment should
  advance the branch normally. Never reset the branch to the rejected HEAD.

## Verification without changing live systemd

```sh
.venv/bin/python -m pytest tests/test_startup_rollback_v1383.py -q
```

The tests run the independent script in a disposable repository and exercise
an actual Python syntax/import crash, startup timeout, failed HTTP probe after
premature legacy tagging, successful HTTP readiness, ordinary stop, subsequent
run-time crash, missing tag, dirty/concurrently changed checkout, stale
invocation and tag movement. They verify that the rollback preserves Git
history, restores the exact prior tree, keeps the branch attached, and does not
loop on the known-good tree. A separate systemd-analyze syntax test verifies
the shipped drop-in in a disposable unit. No live service, DB, socket or
provider is restarted during these tests.
