# Orchestra Zero-Downtime & Runner Operations Runbook

Operator runbook for the complete Zero-Downtime rollout (Steps 1–3), VPS RAM re-budget,
N/N-1 rollback drill, startup rollback guard (`V-1383`), and incident troubleshooting.

> **Hard isolation rule:** `kesha-bot-vps.service`, personal `agy-acp-mux.service`
> (`512M/768M`), and `telegram-bot-api.service` are **never** stopped, restarted, or
> re-budgeted by any Orchestra cutover or rollback step.

---

## 1. End-to-End Cutover Sequence

### Step 1 — Planned Restart Fast Path & Soft-Drain (`PR-1A`..`PR-1E`)

1. **Check whether a commit requires a web restart at all (`PR-1A`):**
   ```sh
   /srv/orchestra/.venv/bin/python /srv/orchestra/scripts/check_restart_needed.py
   ```
   Static/template/pipeline/KB/doc-only commits require **0 restarts**.
2. **Install the narrow polkit rule (`PR-1D`, owner gate):**
   ```sh
   sudo install -o root -g root -m 0644 \
     /srv/orchestra/deploy/polkit/60-orchestra-restart.rules \
     /etc/polkit-1/rules.d/60-orchestra-restart.rules
   ```
   Scope is strictly `org.freedesktop.systemd1.manage-units` + `unit == "orchestra.service"` +
   `verb == "restart"` + `subject.user == "kesha"`.
3. **Verify planned restart fast path (`ORCHESTRA_PLANNED_RESTART_VIA_SYSTEMCTL=1`):**
   - Planned restarts dispatch `systemctl --no-ask-password restart --no-block orchestra.service`
     after soft-drain commits, resetting `NRestarts=0` cleanly (cutting downtime from ~45–49 s
     to ~13–15 s while preserving crash-loop backoff in `80-restart-backoff.conf`).
   - Inspect live drain state via `GET /api/restart/pending`; abort via `POST /api/restart/cancel`.
   - Instant rollback: set `ORCHESTRA_PLANNED_RESTART_VIA_SYSTEMCTL=0` (and optionally remove
     `/etc/polkit-1/rules.d/60-orchestra-restart.rules`) to revert to the `SIGINT` fallback.

### Step 2 — `agy-acp-mux` v2.1 + Dedicated `agy-hub-mux.service` + Hub T3 Sidecar (`PR-2A`..`PR-2D`)

1. **Upgrade `agy-acp-mux.service` to v2.1 (`PR-2B`, owner-approved 60 s Kesha-idle window):**
   - Enables `detach`/`attach`/`listActive`/`stepAck` with zero hot-path writes to `data/orchestra.db`.
   - Enable Antigravity silent reattach (`PR-2C`) via `ORCHESTRA_ACP_DETACH_GRACE_S=120`
     (clamped `[0, 300]`; kill-switch `ORCHESTRA_ACP_DETACH_GRACE_S=0`).
2. **Deploy dedicated `agy-hub-mux.service` for Hub Gemini (`PR-2D`):**
   ```sh
   /srv/orchestra/scripts/cutover_hub_acp_mux.sh --dry-run
   sudo /srv/orchestra/scripts/cutover_hub_acp_mux.sh --apply
   ```
   - Isolates Hub Gemini (`hub-gemini-4-neon`, `hub-gemini-4-helium`, and compatible
     routes such as `hub-gemini-4-hydrogen`) onto its own unit
     (`MemoryHigh=3G`, `MemoryMax=4G`, `OOMScoreAdjust=900`, private state DB) and writes
     `/etc/systemd/system/orchestra.service.d/25-hub-acp-mux.conf` (`ORCHESTRA_HUB_ACP_MUX=1`).
   - Use `hubhelium` (High) for fast Hub Gemini work. When Hub is unavailable, the rare
     local native video or voice fallback is `agy-helium-medium` or `agy-helium` (High),
     subject to the 60% local Gemini five-hour worker cutoff.
   - Instant rollback: `sudo /srv/orchestra/scripts/cutover_hub_acp_mux.sh --rollback`
     (`ORCHESTRA_HUB_ACP_MUX=0`).
3. **Hub T3 reattach sidecar (`PR-2A`):**
   - Active Hub T3 runs persist `<state_dir>/<ws_id>.active-run.json` outside `WorkspaceState`
     JSON so older N-1 code ignores them cleanly.

### Step 3 — Thin Process-Only `orchestra-runner.service` & Systemd Convergence (`PR-3A`..`PR-3D`)

1. **Preview the full plan (non-root safe):**
   ```sh
   /srv/orchestra/scripts/cutover_runner.sh --dry-run
   ```
2. **Phase 1 — Install runner & enable flags (`--apply`, preserves `KillMode=process`):**
   ```sh
   sudo /srv/orchestra/scripts/cutover_runner.sh --apply
   ```
   - Backs up current `/etc/systemd/system/orchestra.service`, `orchestra.service.d/*.conf`,
     and `systemctl show` RAM/KillMode properties into `/var/backups/orchestra-step3/<timestamp>`.
   - Installs and starts `deploy/orchestra-runner.service`, verifying
     `/run/orchestra-runner/runner.sock` (`0600`, `kesha:kesha`).
   - Writes `/etc/systemd/system/orchestra.service.d/30-runner.conf` with
     `ORCHESTRA_RUNNER_BG_RUN=1` and `ORCHESTRA_RUNNER_RUNTIMES=codex,grok`
     (add `,claude` only when activating `PR-3C2` process isolation — Claude remains in the
     web drain busy-set until the per-execution SDK adapter follow-up).
   - Re-budgets `orchestra.service` RAM via `systemctl set-property` while keeping
     `KillMode=process` intact until post-soak convergence.
3. **Phase 2 — 48-hour soak & legacy `bg_run` preflight gate:**
   Run the read-only gate after 48 h of clean operation under `ORCHESTRA_RUNNER_BG_RUN=1`
   and `ORCHESTRA_RUNNER_RUNTIMES=codex,grok`:
   ```sh
   /srv/orchestra/scripts/cutover_runner.sh --check-legacy-bg
   ```
   Confirm **0** active/triggering legacy non-runner `bg_jobs` (`type='run'`) rows and **0**
   legacy pre-cutover `bg_run` PIDs in `orchestra.service`'s cgroups (`orchestra-api` and
   `agents/jobs`).
4. **Phase 3 — Systemd `KillMode=control-group` & `Delegate=no` convergence:**
   ```sh
   sudo /srv/orchestra/scripts/cutover_runner.sh --converge-killmode
   ```
   - Automatically runs `--check-legacy-bg` first and **refuses** if any legacy `bg_run` row
     or PID remains.
   - Applies `KillMode=control-group`, `SendSIGKILL=yes`, `Delegate=no`, `MemoryHigh=3G`,
     `MemoryMax=4G` (reconciling `deploy/orchestra.service` and `35-runner-convergence.conf`).

---

## 2. Converged VPS RAM Budget Table

| Systemd Unit | Role | `MemoryHigh` | `MemoryMax` | `OOMScoreAdjust` | `KillMode` | Cutover Status |
|---|---|---:|---:|---:|---|---|
| `orchestra.service` | Web / API / DB writer | `3G` | `4G` | `800` | `control-group` (post-soak) | Re-budgeted (`Delegate=no`) |
| `orchestra-runner.service` | Pure-stdlib CLI & `bg_run` host | `10G` | `12G` | `800` (children `1000`) | `mixed` | New Step 3 (`Delegate=yes`) |
| `agy-hub-mux.service` | Dedicated Hub Gemini ACP broker | `3G` | `4G` | `900` | `mixed` | New Step 2 |
| `agy-acp-mux.service` | Personal / Kesha ACP broker | `512M` | `768M` | default | `mixed` | **100% Untouched** |
| `kesha-bot-vps.service` | Out-of-Band recovery bot | unchanged | unchanged | unchanged | unchanged | **100% Untouched** |
| `telegram-bot-api.service` | Local Telegram Bot API | unchanged | unchanged | unchanged | unchanged | **100% Untouched** |

- Converged Orchestra plane totals: `MemoryHigh` sum = `16.5 GiB` (`3 + 10 + 3 + 0.5`),
  `MemoryMax` sum = `20.75 GiB` (`4 + 12 + 4 + 0.75`), leaving headroom inside the 23 GiB
  VPS envelope for the kernel, `kesha-bot-vps.service`, and `telegram-bot-api.service`.
- Neither `orchestra-runner.service` nor `agy-hub-mux.service` declares `PartOf=orchestra.service`,
  so planned or unplanned web restarts never interrupt running CLIs, `bg_run` jobs, or Hub
  Gemini turns.

---

## 3. N / N-1 Rollback Drill

Every Step 1–3 capability is gated by an explicit kill-switch and is **two-way reversible**
without SQLite down-migrations or touching `kesha-bot-vps.service`, personal
`agy-acp-mux.service`, or `telegram-bot-api.service`:

| Feature Flag | Active Value | Instant Rollback Value | Rollback Command |
|---|---|---|---|
| `ORCHESTRA_PLANNED_RESTART_VIA_SYSTEMCTL` | `1` | `0` (`SIGINT` fallback) | Remove env or `sudo rm /etc/polkit-1/rules.d/60-orchestra-restart.rules` |
| `ORCHESTRA_ACP_DETACH_GRACE_S` | `120` | `0` (v2.0 behavior) | Set `ORCHESTRA_ACP_DETACH_GRACE_S=0` and restart `orchestra.service` |
| `ORCHESTRA_HUB_ACP_MUX` | `1` | `0` (direct Hub Gemini) | `sudo /srv/orchestra/scripts/cutover_hub_acp_mux.sh --rollback` |
| `ORCHESTRA_RUNNER_BG_RUN` | `1` | `0` (in-process `bg_run`) | `sudo /srv/orchestra/scripts/cutover_runner.sh --rollback` |
| `ORCHESTRA_RUNNER_RUNTIMES` | `codex,grok` | `""` (in-process CLIs) | `sudo /srv/orchestra/scripts/cutover_runner.sh --rollback` |

### Why N → N-1 Code Downgrade Is Safe
- **`WorkspaceState` sidecars (`PR-2A`):** `<state_dir>/<ws_id>.active-run.json` is stored
  beside—not inside—`WorkspaceState` JSON, so N-1 `WorkspaceState.load()` (`cls(**data)`)
  ignores it cleanly with zero schema errors.
- **Additive SQLite objects (`PR-2A` / `PR-2C`):** the partial unique index
  `idx_logs_runtime_event` (for `rt:*` event IDs), `turn_usage.runtime_turn_ref`,
  `runtime_attachments`, and `runtime_event_receipts` are strictly additive; N-1 code
  continues reading/writing `logs` and `turn_usage` cleanly.
- **Runner kill-switches (`PR-3B` / `PR-3C1` / `PR-3C2`):** setting
  `ORCHESTRA_RUNNER_BG_RUN=0` and `ORCHESTRA_RUNNER_RUNTIMES=""` via
  `sudo /srv/orchestra/scripts/cutover_runner.sh --rollback` removes `30-runner.conf`
  and `35-runner-convergence.conf`, restores backed-up RAM caps and `KillMode`, stops
  `orchestra-runner.service`, and restarts `orchestra.service` cleanly.

---

## 4. `95-startup-rollback.conf` (`V-1383`) & `last-known-good` Checklist

`deploy/orchestra.service` preserves full compatibility with `60-runtime-isolation.conf`
(`#303`), `80-restart-backoff.conf`, and `95-startup-rollback.conf` (`V-1383`). After
`--converge-killmode` succeeds:

1. **Verify direct local HTTP health and clean checkout:**
   ```sh
   curl -fsSI http://127.0.0.1:8888/static/css/style.css
   git -C /srv/orchestra status --short
   ```
2. **Install/refresh the external startup guard (outside the git checkout):**
   ```sh
   sudo install -D -m 0755 /srv/orchestra/scripts/startup_rollback.py \
     /usr/local/libexec/orchestra-startup-rollback.py
   sudo install -D -m 0644 /srv/orchestra/deploy/orchestra-startup-rollback.conf \
     /etc/systemd/system/orchestra.service.d/95-startup-rollback.conf
   sudo systemd-analyze verify orchestra.service
   sudo systemctl daemon-reload
   ```
3. **Refresh `refs/tags/last-known-good` on the verified commit:**
   ```sh
   git -C /srv/orchestra tag -f last-known-good HEAD
   ```
   See [startup-rollback.md](startup-rollback.md) for the full guard contract.

---

## 5. Incident Troubleshooting

### `data/.web-writer.lock` (`WebWriterLockError`)
- **Symptom:** `orchestra.service` fails fast on startup with
  `Another live Orchestra web writer already holds .../data/.web-writer.lock`.
- **Cause:** A second `uvicorn` / `orchestra-web` process is still running and holding the
  non-blocking `flock(LOCK_EX | LOCK_NB)` on `data/.web-writer.lock` (single-writer SQLite
  safety fence).
- **Action:**
  1. Inspect lock contents (`cat /srv/orchestra/data/.web-writer.lock`) to get the
     holder `pid=` and `generation=`.
  2. Check `ps -fp <pid>` and `systemctl status orchestra.service`.
  3. **Do not** blindly `rm data/.web-writer.lock` while the holder PID is alive (unlinking
     does not release the kernel lock on the old inode and breaks dual-writer protection).
     Terminate the stray web process cleanly (`kill -TERM <pid>`) and let systemd start a
     single `orchestra.service` instance.

### `UNKNOWN_SUBMISSION` (Hub T3 Reattach)
- **Symptom:** Session log shows `[UNKNOWN_SUBMISSION]` after a web crash/restart during
  Hub T3 prompt submission; the session stays `IDLE` instead of auto-resending.
- **Cause:** `orchestra-web` crashed in sidecar phase `may_have_sent` before recording a
  `run_id`, and bounded correlation (`prompt_sha256` after `pre_cursor`) did not prove
  whether T3 accepted the prompt. Orchestra refuses blind resends to prevent duplicate side
  effects.
- **Action:**
  1. Inspect the sidecar `<state_dir>/<ws_id>.active-run.json` and read the target T3 thread
     to confirm whether the prompt was actually submitted.
  2. If the turn already ran on T3, no resend is needed; if not, re-send the message
     explicitly through the normal channel.

### `RuntimeReceiptConflictError` (Replay Fence)
- **Symptom:** Turn reattach fails closed with `RuntimeReceiptConflictError` for
  `(turn_ref, seq)`.
- **Cause:** An incoming replayed event for `(turn_ref, seq)` produced a different
  `payload_hash` than the row already committed in `runtime_event_receipts`. This protects
  `logs` and `turn_usage` from corrupted spools, torn frames, or colliding `turn_ref` IDs.
- **Action:**
  1. Inspect `turns/active/<turn_id>.jsonl` or `turns/done/<turn_id>.jsonl` under the runner
     state directory, or inspect the ACP mux journal. Compare against the committed row
     in `runtime_event_receipts` with a read-only SQLite query via `python3 -I`.
  2. Check `journalctl -u orchestra-runner.service -u orchestra.service -n 100 --no-pager`
     for torn-tail recovery or disk-full errors in `/var/lib/orchestra-runner`.
  3. Do not delete `runtime_event_receipts` rows blindly; file a defect report with the
     conflicting `(turn_ref, seq)` evidence and resume the session on a fresh turn.

### Runner startup, recovery, and retention

`TimeoutStartSec=300` gives `orchestra-runner.service` up to five minutes to
report `READY=1`. The daemon takes an exclusive state-directory lock before
recovering active spools. An overlapping daemon exits before it can recover the
same files or replace the running daemon's socket. The runner reports readiness
after it registers recovered turns and opens the controller socket.

Large recovered spools can appear in `list_active` with
`validation_pending: true`. Their summaries are provisional. The runner validates
the full spool before attach or acknowledgement and before using a recovered
terminal frame to expire a spool.

Codex and Grok can finish a provider turn while the underlying process stays
alive. After the controller commits the terminal frame, logs, and usage, it
sends the exact frame sequence and hash with its ACK. The runner records that
proof and keeps routing replies on the existing spool until the writer switches
to the next turn. On handoff or recovery after a runner restart, it can move a
clean spool to `turns/done` if that proof still covers its final frame. A later
frame keeps the spool available for replay.

The runner checks retention every five minutes after startup. Archives expire
72 hours after their last modification by default, and the spool byte cap can
reclaim older archives sooner. Clean, unacknowledged process-terminal spools
have a separate default expiry of 72 hours from the terminal frame.

Keep older `turns/active` files in place during review. Before considering manual
cleanup, verify the turn identity, an intact sequence through its terminal
boundary, durable controller evidence covering that sequence, and proof the
writer has relinquished the spool. Use those checks even when the file is old
and no attachment is listed.

### Retired startup spools and output limits

An empty `turns/done` directory can be normal. The default 1 GiB threshold
counts active, archived and quarantined bytes together. When active files
alone exceed it, the next collection can reclaim newly archived files.
Pressure never shortens the active retention window.

The client opens a bootstrap turn to stream startup output before the first
Codex or Grok request. The controller registers the user request for replay
under a separate ID. Only the current writer receives a process exit frame.
A successful handoff can therefore leave a startup file without a terminal
frame or a controller receipt.

The periodic sweep considers up to 16 startup files of at most 1 MiB each
per pass, including legacy files. It advances past inconclusive candidates.
Each reservation used as evidence is limited to 256 KiB. Expiry requires
all of the following.

- The original empty-input bootstrap has the generated process and command
  identifiers, no deadline and no completion receipt.
- An exited process in the same runner instance records a successful write
  for a subsequent provider request. That request's reservation confirms the
  same command, process, instance and input digest. Its write completed after
  the writer switched.
- The full file has contiguous, valid stdout or stderr records. The latest
  record precedes the successor write. At least 72 hours must have elapsed
  since all applicable timestamps, including the handoff, exit reservation,
  file changes and any subscriber detach observed by the current runner.
  Longer configured active retention also applies.
- The original file is unchanged, with a single link, no quarantine evidence,
  active process, subscriber or reader. The runner rechecks these conditions
  after background validation.

`spool/gc` reports these expirations as `deleted_orphan_expired`. They do not
create a completion receipt or enter the archive. A later stdout, stderr or
metadata record after a user turn's ACK still prevents receipt-based rotation.
User turns without a receipt or a clean process terminal stay available.

The stock runner has used a fixed 256 MiB per-turn limit. Legacy writers could
omit an oversized final record without leaving a gap in the surviving prefix.
The reader splits at 32 MiB and adds at most one 64 KiB chunk before splitting.
Even after base64 and the JSON envelope a record fits within 64 MiB. Recovery
requires that much headroom before using a terminal-less receipt. The startup
file limit leaves more headroom. These checks assume stock writer history.
Keep custom stores separate, especially those written with smaller limits.
A nonstandard current per-turn limit blocks both legacy paths.

Before omitting a frame, the runner syncs a `<turn_id>.cap.torn` marker in
quarantine and its directory. A failed sync blocks the skip and surfaces a
write error. Preserve these markers alongside torn tails during recovery.
Changing runner code requires an authorized runner restart. Restarting only
the controller leaves the existing runner in place.
