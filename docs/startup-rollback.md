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

## Restart canary and operator response (V-1625)

The web process runs a separate **alert-only** canary with or without the
optional rollback drop-in. It runs only in the systemd readiness publisher
and skips pytest. Before recovery starts it records the database high-water
marks. A startup exception before serving raises `startup_failed`. Failures
before the application lifespan, process kills and a blocked event loop still
require independent service monitoring.

After startup the canary runs in the background for 150 seconds.

- Every five seconds it checks `GET http://127.0.0.1:8888/api/health` without
  credentials, redirects or environment proxies. It requires HTTP 200,
  `{"status":"ok"}` and the current `X-Orchestra-Generation`. Three consecutive
  misses trigger `health_failed`. Only direct loopback GETs to that exact path
  are exempt from dashboard authentication. The route performs no external checks.
- It starts a fresh local stdio server with an isolated environment, performs
  MCP initialization and `tools/list`, and validates the wire catalog with
  `app.gemini_schema.validate_tools`. Discovery has a 20-second deadline.
  No tool is called and no inference is requested.
- It reads new session logs and turn outcomes, including records between
  startup and readiness. One standalone HTTP 400 `INVALID_ARGUMENT` diagnostic
  for a tool parameter triggers `invalid_argument_400`. Other recognized
  provider failures must span two distinct sessions in the observation window
  to trigger `provider_errors`. Repeated rows, retries or successful turns in
  the same session cannot create a second failing session.

Monitor the service journal for **CRITICAL restart_canary** and watch for
atomic replacements of `restart-canary-<reason>.json` beside the application
database. Each reason is emitted at most once per generation. Each file keeps
the latest alarm of that kind, with UTC time, generation, reason, action and
runbook. Match the generation against the direct HTTP response or the service
journal. Old files persist across healthy starts. A write failure leaves the
journal alarm intact. There is no automatic forwarding to a chat or pager.

1. Pause the rollout. Check the first startup exception, direct HTTP response
   and serving generation. Treat observation or baseline failures as missing
   coverage. Inspect database availability and permissions. If the initial
   read fails, recovery checks at most the last 4,096 IDs per table against
   the generation timestamp before returning to incremental reads.
2. For MCP or provider alarms, validate the deployed catalog offline with
   `python -B -m app.gemini_schema` using the service interpreter. Require
   exit code zero and the single line `ORCHESTRA_MCP_SCHEMA_OK_V1`. Review
   failed turns locally. Avoid copying raw provider responses into alerts.
3. Verify a known healthy revision independently before considering recovery.
   The legacy tag and the optional guard's HTTP promotion can both precede
   a schema or provider alarm. **Never assume the tag is healthy.** Follow the
   authorized deployment procedure for a fix or a forward rollback after
   checking schema and dependency compatibility. Verify the next generation,
   interrupted sessions and the full observation window.

The canary does not change readiness, Git history, tags, service state or the
independent guard's rollback criteria. A post-readiness alarm cannot cause
the guard to roll back a running service.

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
