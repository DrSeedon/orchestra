"""Read-only recurring-error detector for journalctl and the session log."""

from __future__ import annotations

import argparse
from contextlib import closing
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import traceback
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.db import DB_PATH
from app.secret_mask import mask_secrets

DEFAULT_WINDOW_HOURS = 168
DEFAULT_THRESHOLD = 10
_ORCHESTRA_SCOPE = str(Path(__file__).resolve().parents[1])
_PYTEST_SIGNATURE = "<PATH>: No module named pytest"
_FOREIGN_PROJECT_PYTEST_NOISE = "pytest missing outside Orchestra scope"
_HUB_PROVIDER_LIMIT = re.compile(r"\bhub_provider_limit\b|\busage limit\b", re.I)
_HUB_CREDENTIAL_REFUSAL = re.compile(
    r"the task prompt contains a credential-shaped string; refusing to send it to the hub", re.I,
)
_HUB_UNFINISHED_TOOL_NOISE = "hub unfinished tool closure"
_BASH_TERMINATED_NOISE = "bash child process termination"
_HARNESS_READ_PATH_NOISE = "harness read workspace guard refusal"
# Only the complete, single-line harness refusal. Ambiguous quotes or line breaks
# in a path stay actionable rather than swallowing a second error as path text.
_HARNESS_READ_PATH_REFUSAL = re.compile(
    r"\[read error\] path '[^'\r\n]+' is outside the workspace",
)
_SHARED_PRIVATE_NON_GIT_NOISE = "optional shared-private preparation outside Git"
# Match the complete optional-helper warning, before signature normalization can
# hide provenance or mixed errors. Both occurrences must name the same cwd;
# ambiguous colon/newline-containing paths remain actionable.
_SHARED_PRIVATE_NON_GIT_WARNING = re.compile(
    r"(?:WARNING:app\.private_folder:[ \t]*)?"
    r"Could not prepare shared private folder for (?P<cwd>[^:<>\s][^:<>\r\n]*): "
    r"git-common-dir failed in (?P=cwd): "
    r"fatal: not a git repository \(or any of the parent directories\): \.git",
)
# Only these event classes are excluded from registered-fix observation. In
# particular, HTTP success requires the raw journal record checked by _event_noise.
_POST_FIX_EVENT_NOISE = {
    "hub provider limit", "hub credential guard refusal", "hub owned_dirs guard refusal",
    _HUB_UNFINISHED_TOOL_NOISE, "successful HTTP access log", _HARNESS_READ_PATH_NOISE,
    "agent read of missing file", _SHARED_PRIVATE_NON_GIT_NOISE,
}
# session.py emits only these reset labels and ISO times (or "неизвестно").
# Accept <N> as well so classification survives numeric signature normalization.
_CODEX_QUOTA_RESET = (
    r"(?:5h|7d|primary|secondary) (?:неизвестно|"
    r"(?:\d+|<N>)(?:-(?:\d+|<N>)){2}T(?:\d+|<N>)(?::(?:\d+|<N>)){2}"
    r"(?:\.(?:\d+|<N>))?(?:Z|[+-](?:\d+|<N>):(?:\d+|<N>)))"
)
_CODEX_QUOTA_REFUSAL = re.compile(
    rf"^квота Codex исчерпана, сброс {_CODEX_QUOTA_RESET}(?:, {_CODEX_QUOTA_RESET})*$", re.I,
)
# Only the standalone upstream refusal; embedded or appended failures remain actionable.
_PROVIDER_CAPACITY_REFUSAL = re.compile(
    r"\ASelected model is at capacity\. Please try a different model\.\Z",
)
# Match only the recoverable input refusal, including its complete recovery hint.
# Other expected_head failures and appended gate/conflict errors remain visible.
_MERGE_EXPECTED_HEAD_REFUSAL = re.compile(
    r"\AMerge operation [^\s:]+: FAILED — "
    r"expected_head must be the full (?:\d+|<N>)-character SHA from worker_wip\. "
    r"Inspect worker_wip and supply its full SHA and a meaningful acceptance_note, "
    r"then start a new operation\.\Z", re.I,
)
_TRACEBACK_CHAINING_LINE = re.compile(
    r"\A(?:During handling of the above exception, another exception occurred:|"
    r"The above exception was the direct cause of the following exception:)\Z", re.I,
)
_NOISE = (
    ("hub provider limit", _HUB_PROVIDER_LIMIT),
    ("hub credential guard refusal", _HUB_CREDENTIAL_REFUSAL),
    ("hub owned_dirs guard refusal", re.compile(
        r"\bthis hub worker has no owned_dirs, and only projects marked persistent\b", re.I,
    )),
    # Only intermediate read retries; exhausted attempts surface without this prefix.
    ("hub watch read retry", re.compile(
        r"^hub t3_thread_(?:wait|read) failed; retrying in (?:\d+|<N>)s: .+", re.I,
    )),
    ("quota/rate limit", re.compile(r"quota|rate[_ -]?limit|rate_limited|subscription limit", re.I)),
    ("quota/rate limit", _CODEX_QUOTA_REFUSAL),
    ("external provider capacity", _PROVIDER_CAPACITY_REFUSAL),
    ("hook policy block", re.compile(r"PreToolUse:|hook error:|recursive rm is blocked|bounded quantifier", re.I)),
    ("external timeout", re.compile(r"(?:TG |telegram|Anthropic usage fetch).*?(?:TimeoutError|timed? ?out|rate_limited)", re.I)),
    ("expected command termination", re.compile(r"command exited with code", re.I)),
    ("merge gate refusal", re.compile(r"DIFF TOO LARGE", re.I)),
    ("merge refused: worker not idle", re.compile(r"Worker is (?:waiting|running); wait until it is idle", re.I)),
    ("merge refused: full expected_head required", _MERGE_EXPECTED_HEAD_REFUSAL),
    ("agent command exit code", re.compile(r"^Exit code (?:\d+|<N>)$", re.I)),
    ("external app tool argument", re.compile(r"This app tool requires", re.I)),
    ("external app unknown tool", re.compile(r"codex_apps/.*Unknown tool", re.I)),
    # The hub's t3-code preview browser needs the hub owner's PC; agents probing it get this.
    ("hub preview browser unavailable", re.compile(r"Preview automation open failed", re.I)),
    # Case-sensitive on purpose: a missing real `Bash` tool must still surface.
    ("agent misspelled tool name", re.compile(r"No such tool available: bash(?:_placeholder)?\b")),
    ("TG polling cut by shutdown", re.compile(r"Failed to fetch updates.*ServerDisconnectedError", re.I)),
    ("agent shell syntax", re.compile(r"-c: line (?:\d+|<N>): syntax error", re.I)),
    ("agent missing python package", re.compile(r"File \"<stdin>\".*ModuleNotFoundError", re.I)),
    # Claude Read on a path the agent guessed wrong; the tool already tells the agent.
    ("agent read of missing file", re.compile(r"^File does not exist\. Note: your current working directory is", re.I)),
    ("Bash hook fail-open under load", re.compile(r"PreToolUse failed open \(TimeoutError\): classifier deadline", re.I)),
    # uvicorn cuts open SSE connections on every service restart; the chained-traceback
    # line carries no cause of its own — the real exception is logged as a separate line.
    ("restart graceful-shutdown timeout", re.compile(r"Cancel (?:\d+|<N>) running task\(s\), timeout graceful shutdown exceeded", re.I)),
    ("traceback chaining line", _TRACEBACK_CHAINING_LINE),
)
_KNOWN_SERIES = {
    _PYTEST_SIGNATURE: {"baseline": 10, "tasks": ("V-783",)},
    "transport_timeout: Message delivery outcome is ambiguous: ReadTimeout": {
        "baseline": 10, "tasks": ("V-778", "V-782"),
    },
}
_UUID = re.compile(r"\b[0-9a-f]{8}-[0-9a-f-]{27,}\b", re.I)
_LONG_HEX = re.compile(r"\b(?:0x)?[0-9a-f]{12,}\b", re.I)
_PATH = re.compile(r"(?<![\w])(?:/(?:[^\s:'\"<>]+/?)+)")
_SESSION = re.compile(r"\[(?!secret\b|PATH\]|PROJECT\]|ID\]|N\]|SESSION\])[A-Za-z0-9_.-]+\]", re.I)
_NUMBER = re.compile(r"\b\d+(?:\.\d+)?\b")
_PREFIX = re.compile(r"^(?:WARNING|ERROR|CRITICAL|INFO|DEBUG):[\w.]+:\s*")
_SECRET_MARK = re.compile(r"\[secret[^\]]*\]", re.I)
_EXPECTED_LISTENER_END = re.compile(
    r"listen task exited without exception \(silent death\), status=AgentStatus\.(?:IDLE|WAITING)", re.I,
)
_UNEXPECTED_LISTENER_END = re.compile(
    r"listen task exited unexpectedly while RUNNING", re.I,
)
_SESSION_NAME = re.compile(r"\[([A-Za-z0-9_.-]+)\]")
_LISTENER_STATUS = re.compile(r"status=AgentStatus\.([A-Z]+)")
_URL = re.compile(r"(?:https?://|tg://)\S+", re.I)
_EMAIL = re.compile(r"\b[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}\b")
_HUB_TURN_FAILURE = re.compile(r"\bHub worker turn failed:\s*(.*)", re.I | re.S)
_HUB_HTTP_STATUS = re.compile(r"\bHTTP\s+([1-5]\d{2})\b", re.I)
_HUB_THREAD_FAILED = re.compile(r"\bhub thread ended with status failed\b", re.I)
_HUB_EXCEPTION = re.compile(r"\b([A-Za-z_]\w*(?:Error|Timeout|Exception))\b")
_SUCCESSFUL_HTTP_ACCESS_LOG = re.compile(
    r'INFO:\s+\S+\s+-\s+"\S+\s+\S+\s+HTTP/\d(?:\.\d)?"\s+2\d\d\s+OK',
)
# Applied after numeric normalization. Commas inside address tuples are not
# separators; only complete errno entries in a ClientConnectorError are sorted.
_CONNECTOR_MULTIPLE_ERRORS = re.compile(
    r"(\bClientConnectorError: [^\[\]\n]*\[Multiple exceptions: )"
    r"(\[Errno <N>\] [^\[\]\n]+(?:, \[Errno <N>\] [^\[\]\n]+)+)(\])",
)


def _canonicalize_connector_errors(value: str) -> str:
    def canonical(match: re.Match) -> str:
        causes = re.split(r", (?=\[Errno <N>\] )", match.group(2))
        return match.group(1) + ", ".join(sorted(causes)) + match.group(3)

    return _CONNECTOR_MULTIPLE_ERRORS.sub(canonical, value)


def normalize_signature(message: str) -> str:
    """Drop volatile logger prefixes, identifiers and values while retaining cause."""
    value = mask_secrets(message or "")
    # Keep expected outcomes even when a generic exception or '(no output)'
    # wrapper precedes the real hub failure. Check before truncating the text.
    if _HUB_PROVIDER_LIMIT.search(value):
        return "Hub worker turn failed: hub_provider_limit"
    if _HUB_CREDENTIAL_REFUSAL.search(value):
        return (
            "Hub worker turn failed: the task prompt contains a credential-shaped string; "
            "refusing to send it to the hub"
        )
    hub_failure = _HUB_TURN_FAILURE.search(value)
    if hub_failure:
        cause = hub_failure.group(1)
        # HTTP status is a cause, not a volatile number. Return it before _NUMBER.
        if status := _HUB_HTTP_STATUS.search(cause):
            return f"Hub worker turn failed: HTTP {status.group(1)}"
        if _HUB_THREAD_FAILED.search(cause):
            return "Hub worker turn failed: hub thread ended with status failed"
        if exception := _HUB_EXCEPTION.search(cause):
            return f"Hub worker turn failed: {exception.group(1)}"
        # Preserve unrecognised causes through the usual normalisation below.
        value = "Hub worker turn failed: " + cause
    value = _SECRET_MARK.sub("<SECRET>", value)
    value = _URL.sub("<URL>", value)
    value = _EMAIL.sub("<EMAIL>", value)
    value = _PREFIX.sub("", value.strip())
    value = _UUID.sub("<ID>", value)
    value = _LONG_HEX.sub("<ID>", value)
    value = _PATH.sub("<PATH>", value)
    value = _SESSION.sub("[SESSION]", value)
    value = re.sub(r"\bproject=[A-Za-z0-9_.-]+", "project=<PROJECT>", value, flags=re.I)
    value = _NUMBER.sub("<N>", value)
    value = _canonicalize_connector_errors(value)
    return " ".join(value.split())[:1000]


def classify_noise(signature: str) -> str | None:
    if _EXPECTED_LISTENER_END.search(signature):
        return "normal per-turn listener completion"
    for label, pattern in _NOISE:
        if pattern.search(signature):
            return label
    return None


def _event_noise(event: dict, signature: str) -> str | None:
    if (event.get("source") == "journalctl"
            and _SHARED_PRIVATE_NON_GIT_WARNING.fullmatch(event["message"])):
        return _SHARED_PRIVATE_NON_GIT_NOISE
    # Antigravity's standalone read_file miss is an ordinary tool refusal.
    # Keep legacy error banners, other tools and mixed errors actionable.
    if (event.get("source") == "logs" and event.get("type") == "tool_result"
            and event.get("tool_name") == "read_file"
            and event["message"] == '{"type": "TOOL_ERROR", "message": "file does not exist"}'):
        return "agent read of missing file"
    # V-1287: tools.read reports PathPolicyError as an ordinary tool result.
    # Check provenance and unnormalized text; identical signatures from other
    # tools or mixed/truncated messages must still count as real errors.
    if (event.get("source") == "logs" and event.get("type") == "tool_result"
            and event.get("tool_name") == "read"
            and _HARNESS_READ_PATH_REFUSAL.fullmatch(event["message"])):
        return _HARNESS_READ_PATH_NOISE
    # HubActivityStream.finish closes open tools with this exact synthetic result.
    # Check raw content and provenance before grouping identical text from real errors.
    if (event.get("source") == "logs" and event.get("type") == "tool_result"
            and event.get("tool_name") == "hub" and event["message"] == "(not finished)"):
        return _HUB_UNFINISHED_TOOL_NOISE
    # Bash prints this when a command terminates its own child process.
    if (event.get("source") == "logs" and event.get("type") == "tool_result"
            and event.get("tool_name") == "Bash" and event["message"].strip() == "Terminated"):
        return _BASH_TERMINATED_NOISE
    # The journal's error-word filter can admit successful access lines when the
    # requested URL or query contains words such as "failed" or "traceback".
    # Match the complete raw record so an error context or non-2xx response stays visible.
    if (event.get("source") == "journalctl"
            and _SUCCESSFUL_HTTP_ACCESS_LOG.fullmatch(event["message"].strip())):
        return "successful HTTP access log"
    if signature == _PYTEST_SIGNATURE and event.get("scope") != _ORCHESTRA_SCOPE:
        return _FOREIGN_PROJECT_PYTEST_NOISE
    return classify_noise(signature)


def safe_example(message: str) -> str:
    value = normalize_signature(message)
    value = re.sub(r"https?://\S+|\b\S+@\S+", "<URL>", value, flags=re.I)
    return value[:240]


def _parse_ts(value: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None


def collect_db_events(db_path: Path, since: datetime) -> list[dict]:
    uri = db_path.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=2)) as connection:
        rows = connection.execute(
            "SELECT l.ts, l.type, l.content, s.scope, s.name, l.tool_name FROM logs l "
            "LEFT JOIN sessions s ON s.id=l.session_id "
            "WHERE (l.tool_is_error=1 OR l.type='error') AND l.ts >= ? "
            "AND date(l.ts) >= substr(?, 1, 10) ORDER BY l.ts",
            (since.isoformat(), since.isoformat()),
        ).fetchall()
    return [
        {
            "source": "logs", "ts": ts, "message": content,
            "scope": scope or "", "session_name": session_name or "",
            "type": kind, "tool_name": tool_name,
        }
        for ts, kind, content, scope, session_name, tool_name in rows
        if _parse_ts(ts) and _parse_ts(ts) >= since
        and str(content or "").strip().lower() not in {"applied", "(no output)"}
    ]


def collect_journal_events(
    since: datetime, session_scopes: dict[str, str] | None = None, *, runner=subprocess.run,
) -> list[dict]:
    result = runner(
        ["journalctl", "-u", "orchestra", "--since", since.isoformat(), "-o", "json",
         "--output-fields=MESSAGE,__REALTIME_TIMESTAMP", "--no-pager"],
        check=True, capture_output=True, text=True, timeout=45,
    )
    events = []
    for line in result.stdout.splitlines():
        try:
            row = json.loads(line)
            if not isinstance(row, dict):
                continue
            message = row.get("MESSAGE")
            if isinstance(message, list):
                message = bytes(message).decode("utf-8", errors="replace")
            # journalctl JSON can emit null for fields larger than its output limit.
            if not isinstance(message, str):
                continue
            stamp = datetime.fromtimestamp(int(row["__REALTIME_TIMESTAMP"]) / 1_000_000, timezone.utc)
        except (ValueError, TypeError, KeyError, json.JSONDecodeError):
            continue
        if re.search(r"\b(?:ERROR|CRITICAL|exception|traceback|failed|error:|silent death)\b", message, re.I):
            session = _SESSION_NAME.search(message)
            scope = (session_scopes or {}).get(session.group(1), "") if session else ""
            events.append({"source": "journalctl", "ts": stamp.isoformat(), "message": message, "scope": scope})
    return events


def deduplicate_events(events: list[dict]) -> list[dict]:
    unique = []
    seen_journal_records: set[tuple[str, ...]] = set()
    for event in events:
        signature = normalize_signature(event["message"])
        if signature:
            if event["source"] == "journalctl":
                session = _SESSION_NAME.search(event["message"])
                status = _LISTENER_STATUS.search(event["message"])
                if "silent death" in event["message"].lower():
                    duplicate_key = (
                        event["ts"],
                        session.group(1) if session else "",
                        status.group(1) if status else "",
                    )
                else:
                    duplicate_key = (
                        event["ts"], session.group(1) if session else "", signature,
                    )
                if duplicate_key in seen_journal_records:
                    continue
                seen_journal_records.add(duplicate_key)
            unique.append(event)
    return unique


def _known_series_counts(events: list[dict]) -> dict[str, int]:
    counts = dict.fromkeys(_KNOWN_SERIES, 0)
    for event in events:
        signature = normalize_signature(event["message"])
        if signature == _PYTEST_SIGNATURE and event.get("scope") != _ORCHESTRA_SCOPE:
            continue
        if signature in counts:
            counts[signature] += 1
    return counts


def _journal_session_scopes(db_events: list[dict]) -> dict[str, str]:
    scopes: dict[str, str] = {}
    ambiguous: set[str] = set()
    for event in db_events:
        name = event.get("session_name")
        if not name:
            continue
        scope = event.get("scope", "")
        if name in scopes and scopes[name] != scope:
            scopes.pop(name)
            ambiguous.add(name)
        elif name not in ambiguous:
            scopes[name] = scope
    return scopes


def aggregate(events: list[dict], now: datetime, *, threshold=DEFAULT_THRESHOLD) -> tuple[list[dict], list[dict]]:
    grouped: dict[tuple[str, str | None], list[dict]] = defaultdict(list)
    for event in deduplicate_events(events):
        signature = normalize_signature(event["message"])
        grouped[(signature, _event_noise(event, signature))].append(event)
    candidates, noise = [], []
    for (signature, noise_label), rows in grouped.items():
        timestamps = [parsed for row in rows if (parsed := _parse_ts(row["ts"]))]
        required = 1 if (
            noise_label == _FOREIGN_PROJECT_PYTEST_NOISE or _UNEXPECTED_LISTENER_END.search(signature)
        ) else threshold
        if len(timestamps) < required or not timestamps:
            continue
        item = {
            "signature": signature,
            "count": len(rows),
            "first": min(timestamps).isoformat(),
            "last": max(timestamps).isoformat(),
            "examples": list(dict.fromkeys(safe_example(row["message"]) for row in rows))[:2],
            "noise": noise_label,
        }
        (noise if item["noise"] else candidates).append(item)
    sort_key = lambda item: (-item["count"], item["signature"])
    return sorted(candidates, key=sort_key), sorted(noise, key=sort_key)


def post_fix_verdict(events: list[dict], signature: str, started_at: datetime, window_hours: int) -> dict:
    # Stored pre-canonicalization signatures still identify the same failure.
    signature = _canonicalize_connector_errors(signature)
    matches = [
        event for event in events
        if (event_signature := normalize_signature(event["message"])) == signature
        and _event_noise(event, event_signature) not in _POST_FIX_EVENT_NOISE
        and not _CODEX_QUOTA_REFUSAL.fullmatch(event_signature)
        and not _PROVIDER_CAPACITY_REFUSAL.fullmatch(event_signature)
        and not _MERGE_EXPECTED_HEAD_REFUSAL.fullmatch(event_signature)
        and not _TRACEBACK_CHAINING_LINE.fullmatch(event_signature)
        and (signature != _PYTEST_SIGNATURE or event.get("scope") == _ORCHESTRA_SCOPE)
        and (parsed := _parse_ts(event["ts"])) and parsed >= started_at
    ]
    now = datetime.now(timezone.utc)
    elapsed = max(0.0, (now - started_at).total_seconds() / 3600)
    complete = elapsed >= window_hours
    return {
        "count": len(matches),
        "complete": complete,
        "verdict": f"повторилась {len(matches)} раз" if matches else (
            f"не повторилась за окно {window_hours} ч" if complete else "не повторилась пока; окно наблюдения не завершено"
        ),
    }


def _state_path(db_path: Path) -> Path:
    return db_path.resolve().parent / "error_watch.json"


def _load_state(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"alerts": {}, "fixes": {}}


def _write_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix="error-watch-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(state, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def _existing_refs(signature: str) -> dict:
    if "_fire_sync" in signature:
        return {"tasks": ["V-636"], "commit": "9035836a"}
    root = Path(__file__).resolve().parent.parent / ".orchestra" / "tasks"
    if not signature:
        return {"tasks": []}
    refs = []
    for report in root.glob("*/report.md"):
        if report.parent.name == "V-647":
            continue
        try:
            content = report.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        normalized_report = " ".join(normalize_signature(line) for line in content.splitlines())
        position = normalized_report.lower().find(signature.lower())
        if position < 0:
            continue
        context = normalized_report[max(0, position - 600):position + len(signature) + 600]
        refs.extend(re.findall(r"\bV-\d+\b", context))
        refs.append(report.parent.name)
    return {"tasks": list(dict.fromkeys(refs))[:6]}


def _brief_output(signals: list[dict], verdicts: list[dict]) -> str:
    lines = ["ERROR-WATCH: new findings"]
    for item in signals[:3]:
        known = item.get("known", {})
        if "task" in known:
            refs = f"{known['task']} {known['commit']}"
        else:
            found = known.get("known", {})
            refs = ", ".join(found.get("tasks", []))
            if found.get("commit"):
                refs = f"{refs} {found['commit']}".strip()
            refs = refs or "нет найденной задачи/фикса"
        examples = " | ".join(item.get("examples", [])[:2])
        line = (
            f"{item['count']} раз; {item['first']} — {item['last']}; "
            f"сигнатура: {item['signature']}; примеры: {examples}; известно: {refs}"
        )
        lines.append(line[:550])
    for item in verdicts[:2]:
        lines.append(
            f"post-fix {item['task']} {item['commit']}: {item['verdict']}; "
            f"сигнатура: {item['signature'][:160]}"
        )
    return "\n".join(lines)[:2800]


def scan(args) -> int:
    now = datetime.now(timezone.utc)
    since = now - timedelta(hours=args.window_hours)
    db_events = collect_db_events(Path(args.db), since)
    events = db_events + collect_journal_events(since, _journal_session_scopes(db_events))
    deduped_events = deduplicate_events(events)
    candidates, noise = aggregate(deduped_events, now, threshold=args.threshold)
    state_path = _state_path(Path(args.db))
    state = _load_state(state_path) if not args.dry_run else {"alerts": {}, "fixes": {}}
    known_counts = _known_series_counts(deduped_events)
    known_state = state.setdefault("known_series", {})
    known_previous = {
        signature: known_state.get(signature, known["baseline"])
        for signature, known in _KNOWN_SERIES.items()
    }
    known_state.update(known_counts)
    active = {item["signature"] for item in candidates + noise}
    state["alerts"] = {
        canonical: value for key, value in state.get("alerts", {}).items()
        if (canonical := _canonicalize_connector_errors(key)) in active
    }
    canonical_fixes = {
        _canonicalize_connector_errors(key): fix for key, fix in state.get("fixes", {}).items()
    }
    signals = []
    for item in candidates:
        key = item["signature"]
        known = _KNOWN_SERIES.get(key)
        if known:
            state["alerts"].pop(key, None)
            if known_counts[key] <= known["baseline"] or known_counts[key] <= known_previous[key]:
                continue
            item["known"] = {"known": {"tasks": list(known["tasks"])}}
            signals.append(item)
            continue
        if key in state["alerts"]:
            continue
        refs = _existing_refs(key)
        fix = canonical_fixes.get(key)
        reference = fix if fix else ({"known": refs} if refs else {"known": {"tasks": []}})
        item["known"] = reference
        signals.append(item)
        state["alerts"][key] = {"first_alerted": now.isoformat(), "count": item["count"]}
    verdicts = []
    all_events = deduped_events
    for signature, fix in state.get("fixes", {}).items():
        started = _parse_ts(fix.get("started_at"))
        if started:
            verdict = post_fix_verdict(all_events, signature, started, int(fix.get("window_hours", args.window_hours)))
            recurring = verdict["count"] > 0 and not fix.get("recurrence_reported")
            complete = verdict["complete"] and not fix.get("completion_reported")
            if recurring or complete:
                verdicts.append({"signature": signature, **fix, **verdict})
                if recurring:
                    fix["recurrence_reported"] = True
                if complete:
                    fix["completion_reported"] = True
    output = {
        "signals": signals,
        "post_fix": verdicts,
        "noise_count": len(noise),
        "noise_events": sum(item["count"] for item in noise),
        "noise_by_class": {
            label: sum(item["count"] for item in noise if item["noise"] == label)
            for label in sorted({item["noise"] for item in noise})
        },
        "events": len(events),
        "events_by_source": {
            source: sum(event["source"] == source for event in events)
            for source in ("journalctl", "logs")
        },
    }
    if args.dry_run:
        print(json.dumps(output, ensure_ascii=False, separators=(",", ":")))
    elif signals or verdicts:
        visible = signals[:3]
        state["alerts"] = {
            key: value for key, value in state["alerts"].items()
            if key not in {item["signature"] for item in signals[3:]}
        }
        print(_brief_output(visible, verdicts))
    else:
        print("No new error-watch findings")
    if not args.dry_run:
        _write_state(state_path, state)
    return 0


def record_fix(args) -> int:
    signature = normalize_signature(args.signature)
    state_path = _state_path(Path(args.db))
    state = _load_state(state_path)
    state.setdefault("fixes", {})[signature] = {
        "task": args.task,
        "commit": args.commit,
        "started_at": args.started_at,
        "window_hours": args.window_hours,
    }
    _write_state(state_path, state)
    print(f"Зарегистрирован фикс {args.task} {args.commit}: {signature}")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    check = sub.add_parser("scan")
    check.add_argument("--db", default=str(DB_PATH))
    check.add_argument("--window-hours", type=int, default=DEFAULT_WINDOW_HOURS)
    check.add_argument("--threshold", type=int, default=DEFAULT_THRESHOLD)
    check.add_argument("--dry-run", action="store_true")
    check.set_defaults(func=scan)
    fix = sub.add_parser("record-fix")
    fix.add_argument("--db", default=str(DB_PATH))
    fix.add_argument("--signature", required=True)
    fix.add_argument("--task", required=True)
    fix.add_argument("--commit", required=True)
    fix.add_argument("--started-at", required=True)
    fix.add_argument("--window-hours", type=int, default=DEFAULT_WINDOW_HOURS)
    fix.set_defaults(func=record_fix)
    args = parser.parse_args(argv)
    if args.window_hours <= 0 or getattr(args, "threshold", DEFAULT_THRESHOLD) <= 0:
        parser.error("window-hours and threshold must be positive")
    if args.func is not scan:
        return args.func(args)
    try:
        return scan(args)
    except Exception as error:
        # The cron job only wakes the orchestrator on "ERROR-WATCH:"; a scan that died
        # (journalctl timeout, a full disk while writing state) used to stay silent.
        traceback.print_exc()
        reason = mask_secrets(f"{type(error).__name__}: {error}")[:500]
        print(f"ERROR-WATCH: scan failed, recurring errors were not checked: {reason}",
              file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
