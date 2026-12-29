"""Owner-controlled 48-hour observation. A decision never dispatches a turn."""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from typing import Protocol
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app import db, outbox, task_runtime
from app.secret_mask import mask_secrets
from app.task_store import TaskConflict
from app.tasks import spawn_supervised


class PulseFeedAdapter(Protocol):
    """Host-provided, read-only. Reconcile returns one row per opaque ref, including terminals.

    Intake returns (rows, next opaque cursor). Each row has id, revision, eligibility,
    optional aware ISO deadline and reviewed facts. Only the host knows raw IDs.
    """
    async def intake(self, project_id: str, cursor: str, limit: int) -> tuple[list[dict], str]: ...
    async def reconcile(self, project_id: str, refs: set[str]) -> list[dict]: ...


FEEDS: dict[str, PulseFeedAdapter] = {}
TRACK_LIMIT = 500
inflight: dict[str, asyncio.Task] = {}


def utcnow():
    return datetime.now(timezone.utc)


def _hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def feed_ref(project_id, source_id, item_id):
    return _hash([project_id, source_id, item_id])


def is_quiet(now, window):
    """Local [start,end). Skipped minutes never match, both folds match equally."""
    if not window:
        return False
    local = now.astimezone(ZoneInfo(window["timezone"])).strftime("%H:%M")
    start, end = window["start"], window["end"]
    return start <= local < end if start <= end else local >= start or local < end


def _policy(c, key):
    return c.execute("SELECT * FROM pulse_policy WHERE project_id=?", (key,)).fetchone()


def _target(c, p):
    return c.execute("""SELECT s.name,s.scope,s.status,s.active_turn_id FROM sessions s JOIN tm_projects t ON t.id=?
        WHERE s.id=? AND s.is_orchestrator=1 AND s.status!='archived'
        AND rtrim(t.scope,'/')=? AND rtrim(s.scope,'/')=?""",
        (p["project_id"], p["target_session_id"], p["approved_scope"], p["approved_scope"])).fetchone()


def _pause(c, key, actor, reason):
    c.execute("""UPDATE pulse_policy SET state='paused',paused_by=?,pause_reason=?,
        generation=generation+1,lease_until=NULL,next_probe_at=NULL,updated_at=? WHERE project_id=?""",
        (actor, reason, utcnow().isoformat(), key))


def stop_target(name, scope):
    with db._conn() as c:
        c.execute("BEGIN IMMEDIATE")
        for row in c.execute("""SELECT p.project_id FROM pulse_policy p JOIN sessions s
                ON s.id=p.target_session_id WHERE s.name=? AND rtrim(s.scope,'/')=?""",
                (name, scope.rstrip("/"))).fetchall():
            _pause(c, row[0], "stop", "session_stopped")


def pause(key):
    with db._conn() as c:
        c.execute("BEGIN IMMEDIATE")
        if not _policy(c, key):
            raise ValueError("pulse_not_configured")
        _pause(c, key, "owner", "owner_paused")


def resume(key):
    with db._conn() as c:
        c.execute("BEGIN IMMEDIATE")
        p = _policy(c, key)
        if not p or p["state"] != "paused":
            raise ValueError("pulse_not_paused")
        if not _target(c, p) or p["pause_reason"] == "binding_mismatch":
            raise ValueError("binding_mismatch")
        now = utcnow()
        cfg = json.loads(p["config_json"])
        cfg["shadow_until"] = (now + timedelta(hours=48)).isoformat()
        c.execute("""UPDATE pulse_policy SET state='shadow',paused_by=NULL,pause_reason='',
            generation=generation+1,lease_until=NULL,next_probe_at=?,updated_at=?,config_json=?
            WHERE project_id=?""", (now.isoformat(), now.isoformat(), json.dumps(cfg), key))
        return p["pause_reason"]


def configure(key, *, state, mode=None, target_session_id=None, **options):
    if state == "enabled":
        raise ValueError("pulse_live_not_enabled_in_v1_stage1")
    if state not in ("shadow", "disabled") or mode not in (None, "watch", "drive"):
        raise ValueError("invalid_pulse_policy")
    source = options.get("source_id")
    if source and source not in FEEDS:
        raise ValueError("unknown_pulse_source")
    quiet = options.get("quiet_hours")
    if quiet:
        try:
            ZoneInfo(quiet["timezone"])
        except (ValueError, ZoneInfoNotFoundError):
            raise ValueError("invalid_timezone") from None
    with db._conn() as c:
        c.execute("BEGIN IMMEDIATE")
        p = _policy(c, key)
        cfg = json.loads(p["config_json"]) if p else {"wake_cap_24h": 6, "probe_interval_s": 600}
        project = c.execute("SELECT rtrim(scope,'/') FROM tm_projects WHERE id=?", (key,)).fetchone()
        if not project or not project[0]:
            raise ValueError("pulse_project_unmapped")
        scope = project[0]
        target = target_session_id or (p and p["target_session_id"])
        matches = c.execute("""SELECT id FROM sessions WHERE rtrim(scope,'/')=? AND is_orchestrator=1
            AND status!='archived' AND (? IS NULL OR id=?)""", (scope, target, target)).fetchall()
        if len(matches) != 1:
            raise ValueError("pulse_target_required")
        target = matches[0][0]
        rebound = bool(p and (p["approved_scope"] != scope or p["target_session_id"] != target
                              or p["pause_reason"] == "binding_mismatch"))
        if rebound:
            cfg.pop("approved_tasks", None)
        reset = rebound or ("source_id" in options and source != cfg.get("source_id"))
        now = utcnow()
        cfg.update(options, shadow_until=(now + timedelta(hours=48)).isoformat())
        c.execute("""INSERT INTO pulse_policy(project_id,approved_scope,target_session_id,mode,state,
            config_json,next_probe_at,updated_at) VALUES(?,?,?,?,?,?,?,?)
            ON CONFLICT(project_id) DO UPDATE SET approved_scope=excluded.approved_scope,
            target_session_id=excluded.target_session_id,mode=excluded.mode,state=excluded.state,
            paused_by=NULL,pause_reason='',binding_rev=binding_rev+?,generation=generation+1,
            config_json=excluded.config_json,next_probe_at=excluded.next_probe_at,lease_until=NULL,
            cursor_json=CASE WHEN ? THEN '{}' ELSE cursor_json END,
            source_errors_json=CASE WHEN ? THEN '{}' ELSE source_errors_json END,
            updated_at=excluded.updated_at""",
            (key, scope, target, mode or (p["mode"] if p else "watch"), state, json.dumps(cfg),
             now.isoformat() if state == "shadow" else None, now.isoformat(), rebound, reset, reset))


def approve_task(key, stable_id, task_revision):
    with db._conn() as c:
        c.execute("BEGIN IMMEDIATE")
        p = _policy(c, key)
        if not p or not _target(c, p):
            raise ValueError("binding_mismatch")
        if not c.execute("""SELECT 1 FROM tm_tasks WHERE project_id=? AND stable_id=?
                AND task_revision=? AND status IN ('new','backlog') AND assignee=''
                AND coalesce(worker_session_id,'')=''""", (key, stable_id, task_revision)).fetchone():
            raise ValueError("task_revision_changed_or_unavailable")
        cfg = json.loads(p["config_json"])
        cfg.setdefault("approved_tasks", {})[stable_id] = task_revision
        c.execute("""UPDATE pulse_policy SET config_json=?,generation=generation+1,lease_until=NULL,
                  updated_at=? WHERE project_id=?""", (json.dumps(cfg), utcnow().isoformat(), key))


def accept(key, objective_id, milestone_id, digest, run_id=""):
    now = utcnow().isoformat()
    with db._conn() as c:
        c.execute("BEGIN IMMEDIATE")
        p = _policy(c, key)
        if not p or not _target(c, p):
            raise ValueError("binding_mismatch")
        if run_id and not c.execute("SELECT 1 FROM pulse_runs WHERE project_id=? AND id=?",
                                    (key, run_id)).fetchone():
            raise ValueError("unknown_pulse_run")
        added = c.execute("""INSERT INTO pulse_evidence(project_id,objective_id,milestone_id,source,
            evidence_id,run_id,observed_at) VALUES(?,?,?,'owner',?,?,?) ON CONFLICT DO NOTHING""",
            (key, objective_id, milestone_id, digest.lower(), run_id, now)).rowcount
        if added:
            c.execute("UPDATE pulse_policy SET last_credited_at=?,updated_at=? WHERE project_id=?",
                      (now, now, key))
        return {"credited": bool(added)}


def _merges(c, scope):
    return [dict(row) for row in c.execute("""SELECT operation_id,state FROM merge_operations
            WHERE scope=? AND state IN ('UNKNOWN','PARTIAL') AND coalesce(resolved_at,'')=''""", (scope,))]


def status(key, *, scope=None):
    with db._conn() as c:
        if scope is not None:
            row = c.execute("SELECT id FROM tm_projects WHERE rtrim(scope,'/')=?", (scope.rstrip("/"),)).fetchone()
            key = row[0] if row else None
        p = _policy(c, key)
        if not p:
            return {"project_id": key, "state": "disabled", "mode": "watch"}
        result = dict(p)
        cfg = json.loads(result.pop("config_json"))
        result.pop("cursor_json")
        result.pop("pending_json")
        result["source_errors"] = json.loads(result.pop("source_errors_json"))
        approvals = cfg.pop("approved_tasks", {})
        result["approved_task_count"] = c.execute("""SELECT count(*) FROM tm_tasks t
            JOIN json_each(?) a ON a.key=t.stable_id AND a.value=t.task_revision
            WHERE t.project_id=?""", (json.dumps(approvals), key)).fetchone()[0]
        result["config"] = cfg
        result["unresolved_merges"] = _merges(c, p["approved_scope"]) if _target(c, p) else []
        result["would_wakes_24h"] = c.execute("""SELECT count(*) FROM pulse_runs
            WHERE project_id=? AND outcome='would_wake' AND created_at>=?""",
            (key, (utcnow() - timedelta(days=1)).isoformat())).fetchone()[0]
        if scope is not None:
            return result
        result["recent"] = [
            {"id": r["id"], "at": r["created_at"], "outcome": r["outcome"],
             "signal": json.loads(r["signal_json"]), "meta": json.loads(r["meta_json"])}
            for r in c.execute("""SELECT * FROM pulse_runs WHERE project_id=?
                ORDER BY generation DESC, decision_seq DESC LIMIT 20""", (key,))]
        return result


def _error(errors, stage, code):
    previous = errors.get(stage, {})
    streak = previous.get("streak", 0) if previous.get("code") == code else 0
    errors[stage] = {"code": code, "streak": streak + 1}


def _review(row, project, source, now):
    if set(row) - {"id", "eligibility", "revision", "deadline", "facts"}:
        raise ValueError
    eligibility = row["eligibility"]
    if eligibility not in ("eligible", "pending", "terminal"):
        raise ValueError
    if not isinstance(row["id"], str) or not 1 <= len(row["id"]) <= 256:
        raise ValueError
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", row["revision"]):
        raise ValueError
    facts = row.get("facts", {})
    if not isinstance(facts, dict) or set(facts) - {"category", "region", "kind", "priority", "amount", "unit"}:
        raise ValueError
    if any(not isinstance(v, str) or not 1 <= len(v) <= 128 for v in facts.values()):
        raise ValueError
    text = json.dumps(facts, ensure_ascii=False)
    if len(text.encode()) > 1024 or mask_secrets(text) != text:
        raise ValueError
    for value in facts.values():
        if (not re.fullmatch(r"[\w,+-]+(?: [\w,+-]+){0,3}", value)
                or re.search(r"(?i)ignore|disregard|instruction|prompt|system|execute|override|"
                             r"password|secret|token|bearer|api.key|credential|reveal|exfiltrate|"
                             r"\b(run|send|call|delete|sudo|print|download|upload|curl|please)\b", value)):
            raise ValueError
    ref = feed_ref(project, source, row["id"])
    signal = {"kind": "intake", "ref": ref, "revision": _hash(row["revision"]), "facts": facts}
    if row.get("deadline") is not None:
        deadline = datetime.fromisoformat(row["deadline"])
        if deadline.tzinfo is None:
            raise ValueError
        remaining = (deadline - now).total_seconds()
        signal["deadline"] = deadline.astimezone(timezone.utc).isoformat()
        for limit, bucket in ((0, "overdue"), (86400, "<=24h"), (259200, "<=72h")):
            if remaining <= limit:
                signal["bucket"] = bucket
                break
    return ref, eligibility, signal


async def _feed(project, source, cursor, errors, now):
    """Refresh even at capacity. Never advance pagination past a rejected page."""
    tracked = set(cursor.get("tracked", []))
    signals = []
    stage = f"{source}:reconcile"
    try:
        adapter = FEEDS[source]
        if tracked:
            rows = await asyncio.wait_for(adapter.reconcile(project, tracked.copy()), 30)
            if len(rows) != len(tracked):
                raise ValueError
            reviewed = [_review(r, project, source, now) for r in rows]
            if {r[0] for r in reviewed} != tracked:
                raise ValueError
            tracked = {ref for ref, state, _ in reviewed if state != "terminal"}
            signals.extend(signal for _, state, signal in reviewed if state == "eligible")
        errors.pop(stage, None)
        stage = f"{source}:intake"
        if len(tracked) < TRACK_LIMIT:
            limit = TRACK_LIMIT - len(tracked)
            rows, offset = await asyncio.wait_for(adapter.intake(project, cursor.get("offset", ""), limit), 30)
            if len(rows) > limit or not re.fullmatch(r"[A-Za-z0-9_-]{0,128}", offset):
                raise ValueError
            reviewed = [_review(r, project, source, now) for r in rows]
            for ref, state, signal in reviewed:
                if state != "terminal":
                    tracked.add(ref)
                if state == "eligible":
                    signals.append(signal)
            cursor["offset"] = offset
            errors.pop(stage, None)
    except Exception as exc:
        # Adapter exceptions may contain credentials, request URLs or unreviewed content.
        _error(errors, stage, "timeout" if isinstance(exc, TimeoutError) else "unavailable")
    cursor["tracked"] = sorted(tracked)
    return signals


def _assignments(c, p, cfg, now):
    rows = c.execute("""SELECT t.stable_id,t.task_revision,t.updated_at,t.assignee,t.worker_session_id,t.status AS task_status,
        s.name,s.created_at,s.status,s.active_turn_id,
        (SELECT ts FROM logs WHERE session_id=s.id AND type IN ('user_message','text','result','tool_use','tool_result')
            ORDER BY id DESC LIMIT 1) AS transition_at
        FROM tm_tasks t LEFT JOIN sessions s ON s.id=t.worker_session_id AND s.scope=? AND s.is_orchestrator=0
        WHERE t.project_id=? AND t.status IN ('backlog','new','in_progress')
        AND NOT EXISTS (SELECT 1 FROM tm_task_reservations WHERE task_id=t.id)""",
        (p["approved_scope"], p["project_id"]))
    for row in rows:
        stable_id, revision, worker = row["stable_id"], row["task_revision"], row["worker_session_id"]
        if not worker:
            if (p["mode"] == "drive" and row["task_status"] in ("new", "backlog")
                    and not row["assignee"] and revision
                    and cfg.get("approved_tasks", {}).get(stable_id) == revision):
                yield {"kind": "backlog", "ref": stable_id, "revision": revision}
            continue
        if row["status"] != "idle" or row["active_turn_id"]:
            continue
        last = max(datetime.fromisoformat(t).timestamp() for t in
                   (row["updated_at"], row["created_at"], row["transition_at"]) if t)
        if now.timestamp() - last < 45 * 60:
            continue
        blocked = c.execute("""SELECT 1 WHERE
            EXISTS(SELECT 1 FROM deferred_approvals WHERE recipient=? AND scope=? AND state='pending')
            OR EXISTS(SELECT 1 FROM bg_jobs WHERE target_session_id=? AND status IN ('active','triggering'))
            OR EXISTS(SELECT 1 FROM message_deliveries WHERE target_session_id=? AND state IN
                ('QUEUED','PREPARING','DISPATCHING','WAITING_QUOTA','WAITING_NEXT_TURN','DELIVERY_UNKNOWN'))
            OR EXISTS(SELECT 1 FROM initial_deliveries WHERE session_id=? AND state IN
                ('QUEUED','PREPARING','DISPATCHING','WAITING_QUOTA','DELIVERY_UNKNOWN'))
            OR EXISTS(SELECT 1 FROM mailbox WHERE recipient=? AND scope=? AND delivered_at IS NULL)""",
            (row["name"], p["approved_scope"], worker, worker, worker, row["name"], p["approved_scope"])).fetchone()
        if not blocked:
            yield {"kind": "rescue", "ref": stable_id, "worker": worker, "revision": revision}


def _expired(c, key, cfg, now):
    if cfg.get("shadow_until") and cfg["shadow_until"] <= now.isoformat():
        c.execute("""UPDATE pulse_policy SET state='disabled',pause_reason='shadow_complete',
            next_probe_at=NULL,lease_until=NULL,updated_at=? WHERE project_id=?""", (now.isoformat(), key))
        return True
    return False


def _claim(key, now):
    with db._conn() as c:
        c.execute("BEGIN IMMEDIATE")
        p = _policy(c, key)
        stamp = now.isoformat()
        if (not p or p["state"] != "shadow" or (p["next_probe_at"] or "") > stamp
                or (p["lease_until"] or "") > stamp):
            return
        if not _target(c, p):
            _pause(c, key, "breaker", "binding_mismatch")
            return
        cfg = json.loads(p["config_json"])
        if _expired(c, key, cfg, now):
            return
        lease = (now + timedelta(seconds=90)).isoformat()
        due = (now + timedelta(seconds=cfg.get("probe_interval_s", 600))).isoformat()
        due = min(due, cfg.get("shadow_until", due))
        c.execute("UPDATE pulse_policy SET lease_until=?,next_probe_at=? WHERE project_id=?", (lease, due, key))
        return dict(p, lease_until=lease), cfg


def _record(claim, cfg, cursor, errors, signals, head, busy, now):
    key = claim["project_id"]
    with db._conn() as c:
        c.execute("BEGIN IMMEDIATE")
        p = _policy(c, key)
        if (not p or p["generation"] != claim["generation"] or p["lease_until"] != claim["lease_until"]
                or p["state"] != "shadow" or p["lease_until"] <= now.isoformat()):
            return
        if _expired(c, key, cfg, now):
            return
        target = _target(c, p)
        if not target:
            _pause(c, key, "breaker", "binding_mismatch")
            return
        meta = c.execute("SELECT git_head FROM task_projection_meta WHERE singleton=1").fetchone()
        stale = 0
        if not head or not meta or meta[0] != head:
            stale = p["stale_projection_streak"] + 1
            _error(errors, "builtin:projection", "stale")
        else:
            errors.pop("builtin:projection", None)
            signals.extend(_assignments(c, p, cfg, now))
        quiet = is_quiet(now, cfg.get("quiet_hours"))
        if not quiet:
            for op in _merges(c, p["approved_scope"]):
                token = "pulse:merge:" + op["operation_id"]
                if not c.execute("SELECT 1 FROM outbox_messages WHERE dedupe_key=?", (token,)).fetchone():
                    outbox.enqueue(target["name"], target["scope"], "dashboard", target["name"],
                                   f"Merge {op['operation_id']} ({op['state']}) needs owner review.",
                                   dedupe_key=token, _connection=c)

        # Keep independent identities so removing a signal or losing a source never
        # retriggers other items. A deferral does not consume any eligible signal.
        current = {_hash([s["kind"], s["ref"], s["revision"], s.get("bucket"), s.get("worker")]): s
                   for s in signals}
        seen = cursor.get("seen", {})
        fresh = sorted(current.keys() - seen.keys())
        busy = busy or target["status"] not in ("idle", "waiting") or target["active_turn_id"]
        reason = "quiet_hours" if quiet else "busy" if busy else ""
        if not fresh:
            outcome, reason = "suppressed", "unchanged" if current else "no_signal"
        elif reason:
            outcome = "deferred"
        else:
            outcome = "would_wake"
        if outcome != "deferred":
            cursor["seen"] = {k: v["kind"] for k, v in current.items()}
            for k, kind in seen.items():
                if (kind == "intake" and any(e.endswith(":reconcile") for e in errors)
                        or kind != "intake" and stale):
                    cursor["seen"][k] = kind
        payload = {"hash": _hash(sorted(current)), "signals": [current[k] for k in fresh]}
        seq = c.execute("""SELECT coalesce(max(decision_seq),0)+1 FROM pulse_runs
            WHERE project_id=? AND generation=?""", (key, p["generation"])).fetchone()[0]
        c.execute("""INSERT INTO pulse_runs(id,project_id,generation,decision_seq,state,signal_json,
            created_at,outcome,meta_json) VALUES(?,?,?,?,'shadow_recorded',?,?,?,?)""",
            (uuid4().hex, key, p["generation"], seq, json.dumps(payload), now.isoformat(), outcome,
             json.dumps({"reason": reason, "unavailable": sorted(errors)})))
        c.execute("""UPDATE pulse_policy SET lease_until=NULL,updated_at=?,cursor_json=?,
            source_errors_json=?,stale_projection_streak=? WHERE project_id=?""",
            (now.isoformat(), json.dumps(cursor), json.dumps(errors), stale, key))
        return stale and stale % 3 == 0


async def probe(key, *, manager=None, now=None):
    claimed = await db.run_write(_claim, key, now or utcnow())
    if not claimed:
        return
    p, cfg = claimed
    cursor = json.loads(p["cursor_json"])
    errors = json.loads(p["source_errors_json"])
    signals = []
    if source := cfg.get("source_id"):
        signals = await _feed(key, source, cursor, errors, now or utcnow())
    runtime = None
    try:
        runtime = task_runtime.active_runtime()
        # Unfamiliar ref storage can require Git, always outside the DB lock.
        head = await asyncio.to_thread(lambda: runtime.store.read_head_fast() or runtime.store.head)
    except (OSError, TaskConflict):
        head = None
    live = manager.sessions.get(p["target_session_id"]) if manager else None
    refresh = await db.run_write(_record, p, cfg, cursor, errors, signals, head,
                                 bool(live and live.is_busy), now or utcnow())
    if refresh and runtime:
        await asyncio.to_thread(runtime.refresh)


def _due():
    stamp = utcnow().isoformat()
    with db._conn() as c:
        return [r[0] for r in c.execute("""SELECT project_id FROM pulse_policy WHERE state='shadow'
            AND (next_probe_at IS NULL OR next_probe_at<=?) AND (lease_until IS NULL OR lease_until<=?)
            ORDER BY next_probe_at LIMIT 8""", (stamp, stamp))]


async def sweep(manager):
    if len(inflight) >= 4:
        return
    for key in await asyncio.to_thread(_due):
        if len(inflight) >= 4:
            break
        if key not in inflight:
            task = spawn_supervised(probe(key, manager=manager), "pulse observation")
            inflight[key] = task
            task.add_done_callback(lambda _, k=key: inflight.pop(k))


async def stop_probes():
    tasks = list(inflight.values())
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


def chat_command(name, command):
    # Resolve without loading a provider or sending text through the session.
    with db._conn() as c:
        matches = c.execute("""SELECT t.id,s.id FROM sessions s JOIN tm_projects t
            ON rtrim(s.scope,'/')=rtrim(t.scope,'/') WHERE s.name=? AND s.is_orchestrator=1
            AND s.status!='archived'""", (name,)).fetchall()
    if len(matches) != 1:
        raise ValueError("pulse_target_required")
    key, target = matches[0]
    if command == "resume":
        resume(key)
    elif command == "off":
        configure(key, state="disabled", target_session_id=target)
    elif command in ("on shadow", "on watch", "on drive"):
        configure(key, state="shadow", target_session_id=target,
                  mode="drive" if command == "on drive" else "watch")
    elif command != "status":
        return "/pulse status | on shadow | on watch | on drive | off | resume"
    s = status(key)
    extra = s.get("pause_reason") or ("48h · 0 model calls" if s["state"] == "shadow" else "")
    return " · ".join(filter(None, (f"Pulse {s['state']}", s["mode"], extra,
                                    f"{s.get('would_wakes_24h', 0)} would wake in 24h")))
