"""Summarize owner-controlled Orchestra tool failures over adjacent UTC windows."""
import argparse
from collections import Counter, defaultdict
import datetime as dt
import json
import re
import sys

if __package__:
    from . import hub_idle_watch as watch
else:
    import hub_idle_watch as watch


# Only these labels and instructions may reach a digest. Raw tools, sessions,
# registration suffixes and error payloads can contain private information.
LABELS = {
    "acp": ("ACP", "Сбой без диагностики", "Проверить терминальное событие ACP."),
    "archive": ("kill_worker", "Тайм-аут архивации", "Сверить квитанцию архивации."),
    "transport": ("Orchestra MCP", "Транспортный тайм-аут", "Проверить задержку локального HTTP."),
    "ownership": ("spawn_worker", "Формат owned_dirs", "Проверить массив и JSON-кодирование."),
    "uuid": ("send_message", "Некорректный UUID delivery_id", "Проверить схему delivery_id."),
    "alias": ("temp_rule", "Псевдоним id/rule_id", "Проверить вызовы обновления и удаления."),
}
RUNTIMES = {"antigravity", "codex", "hub", "harness", "claude", "gemini"}
NATIVE_ACP = {"run_command", "read_file", "edit_file", "write_file", "manage_task",
              "run manage_task", "read_image"}
NOISE = re.compile(r"quota|rate.limit|permission|admission|forbidden|dirty|stale|busy|"
                   r"(?:test|mutation|publish|publication)[_ -]?(?:gate|guard|fail)|head changed")
LOCAL = re.compile(r"^mcp_{1,2}orchestra_{1,2}(.+)$")
TRANSPORT = re.compile(r"\breadtimeout\b|\b(?:http|transport|request|read|mcp) (?:timed out|timeout)\b")


def classify(runtime, tool, error):
    tool = (tool or "").lower().strip()
    if tool.startswith("run mcp_"):
        tool = tool.removeprefix("run ")
    match = LOCAL.fullmatch(tool)
    target = match.group(1) if match else ""
    for canonical in ("orchestra_tool_call", "spawn_worker", "send_message", "temp_rule_remove",
                      "temp_rule_update", "kill_worker"):
        if target.endswith("_" + canonical):
            target = canonical
            break
    wrapper = target == "orchestra_tool_call"
    message = (error or "").strip().lower()
    if runtime == "antigravity" and (match or tool in NATIVE_ACP) and (
        not message or message in {"failed_no_diagnostic", "status=failed; no diagnostic output"}
        or (tool == "run_command" and message.startswith("command failed. antigravity returned no diagnostic output."))
    ):
        return "acp"
    if not match or NOISE.search(message):
        return None
    if "owned_dirs" in message and (target == "spawn_worker" or wrapper) and re.search(
            r"valid string|input_type=list|json|encoding", message):
        return "ownership"
    if "delivery_id" in message and "uuid" in message and (target == "send_message" or wrapper):
        return "uuid"
    if "rule_id" in message and "required" in message and re.search(r"\bid\b", message) and (wrapper or target in {"temp_rule_remove", "temp_rule_update"}):
        return "alias"
    if TRANSPORT.search(message):
        if target == "kill_worker" or target.endswith("_kill_worker") or (wrapper and re.search(r"\bkill_worker\b", message)):
            return "archive"
        return "transport"
    return None


def collect(db, start, end):
    prior = Counter()
    current = Counter()
    sessions = defaultdict(set)
    seen = set()
    earlier = start - (end - start)
    rows = db.execute("""
        SELECT ts, runtime, tool_name, error_text, session_name, scope, tool_use_id
        FROM tool_errors WHERE date(ts) BETWEEN date(?) AND date(?)
        ORDER BY julianday(ts), rowid
    """, (earlier.isoformat(), end.isoformat()))
    for row in rows:
        timestamp = watch.utc(row["ts"])
        if not earlier <= timestamp < end:
            continue
        runtime = row["runtime"]
        identity = runtime, row["tool_use_id"]
        if row["tool_use_id"]:
            if identity in seen:
                continue
            seen.add(identity)
        family = classify(runtime, row["tool_name"], row["error_text"])
        if not family or runtime not in RUNTIMES:
            continue
        group = runtime, family
        if timestamp < start:
            prior[group] += 1
        else:
            current[group] += 1
            if row["session_name"]:
                sessions[group].add((row["scope"], row["session_name"]))
    return prior, current, sessions


def qualifying(prior, current, sessions, reported):
    entries = []
    active = {}
    for group, count in current.items():
        before = prior[group]
        distinct = len(sessions[group])
        if count < 6 or distinct < 3 or count < max(2 * before, before + 4):
            continue
        runtime, family = group
        identity = watch.key(*group)
        last = reported.get(identity)
        if last is not None:
            active[identity] = last
            if count < max(2 * last, last + 4):
                continue
        tool, signature, check = LABELS[family]
        entries.append((identity, dict(runtime=runtime, tool=tool, signature=signature,
                                       current=count, prior=before, sessions=distinct, check=check)))
    entries.sort(key=lambda pair: (pair[1]["prior"] - pair[1]["current"], pair[0]))
    top = entries[:5]
    active.update((identity, entry["current"]) for identity, entry in top)
    return [entry for _, entry in top], active


def markdown(entries, start, end):
    lines = [f"**Ошибки Orchestra** · {start.isoformat()} — {end.isoformat()}"]
    for row in entries:
        lines.append("- {runtime} · {tool} · {signature}: {current}, ранее {prior}, "
                     "сессий {sessions}. {check}".format(**row))
    return "\n".join(lines)


def digest(args):
    end = watch.utc(args.now_utc) if args.now_utc else dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    start = end - dt.timedelta(hours=args.window_hours)
    apply = args.apply and not args.dry_run
    cron = args.cron and not args.dry_run
    replayed = None
    with watch.state_file(args.state, apply or cron) as state:
        if cron and state.get("pending"):
            raise RuntimeError("unresolved direct delivery")
        # Replay the identical window/body after a lost acceptance response.
        if apply and state.get("pending"):
            pending = state["pending"]
            watch.send(args, watch.OWNER, pending["payload"])
            replayed = pending
            state = pending["next"]
            watch.save(args.state, state)
        entries = []
        if state.get("end", "") < end.isoformat():
            with watch.database(args.db) as db:
                counts = collect(db, start, end)
            entries, active = qualifying(*counts, state.get("reported", {}))
            next_state = dict(end=end.isoformat(), reported=active)
            if cron:
                # cron_command owns delivery. Persist only after writing its input.
                print(markdown(entries, start, end) if entries else "NO_QUALIFYING_CLUSTERS", flush=True)
                watch.save(args.state, next_state)
                return
            if apply:
                if entries:
                    payload = dict(scope=str(watch.ROOT), wake=True, message=markdown(entries, start, end),
                                   delivery_id=watch.delivery_id("tool_errors", start.isoformat()))
                    state["pending"] = dict(payload=payload, next=next_state, entries=entries)
                    watch.save(args.state, state)
                    watch.send(args, watch.OWNER, payload)
                watch.save(args.state, next_state)
    if replayed and not entries:
        entries = replayed["entries"]
    if not entries:
        print("NO_QUALIFYING_CLUSTERS")
    elif args.json:
        print(json.dumps(entries, ensure_ascii=False))
    elif apply:
        # The API already accepted the digest. Echoing its heading would also
        # trigger a cron_command watching stdout, including on pending replay.
        print("TOOL_ERRORS_DIGEST_SENT")
    else:
        print(markdown(entries, start, end))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    watch.common_args(parser, "tool_errors_digest_state.json")
    parser.add_argument("--cron", action="store_true",
                        help="print Markdown for cron_command and remember reported clusters without HTTP delivery")
    parser.add_argument("--window-hours", type=watch.positive, default=72)
    parser.add_argument("--now-utc")
    parser.add_argument("--json", action="store_true")
    try:
        args = parser.parse_args(argv)
        if args.cron and (args.apply or args.json):
            parser.error("--cron cannot be combined with --apply or --json")
        digest(args)
        return 0
    except Exception as exc:
        print(f"TOOL_ERRORS_DIGEST_ERROR: {type(exc).__name__}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
