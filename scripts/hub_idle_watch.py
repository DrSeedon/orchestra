"""Find idle Hub workers and notify their owning orchestrators."""
import argparse
import fcntl
import json
import math
import tempfile
import uuid
from contextlib import contextmanager, nullcontext
from urllib.parse import quote

import httpx
from dotenv import dotenv_values
import datetime as dt
import os
import sqlite3
import sys
from collections import defaultdict
from contextlib import closing
from pathlib import Path

IDLE_MINUTES = 24 * 60
ORCHESTRATOR_ROLES = {"orchestrator", "sub-orchestrator"}


def _aware_datetime(value):
    parsed = dt.datetime.fromisoformat(value)
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("log timestamp has no timezone")
    return parsed


def inferred_idle_since(logs):
    """Infer only from logged transitions; an unknown event invalidates the anchor."""
    state = "unknown"
    idle_since = None
    for event in logs:
        event_type = event["type"]
        content = event["content"]
        if event_type == "status":
            if content.startswith("turn ended"):
                state = "idle"
                idle_since = _aware_datetime(event["ts"])
            elif content.startswith("waiting for bg jobs"):
                state = "waiting"
                idle_since = None
            elif "stopped (server shutdown)" in content:
                state = "interrupted"
                idle_since = None
            elif "stopped (manual interrupt)" in content:
                if state != "idle":
                    idle_since = _aware_datetime(event["ts"])
                state = "idle"
            elif content.startswith(("context unknown", "auto-report skipped")):
                continue
            else:
                state = "unknown"
                idle_since = None
        else:
            state = "active" if event_type in {"user_message", "text", "tool", "tool_result"} else "unknown"
            idle_since = None
    return idle_since if state == "idle" else None


def idle_hub_workers(sessions, session_logs, now, idle_minutes=IDLE_MINUTES):
    by_id = {row["id"]: row for row in sessions}
    owners = defaultdict(list)
    threshold = dt.timedelta(minutes=idle_minutes)

    for worker in sessions:
        if worker.get("is_orchestrator") or worker.get("role") in ORCHESTRATOR_ROLES:
            continue
        desc = (worker.get("description") or "").lstrip().lower()
        if desc.startswith("lifecycle=persistent"):
            continue
        if worker["status"] != "idle" or not worker["model"].startswith("hub-"):
            continue
        events = session_logs.get(worker["id"], ())
        idle_since = inferred_idle_since(events)
        if idle_since is None:
            continue
        if now - idle_since <= threshold:
            continue

        parent_id = worker.get("parent_id")
        seen = set()
        while parent_id and parent_id not in seen:
            seen.add(parent_id)
            parent = by_id.get(parent_id)
            if parent is None:
                break
            if parent.get("is_orchestrator") or parent.get("role") in ORCHESTRATOR_ROLES:
                owners[parent["name"]].append((worker["name"], idle_since))
                break
            parent_id = parent.get("parent_id")

    return owners


def render_hub_idle(owners, now):
    lines = []
    for owner, workers in sorted(owners.items()):
        details = []
        for name, ended in sorted(workers):
            minutes = (now - ended).total_seconds() / 60
            details.append(f"{name} ({minutes:.2f} min)")
        lines.append(f"HUB_IDLE {owner}: " + "; ".join(details))
    return "\n".join(lines)


def legacy_main():
    try:
        idle_minutes = int(sys.argv[1]) if len(sys.argv) > 1 else IDLE_MINUTES
        configured = os.environ.get("ORCHESTRA_DB_PATH", "").strip()
        if not configured:
            raise RuntimeError("ORCHESTRA_DB_PATH is unset")
        path = Path(configured)
        if not path.is_absolute():
            path = Path(__file__).resolve().parents[1] / path
        with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as db:
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            db.row_factory = sqlite3.Row
            db.execute("select session_id, ts, type, content from logs limit 0")
            if db.execute("select 1 from logs limit 1").fetchone() is None:
                raise RuntimeError("logs table is empty")
            sessions = [dict(row) for row in db.execute(
                "select id, name, status, model, parent_id, role, is_orchestrator from sessions"
            )]
            if not sessions:
                raise RuntimeError("sessions table is empty")
            session_logs = {}
            for row in sessions:
                if row["status"] == "idle" and row["model"].startswith("hub-"):
                    events = db.execute(
                        "select ts, type, substr(content, 1, 120) as content "
                        "from logs where session_id=? order by id",
                        (row["id"],),
                    ).fetchall()
                    session_logs[row["id"]] = [dict(event) for event in events]
            now = dt.datetime.now(dt.timezone.utc)
            owners = idle_hub_workers(sessions, session_logs, now, idle_minutes)
            if owners:
                print(render_hub_idle(owners, now))
        return 0
    except Exception as exc:
        print(f"HUB_IDLE_ERROR: {type(exc).__name__}", file=sys.stderr)
        return 2


ROOT = Path(__file__).resolve().parents[1]
OWNER = "Orchestra-orchestrator"
API = "http://127.0.0.1:8888"


def utc(value):
    parsed = dt.datetime.fromisoformat(value)
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.timezone.utc)).astimezone(dt.timezone.utc)


def positive(value):
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise argparse.ArgumentTypeError("expected a positive finite number")
    return number


def common_args(parser, state_name):
    parser.add_argument("--db", type=Path, default=ROOT / "data/orchestra.db")
    parser.add_argument("--state", type=Path, default=ROOT / "data" / state_name)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--api-base", default=API)
    parser.add_argument("--env-file", type=Path, default=ROOT / ".env")


@contextmanager
def database(path):
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        yield db


@contextmanager
def state_file(path, apply):
    with (path.with_suffix(path.suffix + ".lock").open("a") if apply else nullcontext()) as lock:
        if apply:
            fcntl.flock(lock, fcntl.LOCK_EX)
        yield json.loads(path.read_text()) if path.exists() else {}


def save(path, state):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as tmp:
        try:
            json.dump(state, tmp)
            tmp.flush()
            os.fsync(tmp.fileno())
            os.replace(tmp.name, path)
        finally:
            Path(tmp.name).unlink(missing_ok=True)


def key(*parts):
    return json.dumps(parts, separators=(",", ":"), ensure_ascii=False)


def delivery_id(*parts):
    return str(uuid.uuid5(uuid.NAMESPACE_URL, key(*parts)))


def send(args, parent, payload):
    token = os.environ.get("INTERNAL_TOKEN") or dotenv_values(args.env_file).get("INTERNAL_TOKEN")
    if not token:
        raise RuntimeError("missing INTERNAL_TOKEN")
    url = f"{args.api_base.rstrip('/')}/api/sessions/{quote(parent, safe='')}/send"
    response = httpx.post(url, json=payload, headers={"Authorization": f"Bearer {token}"}, timeout=30)
    response.raise_for_status()
    receipt = response.json()
    if not (receipt.get("ok") or receipt.get("accepted")):
        raise RuntimeError("missing acceptance receipt")


def idle_groups(args, now, state):
    groups = defaultdict(list)
    with database(args.db) as db:
        cols = {row[1] for row in db.execute("PRAGMA table_info(sessions)")}
        filters = [
            "s.status NOT IN ('archived','running')",
            "(s.backend_type='hub' OR s.model LIKE 'hub%')",
        ]
        if "is_orchestrator" in cols:
            filters.append("COALESCE(s.is_orchestrator, 0) = 0")
        if "role" in cols:
            filters.append("COALESCE(s.role, '') NOT IN ('orchestrator', 'sub-orchestrator')")
        if "description" in cols:
            filters.append("LOWER(LTRIM(COALESCE(s.description, ''))) NOT LIKE 'lifecycle=persistent%'")
        where_clause = " AND ".join(filters)
        for row in db.execute(f"""
            SELECT s.name, s.model, s.scope, s.parent_name,
                COALESCE((SELECT MAX(ts) FROM logs WHERE session_id=s.id),
                         NULLIF(s.finished_at,''), s.created_at) AS anchor
            FROM sessions s WHERE {where_clause}
            ORDER BY s.scope, s.parent_name, s.name
        """):
            hours = (now - utc(row["anchor"])).total_seconds() / 3600
            if hours < args.warn_hours:
                continue
            tier = "hard" if hours >= args.hard_hours else "warn"
            parent = row["parent_name"] or OWNER
            scope = row["scope"] if row["parent_name"] else str(ROOT)
            identity = key(row["scope"], parent, row["name"], tier)
            last = state.get(identity)
            if tier == "hard" and state.get(key(row["scope"], parent, row["name"], "warn"), 0) > (last or 0):
                last = None
            if last is None or now.timestamp() - last >= args.ping_cooldown_hours * 3600:
                groups[scope, parent].append((identity, row["name"], row["model"], hours, tier))

    return groups


def reminder(scope, rows, members, bucket):
    lines = [f"- {name} ({model}), {hours:.1f} ч, {tier}" for _, name, model, hours, tier in rows]
    message = "\n".join(["Простой Hub-воркеров:", *lines,
        "Проверь worker_wip, влей или сохрани принятую работу и архивируй через kill_worker. "
        "Если воркер нужен, укажи причину."])
    payload = dict(scope=scope, wake=True, message=message,
                   delivery_id=delivery_id("idle", members, bucket))
    return payload


def notify_group(args, state, scope, parent, rows, now, apply):
    members = [r[0] for r in rows]
    bucket = int(now.timestamp() // (args.ping_cooldown_hours * 3600))
    pending_key = key("pending", scope, parent)
    pending = state.get(pending_key)
    if apply and pending and set(pending["members"]).issubset(members):
        send(args, parent, pending["payload"])
        state.update(dict.fromkeys(pending["members"], now.timestamp()))
        del state[pending_key]
        save(args.state, state)
        rows = [r for r in rows if r[0] not in pending["members"]]
        members = [r[0] for r in rows]
    if apply and rows:
        payload = reminder(scope, rows, members, bucket)
        state[pending_key] = dict(payload=payload, members=members)
        save(args.state, state)
        send(args, parent, payload)
        del state[pending_key]
        state.update(dict.fromkeys(members, now.timestamp()))
        save(args.state, state)


def run_idle(args, now):
    apply = args.apply and not args.dry_run
    summary = []
    failed = False
    with state_file(args.state, apply) as state:
        for (scope, parent), rows in idle_groups(args, now, state).items():
            group = dict(parent=parent, workers=[
                dict(name=name, model=model, hours=round(hours, 2), tier=tier)
                for _, name, model, hours, tier in rows])
            try:
                notify_group(args, state, scope, parent, rows, now, apply)
            except (httpx.HTTPError, RuntimeError, ValueError) as exc:
                group["error"] = type(exc).__name__
                if isinstance(exc, httpx.HTTPStatusError):
                    group["http_status"] = exc.response.status_code
                failed = True
            summary.append(group)
    print(json.dumps(dict(applied=apply, groups=summary), ensure_ascii=False))
    return 2 if failed else 0


def main(argv=None):
    if argv is None and (sys.argv[1:2] and sys.argv[1].isdigit()):
        return legacy_main()
    parser = argparse.ArgumentParser(description=__doc__)
    common_args(parser, "hub_idle_watch_state.json")
    parser.add_argument("--warn-hours", type=positive, default=6.)
    parser.add_argument("--hard-hours", type=positive, default=12.)
    parser.add_argument("--ping-cooldown-hours", type=positive, default=6.)
    args = parser.parse_args(argv)
    if args.hard_hours < args.warn_hours:
        parser.error("--hard-hours must be >= --warn-hours")
    try:
        return run_idle(args, dt.datetime.now(dt.timezone.utc))
    except Exception as exc:
        print(f"HUB_IDLE_ERROR: {type(exc).__name__}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
