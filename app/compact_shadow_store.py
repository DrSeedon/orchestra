"""Private, bounded observations from agentic compact shadow runs."""

import fcntl
import json
import math
import os
import re
import stat
import time
from contextlib import contextmanager, suppress
from pathlib import Path
from statistics import median
from uuid import uuid4

from app.publication_secrets import archive_safe_text
from app.runtime_history import sanitize_sensitive_text
from app.secret_mask import mask_secrets

DEFAULT_HOURS = 72
_RETENTION_HOURS = 7 * 24
_MAX_RECORDS = 256
_MAX_RECORD_BYTES = 512 * 1024
_MAX_SUMMARY_BYTES = 128 * 1024
_MAX_INPUT_BYTES = 4 * 1024 * 1024
_MAX_FILES = 256
_MAX_PROHIBITIONS = 1024
_MAX_DIRECTORY_ENTRIES = 4096
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_RECORD_NAME = re.compile(r"([0-9]{19})-[0-9a-f]{32}\.json")
_PENDING_NAME = re.compile(r"\.pending-[0-9a-f]{32}")
_CHUNK = re.compile(r"chunk_\d{3,}\.md")
_TAIL = re.compile(r"\[secret len=\d+(?: tail=[^\r\n]{4})?\]")
_LONG_TOKEN = re.compile(r"[A-Za-z0-9_-]{129,}")
_URL_USERINFO = re.compile(r"(\b[a-z][a-z0-9+.-]{0,31}://)[^\s/@]+@", re.I)
_ERRORS = frozenset({"timeout", "unavailable", "rejected", "invalid_response", "cancelled", "failed"})

_WARNING_FIELDS = (
    "task_ids", "prohibitions", "codes", "file_paths",
    "status_transitions", "missing_last_status", "conflicting_last_status",
)
_TASK_ID = re.compile(r"(?<![\w-])V-[0-9]+(?![\w-])")
_PATH = re.compile(
    r"(?<![\w:/.])(?:~|\.{1,2})?/(?:[\w.@+-]+/)*[\w.@+-]+"
    r"|(?<![\w./-])[\w.-]+(?:/[\w.@+-]+)+"
)
_URL = re.compile(r"\b[a-z][a-z0-9+.-]{0,31}://[^\s<>\"')\]]+", re.I)
_CODE = re.compile(
    r"\b(?:[A-Z][A-Z0-9]{0,31}(?:_[A-Z0-9]{1,32}){1,7}|0x[0-9a-fA-F]{1,16}"
    r"|(?=[a-f0-9]{0,63}[a-f])(?=[a-f0-9]{0,63}[0-9])[a-f0-9]{7,64})\b"
    r"|(?i:\b(?:HTTP(?:/[12](?:\.\d)?)?|exit(?: code)?|status code)[ \t:=]+\d{1,3}\b)"
)
_BAN = re.compile(
    r"нельзя|не делай|запрещ|никогда|только|\b(?:never|must not|do not|don['’]t|only|prohibited)\b",
    re.I,
)
_CANDIDATE_ROWS = re.compile(r"[0-9]+\.\.#[0-9]+ ×[0-9]+\)")
_USER_LABEL = r"USER(?: \[[^\]\n]+\])?"
_CANDIDATE_BAN = re.compile(rf"^- \[#([0-9]{{1,19}}) {_USER_LABEL}\] (.+)$")
_USER_ROW = re.compile(r"^## \[#([0-9]{1,19}) [^\]\n]+\]$", re.M)
_CHUNK_ROW = re.compile(
    rf"^\[#([0-9]{{1,19}}) [^\]\n]+\] (?P<label>{_USER_LABEL}|ASSISTANT|TOOL_CALL [^:\n]*"
    r"|TOOL_RESULT(?: \(error\))?):[ \t]*\n?",
    re.M,
)
_STATUS = (
    r"backlog|new|in[ _-]progress|wip|waiting|blocked|stopped|done|completed|cancell?ed|paid|failed"
)
_STATUS_CLAUSE = re.compile(
    rf"[ \t]*(?:(?:[-+•]|[0-9]+[.)]|#{{1,6}})[ \t]+)?"
    rf"(?:(?:(?i:task)[ \t]+)?#?(?P<first>{_TASK_ID.pattern})[ \t:—–-]+"
    rf"(?:(?i:status)[ \t]*[:=][ \t]*|(?i:status|is)[ \t]+)?(?P<old>(?i:{_STATUS}))"
    rf"(?:[ \t]*(?:→|->|(?i:\bto\b))[ \t]*(?P<new>(?i:{_STATUS})))?"
    rf"|(?:(?i:status|outcome):[ \t]*)?(?P<before>(?i:{_STATUS}))[ \t:—-]+"
    rf"#?(?P<last>{_TASK_ID.pattern}))[.!]?[ \t]*"
)
_STATUS_ALIASES = {"wip": "in_progress", "completed": "done", "canceled": "cancelled"}
_MARKUP = str.maketrans("", "", "*`")


def _normalized(text: str) -> str:
    return " ".join(text.casefold().replace("’", "'").split())


def _redact(text: str) -> str:
    text = _URL_USERINFO.sub(r"\1[redacted]@", text)
    # Omit opaque runs before the shared named-secret regex examines them.
    # A long run of dashes, in particular, can look like thousands of starts.
    text = sanitize_sensitive_text(_LONG_TOKEN.sub("[redacted]", text))
    return archive_safe_text(_TAIL.sub("[redacted]", mask_secrets(text)), [])


def _paths(text: str) -> set[str]:
    paths = (match.rstrip(".,;:") for match in _PATH.findall(_URL.sub(" ", text)))
    return {path for path in paths if path.startswith(("/", "~/", "./", "../")) or "." in path.rsplit("/", 1)[-1]}


def _status(value: str) -> str:
    value = value.lower().replace(" ", "_").replace("-", "_")
    return _STATUS_ALIASES.get(value, value)


def _statuses(text: str) -> tuple[set[tuple[str, str, str]], dict[str, str]]:
    changes = set()
    latest = {}
    for line in text.splitlines():
        for clause in re.split(r"(?<=\.)[ \t]+", line.translate(_MARKUP)):
            # A complete assertion ties the status to one task and excludes
            # negations, questions, instructions and ambiguous lists. Stop
            # at prose so a fragment after an abbreviation cannot be scored.
            if not (match := _STATUS_CLAUSE.fullmatch(clause)):
                break
            task = match["first"] or match["last"]
            latest[task] = _status(match["new"] or match["old"] or match["before"])
            if match["new"]:
                changes.add((task, _status(match["old"]), latest[task]))
    return changes, latest


def _rows(text: str, pattern: re.Pattern):
    headers = list(pattern.finditer(text))
    for index, row in enumerate(headers):
        end = headers[index + 1].start() if index + 1 < len(headers) else len(text)
        yield row, text[row.end():end]


def _evidence(files: dict[str, str]) -> tuple[str, str, set[str]]:
    if len(files) > _MAX_FILES:
        raise ValueError("too many shadow inputs")
    remaining = _MAX_INPUT_BYTES
    speech, fallback, candidates, tool_results, bans = {}, {}, [], [], set()
    for name in sorted(files):
        if name not in ("USER_MESSAGES.md", "EXTRACTED_CANDIDATES.md") and not _CHUNK.fullmatch(name):
            continue
        text = files[name]
        if len(text) > remaining:
            raise ValueError("shadow inputs exceed size limit")
        remaining -= len(text.encode("utf-8"))
        if remaining < 0:
            raise ValueError("shadow inputs exceed size limit")
        if name == "USER_MESSAGES.md":
            for row, body in _rows(text, _USER_ROW):
                speech[int(row[1])] = (True, body)
        elif _CHUNK.fullmatch(name):
            for row, body in _rows(text, _CHUNK_ROW):
                label = row["label"]
                if label.startswith("TOOL_RESULT"):
                    tool_results.append(body)
                elif not label.startswith("TOOL_CALL"):
                    speech.setdefault(int(row[1]), (label.startswith("USER"), body))

    for line in files.get("EXTRACTED_CANDIDATES.md", "").splitlines():
        if not line.startswith("- "):
            continue
        item, separator, refs = line[2:].rpartition("  (#")
        if separator and _CANDIDATE_ROWS.fullmatch(refs):
            candidates.append(item)
        elif match := _CANDIDATE_BAN.fullmatch(line):
            fallback.setdefault(int(match[1]), []).append(match[2])
            if _BAN.search(match[2]):
                bans.add(_normalized(match[2]))
    for row_id, lines in fallback.items():
        speech.setdefault(row_id, (True, "\n".join(lines)))
    ordered = []
    for _, (user, body) in sorted(speech.items()):
        if user:
            bans.update(_normalized(line) for line in body.splitlines() if _BAN.search(line))
        ordered.append(body)
    if len(bans) > _MAX_PROHIBITIONS:
        raise ValueError("too many shadow prohibitions")
    return "\n".join(ordered), "\n".join(candidates + tool_results), bans


def _expected(files: dict[str, str]) -> dict:
    speech, other, bans = _evidence(files)
    text = speech + "\n" + other
    transitions, latest = _statuses(speech)
    return {
        "task_ids": set(_TASK_ID.findall(text)),
        "prohibitions": bans,
        "codes": {_normalized(code) for code in _CODE.findall(text)},
        "file_paths": _paths(text),
        "status_transitions": transitions,
        "last_statuses": latest,
    }


def _warnings(
    expected: dict, summary: str, statuses: tuple[set[tuple[str, str, str]], dict[str, str]],
) -> dict[str, int]:
    normalized = _normalized(summary)
    transitions, latest = statuses
    expected_statuses = expected["last_statuses"]
    return {
        "task_ids": len(expected["task_ids"] - set(_TASK_ID.findall(summary))),
        "prohibitions": sum(ban not in normalized for ban in expected["prohibitions"]),
        "codes": len(expected["codes"] - {_normalized(code) for code in _CODE.findall(summary)}),
        "file_paths": len(expected["file_paths"] - _paths(summary)),
        "status_transitions": len(expected["status_transitions"] - transitions),
        "missing_last_status": len(expected_statuses.keys() - latest.keys()),
        "conflicting_last_status": sum(
            latest[task] != expected_statuses[task] for task in expected_statuses.keys() & latest.keys()
        ),
    }


def _fact_totals(denominator: int = 0, score: int = 0, false_facts: int = 0) -> dict:
    return {
        "denominator": denominator, "sum": score,
        "mean": score / denominator if denominator else None, "false_facts": false_facts,
    }


def _status_facts(reference: dict[str, str], latest: dict[str, str]) -> dict:
    correct = false_facts = 0
    for task in reference.keys() & latest.keys():
        if latest[task] == reference[task]:
            correct += 1
        else:
            false_facts += 1
    return _fact_totals(len(reference), correct - false_facts, false_facts)


def _fact_pair(value: object) -> dict | None:
    if not isinstance(value, dict) or value.keys() != {"prod", "shadow"}:
        return None
    for facts in value.values():
        if not isinstance(facts, dict):
            return None
        denominator, score, false_facts = (facts.get(key) for key in ("denominator", "sum", "false_facts"))
        if not all(type(count) is int for count in (denominator, score, false_facts)):
            return None
        # A match adds one, a contradiction subtracts one, an omission adds zero.
        if not (0 <= denominator <= _MAX_INPUT_BYTES and 0 <= false_facts
                and 0 <= score + false_facts <= denominator - false_facts):
            return None
    return value if value["prod"]["denominator"] == value["shadow"]["denominator"] else None


def _private(st: os.stat_result, mode: int) -> bool:
    return st.st_uid == os.geteuid() and stat.S_IMODE(st.st_mode) == mode


@contextmanager
def _directory(*, create: bool = False):
    from app import db

    # Walk with directory descriptors so neither the store nor an ancestor can
    # redirect a read, write or rotation through a symlink.
    root = Path(db.DB_PATH).absolute().parent
    descriptor = os.open(root.anchor, _DIR_FLAGS)
    try:
        for component in root.parts[1:]:
            if component == "..":
                raise ValueError("invalid shadow store path")
            child = os.open(component, _DIR_FLAGS, dir_fd=descriptor)
            previous, descriptor = descriptor, child
            os.close(previous)
        if create:
            with suppress(FileExistsError):
                os.mkdir("compact_shadow", 0o700, dir_fd=descriptor)
        child = os.open("compact_shadow", _DIR_FLAGS, dir_fd=descriptor)
        previous, descriptor = descriptor, child
        os.close(previous)
        if not _private(os.fstat(descriptor), 0o700):
            raise ValueError("unsafe shadow store directory")
        yield descriptor
    finally:
        os.close(descriptor)


def _names(directory: int) -> tuple[list[str], list[str]]:
    records, pending = [], []
    with os.scandir(directory) as entries:
        for index, entry in enumerate(entries):
            if index >= _MAX_DIRECTORY_ENTRIES:
                raise ValueError("shadow store directory exceeds entry limit")
            if _RECORD_NAME.fullmatch(entry.name):
                records.append(entry.name)
            elif _PENDING_NAME.fullmatch(entry.name):
                pending.append(entry.name)
    return sorted(records, reverse=True), pending


def _safe_file(st: os.stat_result) -> bool:
    return stat.S_ISREG(st.st_mode) and _private(st, 0o600) and st.st_nlink == 1


def _rotate(directory: int, now: float) -> None:
    records, pending = _names(directory)
    cutoff = (now - _RETENTION_HOURS * 3600) * 1_000_000_000
    keep = 0
    for name in pending:
        with suppress(FileNotFoundError):
            if _safe_file(os.stat(name, dir_fd=directory, follow_symlinks=False)):
                os.unlink(name, dir_fd=directory)
    for name in records:
        with suppress(FileNotFoundError):
            if not _safe_file(os.stat(name, dir_fd=directory, follow_symlinks=False)):
                continue
            if int(name[:19]) < cutoff or keep >= _MAX_RECORDS - 1:
                os.unlink(name, dir_fd=directory)
            else:
                keep += 1


def _write(directory: int, name: str, payload: bytes) -> None:
    pending = f".pending-{uuid4().hex}"
    descriptor = os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                         0o600, dir_fd=directory)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(pending, name, src_dir_fd=directory, dst_dir_fd=directory)
        os.fsync(directory)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(pending, dir_fd=directory)


def _score(value: object) -> dict | None:
    if type(value) is not dict or value.keys() != {"prod", "shadow"}:
        return None
    if not all(type(score) is int and 0 <= score <= 100 for score in value.values()):
        return None
    return {"prod": value["prod"], "shadow": value["shadow"]}


def _duration(value: object) -> bool:
    return type(value) in (float, int) and 0 <= value <= 1_000_000_000


def _checked_text(value: str, max_bytes: int) -> str:
    if not isinstance(value, str) or len(value) > max_bytes or len(value.encode("utf-8")) > max_bytes:
        raise ValueError("invalid or oversized shadow text")
    return _redact(value)


def record(
    *, session_id: str, scope: str, repo_path: str, prod_model: str,
    prod_duration_s: float, prod_summary: str, shadow_duration_s: float,
    shadow_summary: str | None, shadow_error: str | None, files: dict[str, str],
    astra: dict | None = None,
) -> None:
    """Save a comparison. Call from the best-effort shadow job, off the event loop."""
    if not _duration(prod_duration_s) or not _duration(shadow_duration_s):
        raise ValueError("invalid shadow measurement")
    prod = _checked_text(prod_summary, _MAX_SUMMARY_BYTES)
    shadow = _checked_text(shadow_summary, _MAX_SUMMARY_BYTES) if shadow_summary is not None else None
    safe_error = shadow_error if isinstance(shadow_error, str) and shadow_error in _ERRORS else "failed"
    ok = bool(shadow and shadow.strip()) and shadow_error is None
    expected = _expected(files)
    prod_statuses = _statuses(prod)
    shadow_statuses = _statuses(shadow) if ok else None
    stamp = time.time_ns()
    result = {
        "ts": stamp / 1_000_000_000,
        "session_id": _checked_text(session_id, 1024),
        "scope": _checked_text(scope, 4096),
        "prod_model": _checked_text(prod_model, 1024),
        "prod_duration_s": prod_duration_s,
        "prod_chars": len(prod_summary),
        "shadow_duration_s": shadow_duration_s,
        "shadow_chars": len(shadow_summary) if ok else 0,
        "shadow_ok": ok,
        "shadow_error": None if ok else safe_error,
        "checker_warnings_prod": _warnings(expected, prod, prod_statuses),
        "checker_warnings_shadow": _warnings(expected, shadow, shadow_statuses) if ok else None,
        "status_facts": {
            "prod": _status_facts(expected["last_statuses"], prod_statuses[1]),
            "shadow": _status_facts(expected["last_statuses"], shadow_statuses[1]),
        } if ok else None,
        "prod_summary": prod,
        "shadow_summary": shadow if ok else None,
    }
    # Scope is enough for comparison. The caller's repository path stays transient.
    if ok and (scores := _score(astra)) is not None:
        result["astra"] = scores
    payload = json.dumps(result, ensure_ascii=False, allow_nan=False).encode("utf-8")
    if len(payload) > _MAX_RECORD_BYTES:
        raise ValueError("shadow record exceeds size limit")
    with _directory(create=True) as directory:
        # Contention drops this observation instead of blocking another job.
        fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _rotate(directory, result["ts"])
        _write(directory, f"{stamp:019d}-{uuid4().hex}.json", payload)


def _counts(value: object) -> bool:
    return (
        isinstance(value, dict) and value.keys() == set(_WARNING_FIELDS)
        and all(type(count) is int and 0 <= count <= _MAX_INPUT_BYTES for count in value.values())
    )


def _read(directory: int, name: str) -> dict | None:
    try:
        st = os.stat(name, dir_fd=directory, follow_symlinks=False)
        if not _safe_file(st) or st.st_size > _MAX_RECORD_BYTES:
            return None
        descriptor = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
        with os.fdopen(descriptor, "rb") as stream:
            st = os.fstat(stream.fileno())
            if not _safe_file(st) or st.st_size > _MAX_RECORD_BYTES:
                return None
            raw = stream.read(_MAX_RECORD_BYTES + 1)
        if len(raw) > _MAX_RECORD_BYTES:
            return None
        row = json.loads(raw)
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(row, dict):
        return None
    if row.get("ts") != int(name[:19]) / 1_000_000_000:
        return None
    if not all(isinstance(row.get(key), str) for key in ("session_id", "scope", "prod_model", "prod_summary")):
        return None
    if not all(type(row.get(key)) is int and 0 <= row[key] <= _MAX_SUMMARY_BYTES
               for key in ("prod_chars", "shadow_chars")):
        return None
    if not _duration(row.get("prod_duration_s")) or not _duration(row.get("shadow_duration_s")):
        return None
    if not _counts(row.get("checker_warnings_prod")) or type(row.get("shadow_ok")) is not bool:
        return None
    if row["shadow_ok"]:
        if row.get("shadow_error") is not None or not _counts(row.get("checker_warnings_shadow")):
            return None
        if not isinstance(row.get("shadow_summary"), str) or not row["shadow_summary"].strip():
            return None
    elif not isinstance(row.get("shadow_error"), str) or row["shadow_error"] not in _ERRORS:
        return None
    return row


def _recent(hours: float):
    now = time.time()
    cutoff = now - hours * 3600
    try:
        with _directory() as directory:
            records, _ = _names(directory)
            for name in records[:_MAX_RECORDS]:
                if cutoff <= int(name[:19]) / 1_000_000_000 <= now:
                    yield _read(directory, name)
    except FileNotFoundError:
        return


def report(*, hours: float = DEFAULT_HOURS) -> dict:
    """Return local aggregates without exposing any record text or identifiers."""
    if type(hours) not in (int, float) or not 0 < hours < math.inf:
        raise ValueError("hours must be finite and positive")
    hours = min(hours, _RETENTION_HOURS)
    result = {
        "hours": hours,
        "records": 0,
        "unreadable_records": 0,
        "prod_mean_duration_s": None,
        "shadow_mean_duration_s": None,
        "shadow_successes": 0,
        "shadow_success_rate": None,
        "shadow_errors": {},
        "checker_warnings_prod": dict.fromkeys(_WARNING_FIELDS, 0),
        "checker_warnings_shadow": dict.fromkeys(_WARNING_FIELDS, 0),
        "successful_pairs": {
            "count": 0, "prod_median_duration_s": None, "shadow_median_duration_s": None,
            "checker_warnings_prod": dict.fromkeys(_WARNING_FIELDS, 0),
            "checker_warnings_shadow": dict.fromkeys(_WARNING_FIELDS, 0),
            "status_facts": {"prod": _fact_totals(), "shadow": _fact_totals()},
        },
        "astra": {
            "pairs": 0, "eligible": 0, "coverage": None,
            "prod_wins": 0, "shadow_wins": 0, "ties": 0,
            "prod_mean": None, "shadow_mean": None,
        },
    }
    prod_total = shadow_total = 0.0
    paired_prod, paired_shadow = [], []
    astra_prod = astra_shadow = 0
    astra = result["astra"]
    pairs = result["successful_pairs"]
    for row in _recent(hours):
        if row is None:
            result["unreadable_records"] += 1
            continue
        result["records"] += 1
        prod_total += row["prod_duration_s"]
        shadow_total += row["shadow_duration_s"]
        for field in _WARNING_FIELDS:
            result["checker_warnings_prod"][field] += row["checker_warnings_prod"][field]
        if not row["shadow_ok"]:
            error = row["shadow_error"]
            result["shadow_errors"][error] = result["shadow_errors"].get(error, 0) + 1
            continue
        result["shadow_successes"] += 1
        paired_prod.append(row["prod_duration_s"])
        paired_shadow.append(row["shadow_duration_s"])
        for field in _WARNING_FIELDS:
            result["checker_warnings_shadow"][field] += row["checker_warnings_shadow"][field]
            pairs["checker_warnings_prod"][field] += row["checker_warnings_prod"][field]
            pairs["checker_warnings_shadow"][field] += row["checker_warnings_shadow"][field]
        if (facts := _fact_pair(row.get("status_facts"))) is not None:
            for side, totals in pairs["status_facts"].items():
                for field in ("denominator", "sum", "false_facts"):
                    totals[field] += facts[side][field]
        if (scores := _score(row.get("astra"))) is not None:
            astra["pairs"] += 1
            astra_prod += scores["prod"]
            astra_shadow += scores["shadow"]
            if scores["prod"] == scores["shadow"]:
                astra["ties"] += 1
            else:
                winner = max(scores, key=scores.get)
                astra[f"{winner}_wins"] += 1
    if count := result["records"]:
        result["prod_mean_duration_s"] = prod_total / count
        result["shadow_mean_duration_s"] = shadow_total / count
        result["shadow_success_rate"] = result["shadow_successes"] / count
    pairs["count"] = astra["eligible"] = result["shadow_successes"]
    if pairs["count"]:
        pairs["prod_median_duration_s"] = median(paired_prod)
        pairs["shadow_median_duration_s"] = median(paired_shadow)
    for totals in pairs["status_facts"].values():
        if denominator := totals["denominator"]:
            totals["mean"] = totals["sum"] / denominator
    if astra["eligible"]:
        astra["coverage"] = astra["pairs"] / astra["eligible"]
    if astra["pairs"]:
        astra["prod_mean"] = astra_prod / astra["pairs"]
        astra["shadow_mean"] = astra_shadow / astra["pairs"]
    return result
