"""Passive self-watch. No delivery capability, even after the 14-day trial.

Only the CLI owns writes. Probes operate on a disposable copy of private state
so a timeout cannot commit a partial cursor, verdict or packet.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import subprocess
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DAY = 86400
WEEK = 7 * DAY
CHECKPOINTS = {"2h": 7200, "24h": DAY, "7d": WEEK}
LOG_SQL = """SELECT id, ts, session_id, substr(content, 1, 2048) AS message
             FROM logs WHERE id > ? AND id <= ?
             AND (tool_is_error = 1 OR type IN ('error', 'status'))
             ORDER BY id LIMIT 2000"""


def ref(*parts):
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()[:24]


def utc(t):
    return datetime.fromtimestamp(t, UTC)


def stamp(raw):
    return datetime.fromisoformat(raw).timestamp()


@contextmanager
def snapshot(path, deadline):
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only = ON")
        db.execute("PRAGMA busy_timeout = 2000")
        db.set_progress_handler(lambda: time.monotonic() >= deadline, 1000)
        db.execute("BEGIN")
        yield db
    finally:
        db.close()


@dataclass
class Tick:
    options: object
    state: dict
    now: float
    deadline: float
    packets: list = field(default_factory=list)

    def advise(self, code, scope, evidence, value=0):
        key = ref(code, scope)
        self.state["advisories"][key] = {
            "id": key,
            "code": code,
            "scope": ref(scope),
            "evidence": ref(evidence),
            "value": int(value),
        }

    def close(self, key):
        item = self.state["open"].pop(key)
        self.state["closed"][key] = dict(item, closed=self.now)

    def urgent(self, code, scope, evidence, *, severity=1, cooldown=None):
        """Project only fixed codes, opaque identifiers and numeric measurements."""
        key = ref(code, scope)
        opened = self.state["open"]
        old = opened.get(key) or self.state["closed"].get(key, {})
        if old and severity <= old["severity"]:
            if key in opened and old.get("until", 0) > self.now:
                return key
            if cooldown is None or self.now - old["at"] < cooldown:
                return key
        packet = {
            "kind": "urgent",
            "at": self.now,
            "code": code,
            "id": key,
            "severity": severity,
            "scope": ref(scope),
            "evidence": ref(evidence),
            "shadow": True,
        }
        opened[key] = dict(packet, status="OPEN")
        self.state["closed"].pop(key, None)
        if len(self.state["urgent_times"]) < 3:
            self.packets.append(packet)
            self.state["urgent_times"].append(self.now)
        else:
            overflow = self.state.setdefault("overflow", {"at": self.now, "count": 0})
            overflow["count"] += 1
            opened[key]["status"] = "COALESCED"
        return key

    def digest(self):
        date = utc(self.now)
        week = date.strftime("%G-%V")
        pending = self.state["advisories"]
        if not pending or date.weekday() or self.state.get("digest_week") == week:
            return
        packet = {"kind": "weekly", "at": self.now, "items": [], "shadow": True}
        for key in list(pending):
            item = pending.pop(key)
            if self.state.get("reviews", {}).get(item["code"], []).count("dismissed") >= 3:
                continue
            packet["items"].append(item)
            self.state.setdefault("issued", {})[key] = {"code": item["code"], "at": self.now}
            if len(packet["items"]) == 5:
                break
        if not packet["items"]:
            return
        assert len(json.dumps(packet)) <= 2500
        self.packets.append(packet)
        self.state["digest_week"] = week


def _measure(sections, rendered, sources):
    """Match at exact renderer offsets. Repeated text cannot mask a skipped layer."""
    body = rendered.removeprefix("<overlay-context>\n").removesuffix("\n</overlay-context>")
    body = body.removesuffix("\n[... overlay context truncated to prompt budget ...]")
    rows = []
    pos = 0
    for heading, snippets in sections:
        for i, snippet in enumerate(snippets):
            prefix = ("\n\n" if rows else "") + ("" if i else f"## {heading}\n\n")
            prefix += f"### {snippet.name}\n"
            source = sources[snippet.source]
            retained = 0
            if body.startswith(prefix, pos):
                start = pos + len(prefix)
                actual = body[start : start + len(snippet.text)]
                retained = len(os.path.commonprefix((source, actual)))
            rows.append(
                {
                    "layer": ref(heading),
                    "snippet": ref(str(snippet.source)),
                    "intended": len(source),
                    "retained": retained,
                }
            )
            pos += len(prefix) + len(snippet.text)
    return rows


def probe_overlay_delivery(t):
    import yaml

    from app import overlay, prompting

    overlay_state = overlay._current_state()
    snapshot_overlay = overlay_state.snapshot
    if not snapshot_overlay or not overlay_state.healthy:
        t.state["overlay"] = {"status": "UNKNOWN" if os.environ.get(overlay.ENV_VAR) else "DISABLED"}
        return
    scopes = set(snapshot_overlay.project_scope_map)
    if snapshot_overlay.projects_file:
        catalog = yaml.safe_load(snapshot_overlay.projects_file.read_text())
        scopes.update(str(p).rstrip("/") for p in catalog.get("include_scopes") or [] if str(p).startswith("/"))
        scopes.update(p["scope"].rstrip("/") for p in catalog.get("projects") or [] if p.get("scope"))
    coverage = "OK"
    try:
        with snapshot(t.options.db, t.deadline) as db:
            scopes.update(
                r[0]
                for r in db.execute(
                    "SELECT DISTINCT scope FROM sessions WHERE status != 'archived' AND scope != ''"
                )
            )
    except sqlite3.Error:
        coverage = "UNKNOWN"
    scopes.add(str(ROOT))
    layers = [
        snapshot_overlay.global_rules_snippets,
        snapshot_overlay.global_prompts_snippets,
        *snapshot_overlay.project_rules_snippets.values(),
        *snapshot_overlay.project_prompts_snippets.values(),
    ]
    sources = {s.source: s.source.read_text(errors="replace").strip() for group in layers for s in group}
    limit = overlay.MAX_OVERLAY_PROMPT_CHARS
    fingerprint = ref(
        sorted(scopes),
        snapshot_overlay.project_scope_map,
        limit,
        {str(k): v for k, v in sources.items()},
        Path(prompting.__file__).read_text(),
        Path(overlay.__file__).read_text(),
    )
    data = t.state.setdefault("overlay", {})
    data["status"] = "OK"
    if t.options.force or data.get("fingerprint") != fingerprint:
        matrix = []
        for scope in sorted(scopes):
            for role in ("orchestrator", "sub-orchestrator", "worker", "full-cycle"):
                excluded = role == "worker" and overlay.is_public_core_scope(scope)
                sections = overlay.overlay_prompt_snippets(scope, role=role)
                rendered = prompting.build_overlay_prompt_block(scope, role=role)
                snippets = _measure(sections, rendered, sources)
                matrix.append(
                    {
                        "scope": ref(scope),
                        "role": role,
                        "rendered": len(rendered),
                        "headroom": limit - len(rendered),
                        "excluded": excluded,
                        "leak": excluded and bool(rendered or sections),
                        "snippets": snippets,
                        "omitted": sum(x["intended"] - x["retained"] for x in snippets),
                    }
                )
        data.update(
            matrix=matrix,
            fingerprint=fingerprint,
            scopes=len(scopes),
            over_budget=sum(r["headroom"] < 0 for r in matrix),
            isolation_failures=sum(r["leak"] for r in matrix),
            omitted=sum(r["omitted"] for r in matrix),
            headroom=min(r["headroom"] for r in matrix),
        )
        for key, event in list(t.state["open"].items()):
            if event["code"] == "OVERLAY_LOSS" and key != ref("OVERLAY_LOSS", fingerprint):
                t.close(key)
        if data["omitted"] or data["over_budget"] or data["isolation_failures"]:
            t.urgent("OVERLAY_LOSS", fingerprint, data["omitted"])
    data["sessions"] = coverage
    if data["headroom"] < limit * 0.05:
        t.advise("OVERLAY_HEADROOM", "overlay", fingerprint, data["headroom"])
    else:
        t.state["advisories"].pop(ref("OVERLAY_HEADROOM", "overlay"), None)
    if utc(t.now).day == 1:
        data["largest"] = sorted(
            [{"snippet": ref(str(p)), "chars": len(v)} for p, v in sources.items()], key=lambda r: -r["chars"]
        )[:5]
        if data["largest"]:
            t.advise("DELETE_FIRST", "overlay", data["largest"], data["largest"][0]["chars"])


def _command(args, deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    proc = subprocess.run(
        args,
        capture_output=True,
        timeout=remaining,
        text=True,
        errors="replace",
        check=False,
    )
    # journalctl --grep exits 1 with empty output when there were no matches.
    if proc.returncode == 1 and "--grep=drop_caches" in args and not proc.stderr and not proc.stdout:
        return ""
    if proc.returncode or proc.stderr.strip():
        raise OSError("source unavailable")
    return proc.stdout


def _journal(t, *filters):
    data = _command(["journalctl", "--no-pager", "-o", "json", *filters], t.deadline)
    return [json.loads(line) for line in data.splitlines() if line.strip()]


def _boot():
    return Path("/proc/sys/kernel/random/boot_id").read_text().strip()


def _memory():
    psi = Path("/proc/pressure/memory").read_text()
    vm = Path("/proc/vmstat").read_text()
    return (
        float(re.search(r"^full avg10=([\d.]+)", psi, re.MULTILINE)[1]),
        int(re.search(r"^pswpin (\d+)", vm, re.MULTILINE)[1]),
    )


def _swap_top():
    rows = []
    for path in Path("/proc").glob("[0-9]*/status"):
        try:
            match = re.search(r"^VmSwap:\s+(\d+)", path.read_text(errors="replace"), re.MULTILINE)
            if match and int(match[1]):
                rows.append({"pid": int(path.parent.name), "kb": int(match[1])})
        except OSError:
            continue
    return sorted(rows, key=lambda x: -x["kb"])[:5]


def _ts(row):
    return int(row["__REALTIME_TIMESTAMP"]) / 1e6


def _host_records(t, data):
    since = f"--since=@{int(t.now - 900)}"
    manager = _journal(t, "_PID=1", since)
    errors = _journal(t, "-p", "err..emerg", since)
    drops = _journal(t, "-k", "--grep=drop_caches", since)
    if data.get("journal") != "OK" or not manager:
        visible = manager or _journal(t, "_PID=1", "-n", "50")
        if not any(r.get("UNIT") and r["UNIT"] != "orchestra.service" for r in visible) or not _journal(
            t, "-k", "-n", "1"
        ):
            raise OSError("insufficient scope")
    timers = json.loads(_command(["systemctl", "list-timers", "--all", "--no-pager", "-o", "json"], t.deadline))
    targets = {r["activates"]: (r.get("last") or 0) / 1e6 for r in timers if r.get("activates")}
    history = data.setdefault("timers", {})
    # Bootstrap only failed timer targets. A broad multi-day query includes
    # every minute timer and can exhaust the entire host budget.
    if any(ref(unit) not in history for unit in targets):
        failed = json.loads(
            _command(
                ["systemctl", "list-units", "--failed", "--type=service", "--no-pager", "-o", "json"],
                t.deadline,
            )
        )
        for unit in targets.keys() & {r["unit"] for r in failed}:
            if ref(unit) not in history:
                manager += _journal(
                    t,
                    "_PID=1",
                    "JOB_TYPE=start",
                    f"UNIT={unit}",
                    "JOB_RESULT=done",
                    "JOB_RESULT=failed",
                    "JOB_RESULT=timeout",
                    "-n",
                    "2",
                )
    starts = {}
    for row in sorted(manager + errors, key=_ts):
        unit = row.get("UNIT")
        if not unit or row.get("_PID") != "1" or row.get("JOB_TYPE") != "start":
            continue
        result = row.get("JOB_RESULT")
        if not result:
            continue
        job = ref(row.get("_BOOT_ID"), unit, row.get("JOB_ID") or row.get("INVOCATION_ID") or row["__CURSOR"])
        bad = result in {"failed", "timeout", "dependency", "invalid", "assert", "unsupported"}
        if bad and t.now - 900 <= _ts(row) <= t.now:
            starts.setdefault(unit, set()).add(job)
        if unit in targets:
            runs = history.setdefault(ref(unit), [])
            # list-timers reports the last trigger in microseconds. A manual
            # retry with the same trigger must not count as another firing.
            trigger = targets[unit]
            if trigger and _ts(row) >= trigger - 1:
                if any(r.get("trigger") == trigger for r in runs):
                    continue
            else:
                trigger = None
            if not any(r["job"] == job for r in runs):
                runs.append({"job": job, "at": _ts(row), "failed": bad, "trigger": trigger})
                runs.sort(key=lambda r: r["at"])
                del runs[:-2]
    for unit in targets:
        history.setdefault(ref(unit), [])
    return starts, targets, drops


def probe_host_and_disk(t):
    data = t.state.setdefault("host", {})
    boot = ref(_boot())
    if data.get("boot") != boot:
        data.clear()
        data["boot"] = boot
    try:
        disk = json.loads(t.options.disk_watch_path.read_text())
        count = disk.get("consecutive_unattributed")
        if "last_attribution" not in disk or type(count) is not int:
            raise ValueError
        data["disk"] = count
        if count >= 2:
            t.advise("DISK_ATTRIBUTION", "disk", count, count)
        else:
            t.state["advisories"].pop(ref("DISK_ATTRIBUTION", "disk"), None)
    except (OSError, ValueError, AttributeError):
        data["disk"] = "UNKNOWN"

    try:
        psi, swap = _memory()
        high = psi >= 2 and swap > data.get("swap", swap) and 0 < t.now - data.get("sample_at", 0) <= 1800
        samples = data.get("samples", 0) + 1 if high else 0
        data.update(swap=swap, samples=samples, sample_at=t.now, psi=psi)
        if samples >= 3:
            data["top"] = _swap_top()
            t.urgent("MEMORY_PRESSURE", boot, data["top"], cooldown=21600)
        elif ref("MEMORY_PRESSURE", boot) in t.state["open"]:
            t.close(ref("MEMORY_PRESSURE", boot))
    except OSError:
        data.update(psi="UNKNOWN", samples=0)
    try:
        starts, targets, drops = _host_records(t, data)
    except TimeoutError:
        raise
    except (OSError, ValueError, KeyError):
        data["journal"] = "UNKNOWN (insufficient_journal_scope)"
        return
    data["journal"] = "OK"
    current = set()
    for unit, jobs in starts.items():
        if len(jobs) >= 5:
            current.add(
                t.urgent("FAILED_STARTS", (boot, unit), sorted(jobs), severity=len(jobs), cooldown=21600)
            )
    for unit in targets:
        runs = data["timers"][ref(unit)]
        if len(runs) == 2 and all(r["failed"] for r in runs) and runs[-1]["trigger"] == targets[unit]:
            current.add(t.urgent("TIMER_FAILURE", (boot, unit), runs, cooldown=21600))
    for row in drops:
        if re.search(r"\bdrop_caches:\s*[123]\b", str(row.get("MESSAGE"))):
            current.add(t.urgent("DROP_CACHES", boot, row["__CURSOR"], cooldown=21600))
    for key, item in list(t.state["open"].items()):
        if item["code"] in {"FAILED_STARTS", "TIMER_FAILURE", "DROP_CACHES"} and key not in current:
            t.close(key)


def _activation(directory):
    """Estimate startup HEAD from the live writer's process clock and local reflog.

    A newer on-disk HEAD (or a stale writer lock) is not evidence of activation.
    """
    lock = directory / ".web-writer.lock"
    raw = lock.read_text()
    match = re.fullmatch(r"pid=(\d+) generation=([0-9a-f]{32})\s*", raw)
    if not match:
        raise ValueError
    proc = Path("/proc") / match[1]
    root = (proc / "cwd").resolve(strict=True)
    ticks = int((proc / "stat").read_text().rsplit(")", 1)[1].split()[19])
    boot_time = int(re.search(r"^btime (\d+)", Path("/proc/stat").read_text(), re.MULTILINE)[1])
    start = boot_time + ticks / os.sysconf("SC_CLK_TCK")
    if lock.stat().st_mtime < start or root != directory.resolve().parent:
        raise ValueError
    with (root / ".git/logs/HEAD").open("rb") as stream:
        stream.seek(max(0, stream.seek(0, 2) - 1024 * 1024))
        for line in reversed(stream.readlines()):
            parts = line.partition(b"\t")[0].split()
            if len(parts) >= 5 and int(parts[-2]) <= start and re.fullmatch(rb"[0-9a-f]{40}", parts[1]):
                return parts[1].decode(), match[2], start
    raise ValueError


def _canary(t, data):
    path = t.options.canary_dir / "restart-canary-events.jsonl"

    def observe(row):
        if row.get("reason") and stamp(row["at"]) >= t.now - WEEK:
            t.urgent("CANARY_FAILURE", ref(row["generation"], row["reason"]), row["at"])

    try:
        if not path.exists():
            data["canary"] = "UNKNOWN (legacy)"
            for legacy in path.parent.glob("restart-canary-*.json"):
                observe(json.loads(legacy.read_text()))
            return
        with path.open("rb") as stream:
            stat = os.fstat(stream.fileno())
            if stat.st_ino == data.get("inode") and stat.st_size >= data["offset"]:
                stream.seek(data["offset"])
            data["canary"] = "OK"
            while line := stream.readline(65536):
                if not line.endswith(b"\n"):
                    data["canary"] = "UNKNOWN (partial)"
                    break
                observe(json.loads(line))
                data.update(inode=stat.st_ino, offset=stream.tell())
    except (OSError, KeyError, ValueError, TypeError):
        data["canary"] = "UNKNOWN"


def _match(t, fixes, source, message, at, evidence, scope=None):
    for key, fix in fixes.items():
        if (
            fix["source"] == source
            and fix["start"] <= at <= fix["start"] + WEEK
            and (scope is None or fix["scope"] == ref(scope.rstrip("/")))
            and fix["signature"] in message
        ):
            fix["verdict"] = "REGRESSION"
            t.urgent("REGRESSION", key, evidence)


def _service(t, data, fixes):
    cursor = data.get("journal_cursor")
    since = data.get("journal_at", t.now - 900)
    # Include the anchor to detect vacuumed cursors rather than jumping over a gap.
    start = f"--cursor={cursor}" if cursor else f"--since=@{int(since)}"
    rows = _journal(t, "-u", "orchestra.service", start, f"--until=@{t.now:.6f}")
    complete = bool(rows) and (not cursor or rows[0]["__CURSOR"] == cursor)
    for row in rows:
        if row["__CURSOR"] == cursor:
            continue
        message = row.get("MESSAGE")
        if not isinstance(message, str):
            complete = False
            continue
        if re.search(r"\b(?:ERROR|CRITICAL|exception|traceback)\b", message, re.IGNORECASE):
            data["errors"] = data.get("errors", 0) + 1
        if "restart_canary" in message and "CRITICAL" in message:
            alarm = re.search(r"\{.*\}", message)
            try:
                payload = json.loads(alarm[0]) if alarm else {}
                key = ref(payload["generation"], payload["reason"])
            except (ValueError, KeyError):
                key = ref(row["__CURSOR"])
            t.urgent("CANARY_FAILURE", key, row["__CURSOR"])
        _match(t, fixes, "journal", message, _ts(row), row["__CURSOR"], row.get("SCOPE"))
    if rows:
        data.update(journal_cursor=rows[-1]["__CURSOR"], journal_at=t.now)
    elif cursor:
        data.pop("journal_cursor", None)
    return complete


def _logs(t, data, fixes):
    deadline = min(t.deadline, time.monotonic() + 3)
    with snapshot(t.options.db, deadline) as db:
        end = db.execute("SELECT coalesce(max(id),0) FROM logs").fetchone()[0]
        cursor = data.get("logs_cursor", max(0, end - 15000))
        complete = cursor <= end
        if cursor and "logs_cursor" not in data:
            first = db.execute("SELECT ts FROM logs WHERE id > ? ORDER BY id LIMIT 1", (cursor,)).fetchone()
            complete = bool(first and stamp(first[0]) <= t.now - 900)
        if cursor > end:
            cursor = max(0, end - 15000)
        while cursor < end:
            if time.monotonic() >= deadline:
                raise TimeoutError
            rows = db.execute(LOG_SQL, (cursor, end)).fetchall()
            for row in rows:
                if any(f["source"] == "logs" and f["signature"] in row["message"] for f in fixes.values()):
                    scope = db.execute("SELECT scope FROM sessions WHERE id=?", (row["session_id"],)).fetchone()
                    if not scope:
                        complete = False
                    else:
                        _match(t, fixes, "logs", row["message"], stamp(row["ts"]), row["id"], scope[0])
            cursor = rows[-1]["id"] if len(rows) == 2000 else end
            data["logs_cursor"] = cursor
        data["logs_cursor"] = end
    return complete


def probe_activation_and_regressions(t):
    from app.deps import build_id

    data = t.state.setdefault("activation", {})
    data["build"] = build_id()
    try:
        rev, generation, start = _activation(t.options.canary_dir)
        if (rev, generation) != (data.get("git_rev"), data.get("generation")):
            if "generation" in data:
                history = data.setdefault("history", [])
                history.append({k: data[k] for k in ("git_rev", "generation", "start", "checkpoints")})
                data["history"] = [h for h in history if h["start"] >= t.now - 45 * DAY]
            data.update(git_rev=rev, generation=generation, start=start, checkpoints={})
        data["identity"] = "startup_reflog"
    except (OSError, ValueError, IndexError):
        rev = ""
        data["identity"] = "UNKNOWN"
    _canary(t, data)
    active = {}
    for key, fix in list(t.state["fixes"].items()):
        if "start" not in fix and rev and rev.startswith(fix["rev"]):
            fix.update(start=max(fix["enrolled"], start), generation=generation, covered=True)
        if "start" in fix and not fix.get("finished"):
            active[key] = fix
        elif fix.get("finished", t.now) < t.now - 45 * DAY:
            del t.state["fixes"][key]
    for source, read in (("journal", _service), ("logs", _logs)):
        try:
            complete = read(t, data, active)
        except TimeoutError:
            raise
        except (sqlite3.Error, OSError, ValueError, KeyError) as exc:
            if (
                isinstance(exc, sqlite3.Error)
                and getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_INTERRUPT
            ):
                raise TimeoutError from exc
            complete = False
        data[source] = "OK" if complete else "UNKNOWN"
        for fix in active.values():
            if fix["source"] == source and not complete:
                fix["covered"] = False
    for key, fix in active.items():
        if t.now >= fix["start"] + WEEK:
            fix["finished"] = t.now
            if fix["verdict"] != "REGRESSION":
                fix["verdict"] = "UNKNOWN"
                if fix["covered"]:
                    fix["verdict"] = (
                        "OBSERVED_CLEAR" if fix["proof"] == "independent" else "OBSERVED_CLEAR_AUTHOR_TESTED"
                    )
                    if fix["proof"] != "independent":
                        t.advise("INDEPENDENT_CHECK", key, fix["rev"])
            fix.pop("signature", None)
    if rev:
        for label, age in CHECKPOINTS.items():
            if t.now >= start + age:
                data["checkpoints"].setdefault(
                    label,
                    {
                        "at": t.now,
                        "build": data["build"],
                        "journal": data["journal"],
                        "logs": data["logs"],
                        "canary": data["canary"],
                    },
                )


# Retain a sliding rowid lower bound, including in-flight rows that might finish
# after the current snapshot. Never filter a full merge table by date alone.
MERGES = """SELECT m.rowid AS seq, m.scope, m.operation_id, m.session_id, m.worker_name,
            m.accepted_worker_head, m.terminal_worker_head, m.accepted_task_id,
            m.accepted_admission_json, m.result_json, m.finalization_json, p.id AS project
            FROM merge_operations m LEFT JOIN tm_projects p ON p.scope=m.scope
            WHERE m.rowid > ? AND m.rowid <= ? AND m.state='SUCCEEDED'
            AND m.finished_at >= ? AND m.finished_at <= ? ORDER BY m.rowid"""


def _proof(db, row):
    """Compare every retained copy, including the compact result and finalization."""
    result = json.loads(row["result_json"])
    admission = json.loads(row["accepted_admission_json"])
    final = json.loads(row["finalization_json"])
    finals = [final, result.get("finalization") or {}]
    admissions = [admission, result.get("admission") or {}]
    goals = [a.get("oracle") or {} for a in admissions] + [f.get("goal") or {} for f in finals]
    gates = [g.get("gate") or {} for g in goals]
    claims = [result.get("acceptance") or {}, *goals, *gates]
    independent = any(c.get("independent") is True for c in claims)
    ids = {c["receipt_id"] for c in claims if c.get("receipt_id")}
    if len(ids) != 1:
        return "unverified", independent
    receipt = db.execute(
        """SELECT r.*, v.result, v.tree_id FROM task_verifications v
        JOIN review_receipts r ON r.receipt_id=v.operation_id WHERE v.operation_id=?""",
        (ids.pop(),),
    ).fetchone()
    if not receipt:
        return "unverified", independent
    outcome = json.loads(receipt["result"] or "{}")
    source, evidence = outcome.get("provenance"), outcome.get("evidence")
    bindings = {
        "scope": row["scope"].rstrip("/"),
        "session_id": row["session_id"],
        "worker_name": row["worker_name"],
        "worker_head": row["accepted_worker_head"],
        "task_id": row["accepted_task_id"],
        "mode": "gate_verify",
        "verification_kind": "gate_verify",
        "subject_kind": "implementation",
        "status": "completed",
        "verdict_value": "passed",
    }
    runs = [g.get("task_run_id") for g in goals]
    for item in admissions:
        for part in ("review", "acceptance_decision"):
            runs.append((item.get(part) or {}).get("task_run_id"))
    for item in finals:
        task = (item.get("assignments") or {}).get("task") or {}
        runs.append(task.get("task_run_id"))
        if (
            task.get("stable_id", receipt["task_stable_id"]) != receipt["task_stable_id"]
            or task.get("worker_session_id", receipt["session_id"]) != receipt["session_id"]
            or item.get("expected_tree", receipt["tree_id"]) != receipt["tree_id"]
        ):
            return "unverified", independent
    git = result.get("git") or {}
    retained = [*claims, *finals, git, *(a.get("review") or {} for a in admissions)]
    if (
        git.get("worker_head_pinned", receipt["worker_head"]) != receipt["worker_head"]
        or any(c.get("reason", evidence) != evidence for c in claims if c.get("receipt_id"))
        or any(c.get("verified_tree", receipt["tree_id"]) != receipt["tree_id"] for c in retained)
    ):
        return "unverified", independent
    fields = (
        "scope",
        "session_id",
        "worker_name",
        "worker_head",
        "task_id",
        "tree_id",
        "task_revision",
        "contract_digest",
        "contract_revision",
        "verdict_value",
    )
    if (
        not all(bindings.values())
        or any(receipt[k] != v for k, v in bindings.items())
        # After a successful merge the terminal worker may be reset to the target.
        or row["terminal_worker_head"]
        not in ("", receipt["worker_head"], (result.get("git") or {}).get("target_after"))
        or {r for r in runs if r} != {receipt["task_run_id"]}
        or not receipt["task_run_id"]
        or any(c[k] != receipt[k] for c in retained for k in fields if k in c)
        or not receipt["tree_id"]
        or receipt["candidate_digest"]
        and receipt["candidate_digest"] != hashlib.sha256(receipt["tree_id"].encode()).hexdigest()
        or any(
            c.get("provenance", source) != source
            or c.get("evidence", evidence) != evidence
            or c.get("independent", independent) != independent
            for c in claims
        )
        or any(g.get("status", "completed") != "completed" for g in gates)
        or claims[0].get("status", "passed") != "passed"
        or any(c.get("mode", "gate_verify") != "gate_verify" for c in claims)
        or any(c.get("verification_kind", "gate_verify") != "gate_verify" for c in claims)
        or any(c.get("task_run_id", receipt["task_run_id"]) != receipt["task_run_id"] for c in claims)
        or outcome.get("status") != "passed"
        or outcome.get("candidate_status") != "passed"
        or outcome.get("exit_code") != 0
        or type(outcome.get("exit_code")) is not int
    ):
        return "unverified", independent
    base = (outcome.get("base_status"), outcome.get("base_exit_code"))
    green = evidence == "red_green" and base == ("failed", 1) and type(base[1]) is int
    if independent:
        return ("independent", False) if green and source == "pinned" else ("unverified", True)
    invariant = evidence == "invariant" and base == ("passed", 0) and type(base[1]) is int
    collection = evidence == "red_at_collection" and base in {("failed", 2), ("failed", 4)}
    if source == "author_tested" and (green or invariant or collection):
        return "author_tested", False
    if invariant:
        return "invariant", False
    return "unverified", False


def _bounds(db, table, column, previous, since):
    end = db.execute(f"SELECT coalesce(max(rowid),0) FROM {table}").fetchone()[0]
    start = previous if 0 <= previous <= end else 0
    # The first snapshot would otherwise walk every historical merge's
    # overflow pages to reach finished_at after result_json. Bootstrap via
    # the existing covering index, then continue by integer primary key.
    if not start and table == "merge_operations":
        earliest = db.execute(
            """SELECT min(rowid) FROM merge_operations
            INDEXED BY idx_merge_operations_request
            WHERE finished_at IS NULL OR finished_at >= ?""",
            (since,),
        ).fetchone()[0]
        return (earliest - 1 if earliest else end), end
    # In-flight receipts and merges can complete out of order.
    earliest = db.execute(
        f"""SELECT rowid FROM {table} WHERE rowid > ? AND rowid <= ?
        AND ({column} IS NULL OR {column} >= ?) ORDER BY rowid LIMIT 1""",
        (start, end, since),
    ).fetchone()
    return (earliest[0] - 1 if earliest else end), end


def probe_proof_integrity(t):
    data = t.state.setdefault("proof", {})
    since = utc(t.now - WEEK).isoformat()
    end = utc(t.now).isoformat()
    scores = {}
    with snapshot(t.options.db, t.deadline) as db:
        for project in db.execute("SELECT id,scope FROM tm_projects"):
            scores[ref(project["scope"] or project["id"])] = {
                "independent": 0,
                "author_tested": 0,
                "invariant": 0,
                "unverified": 0,
                "submitted": 0,
                "inconclusive": 0,
                "daily": 0,
                "daily_bad": 0,
            }
        low, high = _bounds(db, "merge_operations", "finished_at", data.get("cursor", 0), since)
        data.update(cursor=low, high=high)
        for row in db.execute(MERGES, (low, high, since, end)):
            level, contradiction = _proof(db, row)
            if contradiction:
                t.urgent("PROOF_CONTRADICTION", row["operation_id"], row["scope"])
            if row["project"]:
                scores[ref(row["scope"])][level] += 1
        low, high = _bounds(db, "review_receipts", "completed_at", data.get("review_cursor", 0), since)
        data["review_cursor"] = low
        for row in db.execute(
            """SELECT r.scope,r.completed_at,v.result FROM review_receipts r
                JOIN task_verifications v ON v.operation_id=r.receipt_id
                WHERE r.rowid > ? AND r.rowid <= ? AND r.completed_at >= ? AND r.completed_at <= ?
                AND r.mode='gate_verify' AND r.verification_kind='gate_verify'
                AND r.status!='requested' AND v.result IS NOT NULL""",
            (low, high, since, end),
        ):
            score = scores.get(ref(row["scope"]))
            if score is None:
                continue
            result = json.loads(row["result"])
            bad = result.get("status") == "inconclusive" or result.get("reason") == "runner_error"
            score["submitted"] += 1
            score["inconclusive"] += bad
            if stamp(row["completed_at"]) >= t.now - DAY:
                score["daily"] += 1
                score["daily_bad"] += bad
    data["projects"] = scores
    daily = sum(s["daily"] for s in scores.values())
    failures = sum(s["daily_bad"] for s in scores.values())
    if (
        daily >= 10
        and 2 * failures >= daily
        and not any(s["daily"] >= 10 and 2 * s["daily_bad"] >= s["daily"] for s in scores.values())
    ):
        t.urgent("ORACLE_COLLAPSE", "global", [failures, daily], cooldown=DAY)
    elif ref("ORACLE_COLLAPSE", "global") in t.state["open"]:
        t.close(ref("ORACLE_COLLAPSE", "global"))
    for scope, s in scores.items():
        if s["daily"] >= 10 and 2 * s["daily_bad"] >= s["daily"]:
            t.urgent("ORACLE_COLLAPSE", scope, s, cooldown=DAY)
        elif ref("ORACLE_COLLAPSE", scope) in t.state["open"]:
            t.close(ref("ORACLE_COLLAPSE", scope))
        merged = sum(s[k] for k in ("independent", "author_tested", "invariant", "unverified"))
        for code, count, total, threshold in [
            ("UNVERIFIED", s["unverified"], merged, 50),
            ("INCONCLUSIVE", s["inconclusive"], s["submitted"], 25),
        ]:
            if total < 10 or 100 * count < threshold * total:
                continue
            rate = 100 * count / total
            key = ref(code, scope)
            cooldowns = data.setdefault("cooldowns", {})
            old = cooldowns.get(key)
            if not old or t.now - old["at"] >= 28 * DAY or rate >= old["rate"] + 10:
                t.advise(code, scope, s, rate)
                cooldowns[key] = {"at": t.now, "rate": rate}
