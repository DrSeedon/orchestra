"""Recover a file receipt key from the personal Antigravity ACP step store."""

from __future__ import annotations

import os
import re
import sqlite3
import stat
from contextlib import closing
from datetime import datetime
from pathlib import Path

from app.acp_tools import canonical_orchestra_tool_name

_UUID = r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}"
_TOOL_USE_ID = re.compile(
    rf"acp:({_UUID}):[0-9a-f]{{32}}:(?:[1-9][0-9]{{0,9}}:)?(call_[A-Za-z0-9_-]{{1,128}})"
)
_NATIVE_TOOL = re.compile(r"mcp_orchestra_[0-9a-f]{4,16}_send_files?")
_SEND_FILE = "mcp__orchestra__send_file"
_SEND_FILES = "mcp__orchestra__send_files"
_TIMESTAMP = (
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"[+-](?:[01][0-9]|2[0-3]):[0-5][0-9]"
)
_STATE = r"(?:QUEUED|SUBMITTING|SENT|FAILED(?:_BEFORE_SUBMIT)?|UNKNOWN)"
_RECEIPT_PREAMBLE = rf"Created At: ({_TIMESTAMP})\nCompleted At: ({_TIMESTAMP})\n"
_RECEIPT_HELP = r"Terminal delivery failures wake the sender automatically; do not poll\. "
_RECEIPTS = {
    _SEND_FILE: re.compile(
        _RECEIPT_PREAMBLE + rf"File accepted; event_id=({_UUID}); state={_STATE}\. "
        + _RECEIPT_HELP + r"If the call outcome was ambiguous, repeat send_file with event_id=\3\."
    ),
    _SEND_FILES: re.compile(
        _RECEIPT_PREAMBLE + rf"Files accepted; event_id=({_UUID}); state={_STATE}; [1-9][0-9]* files\. "
        + _RECEIPT_HELP + r"If the call outcome was ambiguous, repeat send_files with event_id=\3\."
    ),
}

_MAX_STEPS = 1024
_MAX_METADATA_BYTES = 64 * 1024
_MAX_PAYLOAD_BYTES = 64 * 1024

# LIMIT applies before any candidate filtering. SQLite loads step_payload only
# for the single exact match, which keeps historical display content out of the scan.
_CANDIDATES = """
    WITH recent AS MATERIALIZED (
        SELECT idx, CASE WHEN step_type=132 AND status=3 AND step_format=0 THEN
            CASE WHEN typeof(metadata)='blob' AND length(metadata) BETWEEN 1 AND ?
                 THEN instr(metadata, ?) ELSE -1 END
            ELSE 0 END AS hit
        FROM steps ORDER BY idx DESC LIMIT ?
    )
    SELECT recent.idx, CASE WHEN hit>0 THEN steps.metadata END
    FROM recent JOIN steps USING(idx) WHERE hit<>0
"""


def _trusted_directory(path: Path) -> bool:
    for directory in (*reversed(path.parents), path):
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid not in (0, os.geteuid()):
            return False
        if info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX:
            return False
    return True


def _private_file(info: os.stat_result) -> bool:
    return (stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
            and info.st_nlink == 1 and not info.st_mode & 0o022)


def _closed_wal_stamp(path: Path) -> tuple[int, ...] | None:
    """Validate the database and identify a WAL file with no active sidecars."""
    if not _trusted_directory(path.parent) or not _private_file(path.lstat()):
        raise ValueError("unsafe native database path")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb", buffering=0) as source:
        info = os.fstat(source.fileno())
        if not _private_file(info):
            raise ValueError("unsafe native database file")
        header = source.read(20)
    if not header.startswith(b"SQLite format 3\x00"):
        raise ValueError("invalid native database header")
    wal = header[18:20] == b"\x02\x02"
    if not wal and header[18:20] != b"\x01\x01":
        raise ValueError("unsupported native database journal mode")
    sidecar_count = 0
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = path.with_name(path.name + suffix)
        try:
            sidecar_info = sidecar.lstat()
        except FileNotFoundError:
            continue
        if not wal or suffix == "-journal" or not _private_file(sidecar_info):
            raise ValueError("unsafe native database sidecar")
        sidecar_count += 1
    if sidecar_count == 1:
        raise ValueError("incomplete native WAL sidecars")
    if wal and sidecar_count == 0:
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns
    return None


def _message(data: bytes, *required: int) -> dict[int, bytes]:
    """Select unique length-delimited fields at one protobuf message level."""
    offset = 0

    def varint() -> int:
        nonlocal offset
        value = 0
        for shift in range(0, 70, 7):
            if offset == len(data):
                break
            byte = data[offset]
            offset += 1
            if shift == 63 and byte > 1:
                break
            value |= (byte & 127) << shift
            if byte < 128:
                return value
        raise ValueError("invalid native step varint")

    fields = {}
    while offset < len(data):
        field, wire = divmod(varint(), 8)
        if not 0 < field < 2**29:
            raise ValueError("invalid native step field")
        selected = field in required
        if selected and (wire != 2 or field in fields):
            raise ValueError("ambiguous native step field")
        if wire == 0:
            varint()
            continue
        if wire not in (1, 2, 5):
            raise ValueError("unsupported native step field")
        size = varint() if wire == 2 else (8 if wire == 1 else 4)
        end = offset + size
        if end > len(data):
            raise ValueError("truncated native step field")
        if selected:
            fields[field] = data[offset:end]
        offset = end
    return fields


def _event_id(c: sqlite3.Connection, tool_id: bytes, tool: str) -> str | None:
    match = None
    for idx, metadata in c.execute(_CANDIDATES, (_MAX_METADATA_BYTES, tool_id, _MAX_STEPS)):
        if metadata is None:
            return None
        if _message(_message(metadata, 4)[4], 1)[1] != tool_id:
            continue
        if match is not None:
            return None
        match = idx, metadata
    if match is None:
        return None
    idx, metadata = match
    (payload,) = c.execute(
        "SELECT CASE WHEN typeof(step_payload)='blob' AND length(step_payload)<=? "
        "THEN step_payload END FROM steps WHERE idx=?",
        (_MAX_PAYLOAD_BYTES, idx),
    ).fetchone()
    if payload is None:
        return None
    step = _message(payload, 5, 140)
    if step[5] != metadata:
        return None
    native = _message(_message(step[5], 4)[4], 1, 2)
    label = native[2].decode("ascii")
    if native[1] != tool_id or not _NATIVE_TOOL.fullmatch(label):
        return None
    if canonical_orchestra_tool_name(label) != tool:
        return None
    result = _message(_message(step[140], 2)[2], 1)[1].decode("ascii")
    receipt = _RECEIPTS[tool].fullmatch(result)
    if receipt is None:
        return None
    for timestamp in receipt.group(1, 2):
        datetime.fromisoformat(timestamp)
    return receipt[3]


def lookup(c: sqlite3.Connection, dest: tuple[str, int, int], log: dict) -> str | None:
    """Return only the event UUID for an empty, successful persisted ACP result.

    Call outside an Orchestra transaction. The caller verifies the event against
    the durable file outbox for its source session and Telegram destination.
    """
    session_id, _, _ = dest
    if (c.in_transaction or not session_id or log.get("session_id") != session_id
            or log.get("type") != "tool_result" or log.get("content") != ""
            or log.get("tool_is_error") != 0):
        return None
    name = log.get("tool_name")
    if not isinstance(name, str) or len(name) > 128:
        return None
    tool = canonical_orchestra_tool_name(name.removeprefix("default_api:"))
    if tool not in _RECEIPTS:
        return None
    use_id = log.get("tool_use_id")
    identity = _TOOL_USE_ID.fullmatch(use_id) if isinstance(use_id, str) else None
    if identity is None:
        return None
    native_id, tool_id = identity.groups()
    from app.backend_antigravity import ANTIGRAVITY_AUTH_HOME
    from app.native_requests import profile_key

    home = Path(ANTIGRAVITY_AUTH_HOME)
    try:
        if not home.is_absolute() or ".." in home.parts or not _trusted_directory(home):
            return None
        bindings = c.execute(
            "SELECT owner_id FROM acp_session_bindings WHERE profile_key=? AND native_id=? LIMIT 2",
            (profile_key(home), native_id),
        ).fetchall()
        if len(bindings) != 1 or bindings[0][0] != session_id:
            return None
        path = home / ".gemini" / "antigravity-acp" / "conversations" / f"{native_id}.db"
        closed_wal = _closed_wal_stamp(path)
        uri = path.as_uri() + "?mode=ro"
        # A cleanly closed WAL database has no sidecars. Read the checkpointed
        # file without creating them, and discard the result if a writer raced.
        if closed_wal is not None:
            uri += "&immutable=1"
        with closing(sqlite3.connect(uri, uri=True, timeout=0.1)) as native:
            native.execute("PRAGMA query_only=ON")
            native.execute("PRAGMA trusted_schema=OFF")
            native.set_progress_handler(lambda: 1, 100_000)
            native.execute("BEGIN")
            table = native.execute("PRAGMA table_list('steps')").fetchone()
            if table is None or table[:3] != ("main", "steps", "table"):
                return None
            event_id = _event_id(native, tool_id.encode("ascii"), tool)
        if closed_wal is not None and _closed_wal_stamp(path) != closed_wal:
            return None
        return event_id
    except (OSError, sqlite3.Error, KeyError, ValueError):
        return None
