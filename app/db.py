"""SQLite storage for sessions and logs."""

from app.task_refs import task_ref as public_task_ref

import asyncio
import heapq
import json
import logging
import math
from os import environ
import random
import re
import sqlite3
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar, copy_context
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

logger = logging.getLogger("db")


class OwnedConnection(sqlite3.Connection):
    """The creating scope commits/rolls back and closes; borrowers use nullcontext."""

    def __exit__(self, *args):
        try:
            return super().__exit__(*args)
        finally:
            self.close()


_REPO_ROOT = Path(__file__).parent.parent
_DEFAULT_DB_PATH = _REPO_ROOT / "data" / "orchestra.db"


def _db_path_from_env() -> Path:
    """Файл SQLite этого процесса.

    ORCHESTRA_DB_PATH подменяет data/orchestra.db: тесты и параллельные worktree
    получают собственный файл и не ждут чужой блокировки SQLite. Относительное
    значение считается от корня репозитория, а не от текущего каталога процесса;
    абсолютное pathlib при соединении оставляет как есть.
    """
    configured = environ.get("ORCHESTRA_DB_PATH", "").strip()
    return _REPO_ROOT / configured if configured else _DEFAULT_DB_PATH


DB_PATH = _db_path_from_env()
SQLITE_BUSY_TIMEOUT_MS = 30000
# ~64 MiB safety cap at 4 KiB page size: hot commits skip 4 MiB inline checkpoints
# while periodic PASSIVE checkpointing handles steady-state WAL flushing and
# standalone/CLI/test connections remain bounded.
SQLITE_WAL_AUTOCHECKPOINT_PAGES = 16384
_worker_busy_ms = ContextVar("worker_busy_ms", default=None)
_journal_retry_owned = ContextVar("journal_retry_owned", default=False)


def is_sqlite_lock_error(exc: BaseException) -> bool:
    """Return True if exc is a transient SQLite lock/busy OperationalError."""
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


def _conn(path: Path | None = None) -> sqlite3.Connection:
    """Open an owned connection, closed by its context or explicitly by its caller."""
    path = DB_PATH if path is None else Path(path)
    path.parent.mkdir(exist_ok=True)
    busy_ms = _worker_busy_ms.get() or SQLITE_BUSY_TIMEOUT_MS
    conn = sqlite3.connect(
        str(path),
        timeout=busy_ms / 1000.0,
        factory=OwnedConnection,
    )
    try:
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout={busy_ms}")
        # WAL persists in the file. Check the actual database on each open so
        # new or replaced files are initialized without caching path identity.
        if conn.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
            conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute(f"PRAGMA wal_autocheckpoint={SQLITE_WAL_AUTOCHECKPOINT_PAGES}")
        conn.execute("PRAGMA foreign_keys=ON")
    except BaseException:
        conn.close()
        raise
    return conn


def wal_checkpoint_passive(path: Path | None = None) -> tuple[int, int, int]:
    """Run a non-blocking PASSIVE WAL checkpoint and return (busy, log_frames, checkpointed_frames)."""
    with _conn(path) as connection:
        row = connection.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
        if row is None:
            return (0, 0, 0)
        return (int(row[0]), int(row[1]), int(row[2]))


@contextmanager
def no_busy_wait():
    """For an immediate, non-yielding claim. On contention use run_session_db."""
    token = _worker_busy_ms.set(1)
    try:
        yield
    finally:
        _worker_busy_ms.reset(token)


async def run_session_db(operation, /, *args, **kwargs):
    """Use the existing session pool, including for restart and delivery receipts."""
    from app.session import _db_executor

    return await run_write(operation, *args, _executor=_db_executor(), **kwargs)


async def run_write(operation, /, *args, _executor=None, _on_retry=None, _journal=False, **kwargs):
    """Run one self-contained transaction; never retry a transport or a partial commit."""
    def attempt():
        # Each attempt runs in a fresh worker context. Keep retry ownership
        # out of the log metadata and local to this journal operation.
        _worker_busy_ms.set(75)
        _journal_retry_owned.set(_journal)
        return operation(*args, **kwargs)

    deadline = time.monotonic() + SQLITE_BUSY_TIMEOUT_MS / 1000
    delay = 0.05
    while True:
        try:
            if _executor is None:
                return await asyncio.to_thread(attempt)
            return await asyncio.get_running_loop().run_in_executor(_executor, copy_context().run, attempt)
        except sqlite3.OperationalError as error:
            if not is_sqlite_lock_error(error) or time.monotonic() >= deadline:
                raise
            if _on_retry is not None:
                _on_retry()
                _on_retry = None
            await asyncio.sleep(delay + random.uniform(0, 0.05))
            delay = min(1.0, delay * 2)


def _run_sqlite_write_with_lock_retry(
    op,
    *,
    attempts: int = 4,
    base_delay_s: float = 0.15,
):
    """Retry a short atomic SQLite write on transient database-is-locked errors."""
    for attempt in range(attempts):
        try:
            return op()
        except sqlite3.OperationalError as exc:
            if not is_sqlite_lock_error(exc) or attempt + 1 >= attempts:
                raise
            delay = min(base_delay_s * (2 ** attempt) + random.uniform(0.0, 0.05), 1.5)
            logger.warning(
                "SQLite write hit lock/busy (%s); retrying %d/%d in %.2fs",
                exc, attempt + 1, attempts - 1, delay,
            )
            time.sleep(delay)


SCHEMA_VERSION = 3

_USAGE_ANALYTICS_INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_logs_day ON logs(date(ts))",
    "CREATE INDEX IF NOT EXISTS idx_turn_usage_day "
    "ON turn_usage(date(ts))",
    "CREATE INDEX IF NOT EXISTS idx_logs_turn_end_day "
    "ON logs(date(ts), session_id, ts) "
    "WHERE type='status' AND content LIKE '%turn ended%'",
    "CREATE INDEX IF NOT EXISTS idx_logs_last_turn "
    "ON logs(session_id, ts) "
    "WHERE type='status' AND content LIKE 'turn ended%'",
    "CREATE INDEX IF NOT EXISTS idx_subagents_started_day "
    "ON subagents(date(started_at))",
    "CREATE INDEX IF NOT EXISTS idx_tool_errors_day "
    "ON tool_errors(date(ts))",
    "CREATE INDEX IF NOT EXISTS idx_voice_costs_day "
    "ON voice_costs(date(ts))",
)


def _ensure_usage_analytics_schema(connection: sqlite3.Connection) -> None:
    connection.execute(
        """CREATE TABLE IF NOT EXISTS turn_usage_measurements (
               event_id TEXT PRIMARY KEY,
               normalized_json TEXT NOT NULL
           )"""
    )
    connection.execute(
        """CREATE TABLE IF NOT EXISTS claude_history_usage_messages (
               message_id TEXT PRIMARY KEY,
               day TEXT NOT NULL,
               project TEXT NOT NULL,
               model TEXT NOT NULL,
               input_tokens INTEGER NOT NULL DEFAULT 0,
               output_tokens INTEGER NOT NULL DEFAULT 0,
               cache_read_tokens INTEGER NOT NULL DEFAULT 0,
               cache_write_tokens INTEGER NOT NULL DEFAULT 0
           )"""
    )
    for statement in _USAGE_ANALYTICS_INDEXES:
        connection.execute(statement)
    connection.execute(
        """CREATE INDEX IF NOT EXISTS idx_claude_history_usage_day_project
           ON claude_history_usage_messages(day, project, model)"""
    )



def _ensure_persistent_worker_schema(connection: sqlite3.Connection) -> None:
    if not any(row[1] == "persistent_deadline_at" for row in connection.execute("PRAGMA table_info(sessions)")):
        connection.execute("ALTER TABLE sessions ADD COLUMN persistent_deadline_at REAL")
    # Final backstop for overlapping web generations. Admission reserves before allocation.
    connection.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_sessions_persistent_worker "
        "ON sessions(effort) WHERE effort='persistent' AND status!='archived'"
    )


def _ensure_task_completion_schema(connection: sqlite3.Connection) -> None:
    connection.execute("""
        CREATE TABLE IF NOT EXISTS task_completions (
            operation_id TEXT PRIMARY KEY,
            actor_id TEXT NOT NULL,
            scope TEXT NOT NULL,
            request_key TEXT NOT NULL,
            task_id TEXT NOT NULL,
            task_stable_id TEXT NOT NULL,
            task_revision TEXT NOT NULL,
            sync_revision INTEGER NOT NULL,
            task_run_id TEXT NOT NULL,
            session_id TEXT NOT NULL,
            evidence_id TEXT NOT NULL,
            outcome TEXT NOT NULL CHECK(outcome IN ('reported','verified','abandoned','superseded')),
            created_at TEXT NOT NULL,
            applied_at TEXT,
            UNIQUE(actor_id, request_key)
        )
    """)
    connection.execute("""
        CREATE TABLE IF NOT EXISTS task_archive_revisions (
            task_run_id TEXT PRIMARY KEY,
            before_revision TEXT NOT NULL,
            after_revision TEXT NOT NULL
        )
    """)


def _ensure_codex_speed_schema(connection: sqlite3.Connection) -> None:
    if not any(row[1] == "codex_speed" for row in connection.execute("PRAGMA table_info(sessions)")):
        connection.execute("ALTER TABLE sessions ADD COLUMN codex_speed TEXT NOT NULL DEFAULT 'standard'")
    if not any(row[1] == "codex_speed" for row in connection.execute("PRAGMA table_info(turn_usage)")):
        connection.execute("ALTER TABLE turn_usage ADD COLUMN codex_speed TEXT")


def _ensure_session_model_reasons_schema(connection: sqlite3.Connection) -> None:
    # Additive metadata; existing v3 databases keep their canonical sessions table unchanged.
    connection.execute("""CREATE TABLE IF NOT EXISTS session_model_reasons (
        session_id TEXT PRIMARY KEY REFERENCES sessions(id) ON DELETE CASCADE,
        model TEXT NOT NULL,
        reason TEXT NOT NULL,
        claude_profile_surface TEXT
    )""")
    columns = {row[1] for row in connection.execute("PRAGMA table_info(session_model_reasons)")}
    if "claude_profile_surface" not in columns:
        connection.execute("ALTER TABLE session_model_reasons ADD COLUMN claude_profile_surface TEXT")


def _ensure_restart_cut_turns_schema(connection: sqlite3.Connection) -> None:
    # A startup may itself be cut after sessions have been loaded as idle, before
    # their staggered restart notices run. Keep that obligation across generations.
    connection.execute("""CREATE TABLE IF NOT EXISTS restart_cut_turns (
        session_id TEXT PRIMARY KEY REFERENCES sessions(id) ON DELETE CASCADE
    )""")


def acknowledge_restart_cut_turns(session_ids: list[str]) -> None:
    with _conn() as connection:
        connection.executemany(
            "DELETE FROM restart_cut_turns WHERE session_id=?",
            [(session_id,) for session_id in session_ids],
        )


def _ensure_antigravity_quota_wakes_schema(connection: sqlite3.Connection) -> None:
    # V-1327: durable one-shot post-reset wakes for Antigravity sessions stopped by quota exhaustion.
    connection.execute("""CREATE TABLE IF NOT EXISTS antigravity_quota_wakes (
        session_id TEXT PRIMARY KEY REFERENCES sessions(id) ON DELETE CASCADE,
        provider TEXT NOT NULL,
        limit_turn_id INTEGER NOT NULL DEFAULT 0,
        reset_at TEXT,
        wake_token TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL
    )""")


def record_antigravity_quota_wake(
    session_id: str,
    provider: str,
    *,
    limit_turn_id: int = 0,
    reset_at: str | None = None,
) -> None:
    """Persist or refresh a pending post-reset wake for one Antigravity session."""
    if not session_id:
        return
    now = datetime.now(timezone.utc).isoformat()
    with _conn() as connection:
        _ensure_antigravity_quota_wakes_schema(connection)
        existing = connection.execute(
            "SELECT limit_turn_id, wake_token FROM antigravity_quota_wakes WHERE session_id=?",
            (session_id,),
        ).fetchone()
        # Preserve an active claimed token for the same limited turn; clear token on a newer turn.
        token = (
            existing["wake_token"]
            if existing is not None and int(existing["limit_turn_id"] or 0) == int(limit_turn_id or 0)
            else ""
        )
        connection.execute(
            "INSERT OR REPLACE INTO antigravity_quota_wakes "
            "(session_id, provider, limit_turn_id, reset_at, wake_token, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (session_id, provider, int(limit_turn_id or 0), reset_at, token, now),
        )


def claim_antigravity_quota_wake(
    session_id: str,
    wake_token: str,
    *,
    provider: str,
    limit_turn_id: int = 0,
    reset_at: str | None = None,
) -> None:
    """Bind a one-shot verified wake token to a quota-interrupted Antigravity session."""
    if not session_id or not wake_token:
        return
    now = datetime.now(timezone.utc).isoformat()
    with _conn() as connection:
        _ensure_antigravity_quota_wakes_schema(connection)
        connection.execute(
            "INSERT OR REPLACE INTO antigravity_quota_wakes "
            "(session_id, provider, limit_turn_id, reset_at, wake_token, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (session_id, provider, int(limit_turn_id or 0), reset_at, wake_token, now),
        )


def has_verified_antigravity_quota_wake(session_id: str, wake_token: str) -> bool:
    """Return True iff `wake_token` matches an active claimed quota wake for `session_id`."""
    if not session_id or not wake_token:
        return False
    try:
        with _conn() as connection:
            row = connection.execute(
                "SELECT 1 FROM antigravity_quota_wakes w "
                "JOIN sessions s ON s.id = w.session_id "
                "WHERE w.session_id=? AND w.wake_token=? AND w.wake_token != '' "
                "AND s.status != 'archived'",
                (session_id, wake_token),
            ).fetchone()
        return row is not None
    except sqlite3.Error:
        return False


def release_antigravity_quota_wake_token(session_id: str, wake_token: str) -> None:
    """Clear an undelivered claimed token while keeping the session eligible for retry."""
    if not session_id or not wake_token:
        return
    try:
        with _conn() as connection:
            connection.execute(
                "UPDATE antigravity_quota_wakes SET wake_token='' "
                "WHERE session_id=? AND wake_token=?",
                (session_id, wake_token),
            )
    except sqlite3.Error:
        pass


def clear_antigravity_quota_wake(
    session_id: str,
    *,
    expected_token: str | None = None,
) -> None:
    """Clear a pending Antigravity quota wake after delivery or manual resume."""
    if not session_id:
        return
    try:
        with _conn() as connection:
            if expected_token is None:
                connection.execute(
                    "DELETE FROM antigravity_quota_wakes WHERE session_id=?",
                    (session_id,),
                )
            else:
                connection.execute(
                    "DELETE FROM antigravity_quota_wakes WHERE session_id=? AND wake_token=?",
                    (session_id, expected_token),
                )
    except sqlite3.Error:
        pass


def list_antigravity_quota_wakes() -> list[dict]:
    """Return all pending Antigravity quota wakes for non-archived sessions."""
    try:
        with _conn() as connection:
            rows = connection.execute(
                "SELECT w.session_id, w.provider, w.limit_turn_id, w.reset_at, w.wake_token, w.created_at "
                "FROM antigravity_quota_wakes w "
                "JOIN sessions s ON s.id = w.session_id "
                "WHERE s.status != 'archived'",
            ).fetchall()
        return [dict(row) for row in rows]
    except sqlite3.Error:
        return []


RESTART_ORCHESTRA_WAKE_KEY = "restart_orchestra_wake"


def save_restart_orchestra_wake(payload: dict) -> dict:
    """Persist the one-shot post-restart wake request for Orchestra-orchestrator."""
    stored = {
        "wake_id": str(payload.get("wake_id") or uuid4().hex),
        "session_id": str(payload["session_id"]),
        "session_name": str(payload.get("session_name") or ""),
        "scope": str(payload.get("scope") or ""),
        "reason": str(payload.get("reason") or ""),
        "cut_names": list(payload.get("cut_names") or []),
        "cut_ids": list(payload.get("cut_ids") or []),
        "old_pid": payload.get("old_pid"),
        "requested_at": str(payload.get("requested_at") or datetime.now(timezone.utc).isoformat()),
    }
    raw = json.dumps(stored, ensure_ascii=False, separators=(",", ":"))
    with _conn() as connection:
        connection.execute(
            "INSERT OR REPLACE INTO kv(key, value) VALUES (?, ?)",
            (RESTART_ORCHESTRA_WAKE_KEY, raw),
        )
    return stored


def get_restart_orchestra_wake() -> dict | None:
    """Read the persisted post-restart wake request, if any."""
    with _conn() as connection:
        row = connection.execute(
            "SELECT value FROM kv WHERE key=?",
            (RESTART_ORCHESTRA_WAKE_KEY,),
        ).fetchone()
    if row is None or not row["value"]:
        return None
    try:
        parsed = json.loads(row["value"])
    except (json.JSONDecodeError, TypeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def clear_restart_orchestra_wake(expected_wake_id: str | None = None) -> None:
    """Delete the post-restart wake marker, optionally matching a specific wake_id."""
    with _conn() as connection:
        if expected_wake_id is None:
            connection.execute("DELETE FROM kv WHERE key=?", (RESTART_ORCHESTRA_WAKE_KEY,))
            return
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            "SELECT value FROM kv WHERE key=?",
            (RESTART_ORCHESTRA_WAKE_KEY,),
        ).fetchone()
        if row is None:
            return
        try:
            parsed = json.loads(row["value"])
        except (json.JSONDecodeError, TypeError):
            parsed = None
        if isinstance(parsed, dict) and parsed.get("wake_id") == expected_wake_id:
            connection.execute("DELETE FROM kv WHERE key=?", (RESTART_ORCHESTRA_WAKE_KEY,))


_SESSION_SELECT = """SELECT sessions.*, COALESCE((
    SELECT reason FROM session_model_reasons
    WHERE session_id=sessions.id AND model=sessions.model
), '') AS model_reason, (
    SELECT claude_profile_surface FROM session_model_reasons
    WHERE session_id=sessions.id AND model=sessions.model
) AS claude_profile_surface FROM sessions"""


def _ensure_always_on_schema(connection: sqlite3.Connection) -> None:
    """Apply the shared additive schema, including proof indexes, without a version bump."""
    columns = {row[1] for row in connection.execute("PRAGMA table_info(mailbox)")}
    if "idempotency_key" not in columns:
        connection.execute("ALTER TABLE mailbox ADD COLUMN idempotency_key TEXT")
    timer_columns = {row[1] for row in connection.execute("PRAGMA table_info(timers)")}
    if timer_columns and "cancel_on_owner_reply" not in timer_columns:
        connection.execute("ALTER TABLE timers ADD COLUMN cancel_on_owner_reply INTEGER NOT NULL DEFAULT 0")
    delivery_columns = {row[1] for row in connection.execute("PRAGMA table_info(tg_read_deliveries)")}
    if delivery_columns and "owner_epoch" not in delivery_columns:
        connection.execute("ALTER TABLE tg_read_deliveries ADD COLUMN owner_epoch TEXT NOT NULL DEFAULT ''")
    if delivery_columns and "attempt_state" not in delivery_columns:
        connection.execute("ALTER TABLE tg_read_deliveries ADD COLUMN attempt_state TEXT NOT NULL DEFAULT 'legacy'")
    for table in ("sessions", "turn_usage"):
        columns = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
        if columns and "pulse_run_id" not in columns:
            connection.execute(f"ALTER TABLE {table} ADD COLUMN pulse_run_id TEXT")
    # The fresh schema owns the definitions. Execute complete statements separately
    # so this helper never commits the caller's transaction via executescript().
    schema = Path(__file__).with_name("schema.sql").read_text()
    additive = schema.split("-- Always-on additive schema", 1)[1]
    statement = ""
    for line in ("-- Always-on additive schema" + additive).splitlines(True):
        statement += line
        if sqlite3.complete_statement(statement):
            connection.execute(statement)
            statement = ""


def _ensure_tool_raw_input_schema(connection):
    columns = {row[1] for row in connection.execute("PRAGMA table_info(logs)")}
    if "tool_raw_input_json" not in columns:
        connection.execute("ALTER TABLE logs ADD COLUMN tool_raw_input_json TEXT")


def _ensure_skillcache_schema(connection):
    for table, additions in (
        ("logs", {"invocation_id": "TEXT", "invocation_seq": "INTEGER"}),
        ("turn_usage", {"invocation_id": "TEXT", "invocation_events": "INTEGER",
                        "invocation_exclusion": "TEXT"}),
    ):
        columns = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
        for name, kind in additions.items():
            if name not in columns:
                connection.execute(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")
    connection.execute("CREATE INDEX IF NOT EXISTS idx_logs_invocation "
                       "ON logs(invocation_id, invocation_seq) WHERE invocation_id IS NOT NULL")
    connection.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_usage_invocation "
                       "ON turn_usage(invocation_id) WHERE invocation_id IS NOT NULL")
    schema = Path(__file__).with_name("skillcache") / "schema.sql"
    statement = ""
    for line in schema.read_text().splitlines(True):
        statement += line
        if sqlite3.complete_statement(statement):
            connection.execute(statement)
            statement = ""


def _ensure_dashboard_sessions_schema(connection: sqlite3.Connection) -> None:
    connection.execute(
        """CREATE TABLE IF NOT EXISTS dashboard_sessions (
               token_hash TEXT PRIMARY KEY,
               username TEXT NOT NULL,
               cred_fingerprint TEXT NOT NULL,
               created_at REAL NOT NULL,
               expires_at REAL NOT NULL,
               revoked_at REAL
           )"""
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_dashboard_sessions_expires ON dashboard_sessions(expires_at)"
    )


def _ensure_merge_recovery_index(connection: sqlite3.Connection) -> None:
    # The historical result JSON can be very large. Startup needs only runnable rows.
    connection.execute(
        """CREATE INDEX IF NOT EXISTS idx_merge_operations_recovery
           ON merge_operations(state, operation_id)
           WHERE state IN ('PENDING','RUNNING')"""
    )


def _ensure_message_delivery_schema(connection: sqlite3.Connection) -> None:
    connection.execute(
        """CREATE TABLE IF NOT EXISTS message_delivery_handoffs (
               delivery_id TEXT PRIMARY KEY,
               reply_chat_id INTEGER,
               handoff_notice_claimed_at TEXT,
               handoff_settled_at TEXT,
               handoff_settlement_kind TEXT
           )"""
    )
    connection.execute(
        """CREATE INDEX IF NOT EXISTS idx_message_deliveries_unknown_target
           ON message_deliveries(target_session_id)
           WHERE state='DELIVERY_UNKNOWN'"""
    )
    connection.execute(
        """CREATE INDEX IF NOT EXISTS idx_message_deliveries_pending_source
           ON message_deliveries(source_session_id)
           WHERE state IN ('WAITING_QUOTA','QUEUED')"""
    )


def _ensure_runtime_attachments_schema(connection: sqlite3.Connection) -> None:
    connection.execute(
        """CREATE TABLE IF NOT EXISTS runtime_attachments (
               session_id TEXT PRIMARY KEY,
               runtime_kind TEXT NOT NULL,
               turn_ref TEXT NOT NULL,
               phase TEXT NOT NULL,
               payload_json TEXT NOT NULL DEFAULT '{}',
               created_at TEXT NOT NULL,
               updated_at TEXT NOT NULL
           )"""
    )
    connection.execute(
        """CREATE INDEX IF NOT EXISTS idx_runtime_attachments_kind_phase
           ON runtime_attachments(runtime_kind, phase)"""
    )


def _ensure_runtime_sink_schema(connection: sqlite3.Connection) -> None:
    connection.execute(
        """CREATE UNIQUE INDEX IF NOT EXISTS idx_logs_runtime_event
           ON logs(session_id, event_id) WHERE event_id LIKE 'rt:%'"""
    )
    turn_usage_cols = {
        row[1] for row in connection.execute("PRAGMA table_info(turn_usage)").fetchall()
    }
    if "runtime_turn_ref" not in turn_usage_cols:
        connection.execute("ALTER TABLE turn_usage ADD COLUMN runtime_turn_ref TEXT")
    connection.execute(
        """CREATE UNIQUE INDEX IF NOT EXISTS idx_turn_usage_runtime_ref
           ON turn_usage(runtime_turn_ref)
           WHERE runtime_turn_ref IS NOT NULL AND runtime_turn_ref != ''"""
    )
    connection.execute(
        """CREATE TABLE IF NOT EXISTS runtime_event_receipts (
               turn_ref TEXT NOT NULL,
               seq INTEGER NOT NULL,
               event_id TEXT NOT NULL,
               payload_hash TEXT NOT NULL,
               committed_at TEXT NOT NULL,
               PRIMARY KEY (turn_ref, seq)
           )"""
    )


_VERIFICATION_COLUMNS = {
    "failure_signature": "TEXT NOT NULL DEFAULT ''",
    "verification_kind": "TEXT NOT NULL DEFAULT ''",
    "task_run_id": "TEXT NOT NULL DEFAULT ''",
    "task_revision": "TEXT NOT NULL DEFAULT ''",
    "contract_revision": "INTEGER NOT NULL DEFAULT 0",
    "contract_digest": "TEXT NOT NULL DEFAULT ''",
    "candidate_digest": "TEXT NOT NULL DEFAULT ''",
    "verification_retry_of": "TEXT NOT NULL DEFAULT ''",
}


def _ensure_verification_receipts(connection: sqlite3.Connection) -> None:
    """Additive migration. Empty kind keeps historical receipts out of verification."""
    columns = {row[1] for row in connection.execute("PRAGMA table_info(review_receipts)")}
    for name, declaration in _VERIFICATION_COLUMNS.items():
        if name not in columns:
            connection.execute(f"ALTER TABLE review_receipts ADD COLUMN {name} {declaration}")
    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_review_verification_budget "
        "ON review_receipts(scope, task_stable_id, contract_revision, contract_digest) "
        "WHERE verification_kind<>''"
    )


def _ensure_bg_jobs_idempotency_schema(connection: sqlite3.Connection) -> None:
    columns = {row[1] for row in connection.execute("PRAGMA table_info(bg_jobs)")}
    if "idempotency_key" not in columns:
        connection.execute("ALTER TABLE bg_jobs ADD COLUMN idempotency_key TEXT")
    connection.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_bg_jobs_idem "
        "ON bg_jobs(target_scope, idempotency_key) "
        "WHERE idempotency_key IS NOT NULL AND idempotency_key <> ''"
    )


def init_db(path: Path | None = None) -> None:
    from app.workflow_candidates import ensure_schema as ensure_workflow_candidates
    from app.task_verification import init_schema as init_verification_schema

    with _conn(path) as connection:
        version = connection.execute('PRAGMA user_version').fetchone()[0]
        if version == SCHEMA_VERSION:
            connection.execute("BEGIN IMMEDIATE")
            _ensure_usage_analytics_schema(connection)
            _ensure_verification_receipts(connection)
            _ensure_session_model_reasons_schema(connection)
            _ensure_codex_speed_schema(connection)
            _ensure_persistent_worker_schema(connection)
            _ensure_task_completion_schema(connection)
            if not any(row[1] == "effort_pinned" for row in connection.execute("PRAGMA table_info(sessions)")):
                connection.execute("ALTER TABLE sessions ADD COLUMN effort_pinned INTEGER NOT NULL DEFAULT 0")
            columns = {row[1] for row in connection.execute("PRAGMA table_info(sessions)")}
            for column in ("spawn_repo_path", "spawn_git_common_dir"):
                if column not in columns:
                    connection.execute(f"ALTER TABLE sessions ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")
            _ensure_restart_cut_turns_schema(connection)
            _ensure_antigravity_quota_wakes_schema(connection)
            _ensure_runtime_sink_schema(connection)
            _ensure_always_on_schema(connection)
            _ensure_tool_raw_input_schema(connection)
            _ensure_skillcache_schema(connection)
            _ensure_dashboard_sessions_schema(connection)
            _ensure_merge_recovery_index(connection)
            _ensure_message_delivery_schema(connection)
            _ensure_runtime_attachments_schema(connection)
            _ensure_bg_jobs_idempotency_schema(connection)
            ensure_workflow_candidates(connection)
            init_verification_schema(connection)
            return
        if version or connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' LIMIT 1").fetchone():
            raise RuntimeError('database schema needs offline migration before starting Orchestra')
        schema = Path(__file__).with_name('schema.sql').read_text()
        connection.executescript('BEGIN IMMEDIATE;\n' + schema)
        connection.execute("INSERT INTO profiles(name,config_dir) VALUES('personal','')")
        now = datetime.now(timezone.utc).isoformat()
        connection.executemany('INSERT INTO kv(key,value) VALUES(?,?)',
            [(key, now) for key in ('tool_error_collector_started_at','turn_usage_collector_started_at')])
        _ensure_usage_analytics_schema(connection)
        _ensure_persistent_worker_schema(connection)
        _ensure_task_completion_schema(connection)
        _ensure_session_model_reasons_schema(connection)
        _ensure_restart_cut_turns_schema(connection)
        _ensure_antigravity_quota_wakes_schema(connection)
        _ensure_always_on_schema(connection)
        _ensure_tool_raw_input_schema(connection)
        _ensure_skillcache_schema(connection)
        _ensure_dashboard_sessions_schema(connection)
        _ensure_message_delivery_schema(connection)
        _ensure_runtime_attachments_schema(connection)
        _ensure_bg_jobs_idempotency_schema(connection)
        ensure_workflow_candidates(connection)
        _ensure_runtime_sink_schema(connection)
        init_verification_schema(connection)
        connection.execute(f'PRAGMA user_version={SCHEMA_VERSION}')


def _owner_activity_voice_duration(connection: sqlite3.Connection, session_name: str,
                                   scope: str, ts: datetime) -> float:
    """Best-effort duration metadata; transcript/audio bytes never enter telemetry."""
    row = connection.execute(
        """SELECT duration_sec FROM voice_costs
           WHERE session_name=? AND scope=?
             AND ABS((julianday(ts) - julianday(?)) * 86400.0) <= 600
           ORDER BY ABS((julianday(ts) - julianday(?)) * 86400.0), id
           LIMIT 1""",
        (session_name, scope, ts.isoformat(), ts.isoformat()),
    ).fetchone()
    return max(0.0, float(row[0])) if row else 0.0


def _record_owner_message_activity(connection: sqlite3.Connection, log_id: int,
                                   session_id: str, ts: datetime, content_length: int,
                                   provenance, *, estimated: bool = False) -> None:
    """Persist only message timing metadata for an owner/orchestrator message."""
    if provenance is None or provenance.origin != "user":
        return
    detail = provenance.detail()
    subtype = str(detail.get("subtype") or "")
    if not estimated:
        from app.owner_activity import note_owner_activity

        if subtype == "dashboard_voice":
            activity_source = "dashboard_voice"
        elif subtype in {"telegram", "telegram_fallback"}:
            activity_source = "telegram_message"
        else:
            activity_source = "dashboard_send"
        note_owner_activity(activity_source)
    try:
        row = connection.execute(
            "SELECT name, scope, is_orchestrator FROM sessions WHERE id=?",
            (session_id,),
        ).fetchone()
        if not row or not row[2]:
            return
        voice_duration = 0.0
        if subtype in {"telegram", "dashboard_voice", "telegram_fallback"}:
            voice_duration = _owner_activity_voice_duration(
                connection, row[0], row[1], ts,
            )
        from app.owner_activity import message_window_seconds
        duration = message_window_seconds(content_length, voice_duration)
        event_id = f"message:{log_id}"
        connection.execute(
            """INSERT OR IGNORE INTO owner_activity_events
               (event_id, kind, event_type, ts, start_ts, end_ts, session_id, scope,
                content_length, voice_duration_sec, source, estimated, created_at)
               VALUES (?, 'message', 'message', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                event_id, ts.isoformat(),
                (ts - timedelta(seconds=duration)).isoformat(), ts.isoformat(),
                session_id, row[1], max(0, int(content_length)), voice_duration,
                "estimated" if estimated else "message", int(estimated),
                datetime.now(timezone.utc).isoformat(),
            ),
        )
    except sqlite3.OperationalError as error:
        # A direct legacy DB helper can be used before the startup migration. The
        # journal write remains valid; the next service start backfills telemetry.
        if "owner_activity_events" not in str(error):
            raise


def ensure_owner_activity_schema(path: Path | None = None) -> dict[str, int]:
    """Create telemetry storage and backfill historical message metadata once."""
    now = datetime.now(timezone.utc).isoformat()
    inserted = 0
    with _conn(path) as connection:
        connection.executescript(
            """CREATE TABLE IF NOT EXISTS owner_activity_events (
                event_id TEXT PRIMARY KEY,
                kind TEXT NOT NULL CHECK(kind IN ('message', 'presence')),
                event_type TEXT NOT NULL DEFAULT '',
                ts TEXT NOT NULL,
                start_ts TEXT NOT NULL,
                end_ts TEXT NOT NULL,
                session_id TEXT NOT NULL DEFAULT '',
                scope TEXT NOT NULL DEFAULT '',
                tab_token TEXT NOT NULL DEFAULT '',
                visible INTEGER,
                focused INTEGER,
                last_input_at TEXT,
                content_length INTEGER NOT NULL DEFAULT 0 CHECK(content_length >= 0),
                voice_duration_sec REAL NOT NULL DEFAULT 0 CHECK(voice_duration_sec >= 0),
                source TEXT NOT NULL CHECK(source IN ('message', 'presence', 'estimated')),
                estimated INTEGER NOT NULL DEFAULT 0 CHECK(estimated IN (0, 1)),
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_owner_activity_ts
                ON owner_activity_events(ts, kind);
            CREATE INDEX IF NOT EXISTS idx_owner_activity_range
                ON owner_activity_events(start_ts, end_ts, scope);
            CREATE INDEX IF NOT EXISTS idx_owner_activity_tab
                ON owner_activity_events(tab_token, ts);
            """
        )
        # Keep the filtered sessions on the outside of the join so SQLite
        # seeks their logs instead of reading every worker's history.
        rows = connection.execute(
            """SELECT l.id, l.session_id, l.ts, length(l.content) AS content_length,
                      l.origin_detail, s.name, s.scope
                 FROM sessions s CROSS JOIN logs l ON l.session_id=s.id
                WHERE l.type='user_message' AND l.origin='user'
                  AND s.is_orchestrator=1"""
        ).fetchall()
        for row in rows:
            try:
                detail = json.loads(row[4] or "{}")
            except (TypeError, json.JSONDecodeError):
                detail = {}
            try:
                ts = datetime.fromisoformat(str(row[2]).replace("Z", "+00:00"))
            except ValueError:
                continue
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            ts = ts.astimezone(timezone.utc)
            voice = 0.0
            if detail.get("subtype") in {"telegram", "dashboard_voice", "telegram_fallback"}:
                voice = _owner_activity_voice_duration(connection, row[5], row[6], ts)
            from app.owner_activity import message_window_seconds
            duration = message_window_seconds(row[3] or 0, voice)
            cursor = connection.execute(
                """INSERT OR IGNORE INTO owner_activity_events
                   (event_id, kind, event_type, ts, start_ts, end_ts, session_id, scope,
                    content_length, voice_duration_sec, source, estimated, created_at)
                   VALUES (?, 'message', 'message', ?, ?, ?, ?, ?, ?, ?, 'estimated', 1, ?)""",
                (
                    f"message:{row[0]}", ts.isoformat(),
                    (ts - timedelta(seconds=duration)).isoformat(), ts.isoformat(),
                    row[1], row[6], row[3] or 0, voice, now,
                ),
            )
            inserted += int(cursor.rowcount == 1)
    return {"inserted": inserted, "scanned": len(rows)}


def ensure_turn_usage_timing_schema(path: Path | None = None) -> int:
    """Add nullable usage fields and compatible defaults to an existing turn_usage table."""
    additions = {
        "turn_duration_ms": "INTEGER",
        "api_duration_ms": "INTEGER",
        "reasoning_tokens": "INTEGER",
        "duration_basis": "TEXT",
        "provider_api_duration_ms": "INTEGER",
        "model_estimate_duration_ms": "INTEGER",
        "tool_duration_sum_ms": "INTEGER",
        "tool_union_duration_ms": "INTEGER",
        "tool_intervals_count": "INTEGER",
        "tool_intervals_missing": "INTEGER",
        "source_records_json": "TEXT NOT NULL DEFAULT '[]'",
        "billing_mode": "TEXT NOT NULL DEFAULT 'subscription'",
    }
    with _conn(path) as connection:
        columns = {
            str(row[1])
            for row in connection.execute("PRAGMA table_info(turn_usage)").fetchall()
        }
        if not columns:
            return 0
        added = 0
        for name, column_type in additions.items():
            if name in columns:
                continue
            connection.execute(f"ALTER TABLE turn_usage ADD COLUMN {name} {column_type}")
            added += 1
        return added



def kv_get(key: str, default: str = "") -> str:
    with _conn() as c:
        row = c.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default


def kv_set(key: str, value: str) -> None:
    with _conn() as c:
        c.execute(
            "INSERT INTO kv(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )


def kv_delete(key: str) -> None:
    with _conn() as c:
        c.execute("DELETE FROM kv WHERE key=?", (key,))




def _task_binding_refusal(c, task_identity: dict) -> str:
    """Назвать ПРИЧИНУ и ДЕЙСТВИЕ вместо внутренней механики.

    Условие CAS одно, а причин две: задачу уже занял другой воркер, либо её строка успела
    измениться между чтением и записью. Прежний текст `binding compare-and-swap failed`
    не отличал их и не подсказывал выхода, поэтому вызывающий пробовал ещё раз тем же
    способом — а неудачный спавн уносит весь текст задания и потом едет в каждом ходе
    сессии (сообщение seedon-orchestrator, 19.09.2026).
    """
    par = task_identity["par_number"]
    row = c.execute(
        "SELECT s.name FROM tm_tasks t LEFT JOIN sessions s ON s.id = t.worker_session_id "
        "WHERE t.id = ?", (task_identity["id"],),
    ).fetchone()
    holder = (row[0] if row else None) or ""
    if holder:
        return (f"task #{par} is already assigned to worker '{holder}'; one task = one worker. "
                f"For a second executor create a separate task")
    return (f"task #{par} changed while it was being assigned (its revision moved); "
            f"re-read the task and spawn again")

def save_session(
    s: dict,
    *,
    preserve_archive: bool = False,
    _connection: sqlite3.Connection | None = None,
) -> None:
    # Пустой id — не «почти валидная» строка, а невидимка: все UPDATE … WHERE id=?
    # по ней меняют ноль строк молча (#54). Падать здесь, а не позже и не в другом месте.
    if not str(s.get("id") or "").strip():
        raise ValueError(
            f"session id is required and must be non-empty "
            f"(name={s.get('name')!r}, scope={s.get('scope')!r})"
        )
    s.setdefault("context_pct", 0)
    s.setdefault("context_tokens", 0)
    s.setdefault("progress_pct", 0)
    s.setdefault("progress_status", "")
    s.setdefault("backend_type", "claude")
    s.setdefault("task_id", "")
    s.setdefault("description", "")
    s.setdefault("cost_usd_cached", 0.0)
    s.setdefault("provider_cost_baseline_usd", 0.0)
    s.setdefault("context_cost", 0.0)
    s.setdefault("total_turns", 0)
    s.setdefault("total_input_tokens", 0)
    s.setdefault("total_output_tokens", 0)
    s.setdefault("total_cache_read_tokens", 0)
    s.setdefault("total_cache_create_tokens", 0)
    s.setdefault("total_tool_calls", 0)
    s.setdefault("template_hash", "")
    s.setdefault("role", "worker")
    s.setdefault("parent_id", "")
    s.setdefault("parent_name", "")
    s.setdefault("pipeline", "")
    s.setdefault("profile", "")
    s.setdefault("disabled_tools", "[]")
    s.setdefault("mcp_servers_custom", "")
    s.setdefault("owned_dirs", "")
    s.setdefault("tg_topic", 0)
    s.setdefault("session_id_history", "[]")
    s.setdefault("effort", "")
    s.setdefault("effort_pinned", False)
    s.setdefault("persistent_deadline_at", None)
    s.setdefault("runtime_handoff", "")
    s.setdefault("history_import_source", None)
    s.setdefault("last_summary", "")
    # Spawn ownership is immutable. A stale snapshot must never clear or replace it.
    s.setdefault("spawn_repo_path", "")
    s.setdefault("spawn_git_common_dir", "")
    s.setdefault("base_branch", "")
    s.setdefault("needs_switch", 0)
    s.setdefault("prompt_overlay", None)
    s.setdefault("model_reason", "")
    s.setdefault("claude_profile_surface", None)
    connection_scope = (
        nullcontext(_connection) if _connection is not None else _conn()
    )
    with connection_scope as c:
        # A queued background snapshot can outlive archival. Explicit administrative
        # writes retain the ability to restore a session.
        cursor = c.execute("""
            INSERT INTO sessions (id, name, scope, cwd, model, system_prompt, prompt_overlay,
                status, session_id, provider_cost_baseline_usd, cost_usd, worktree_path, branch, base_branch,
                spawn_repo_path, spawn_git_common_dir, needs_switch, is_orchestrator,
                color, created_at, finished_at, context_pct, context_tokens,
                progress_pct, progress_status, backend_type, task_id, description,
                cost_usd_cached, context_cost,
                total_turns, total_input_tokens, total_output_tokens,
                total_cache_read_tokens, total_cache_create_tokens, total_tool_calls,
                template_hash, role, parent_id, parent_name, mcp_servers_custom, disabled_tools, pipeline,
                profile, owned_dirs, tg_topic, session_id_history, effort, effort_pinned, persistent_deadline_at, runtime_handoff,
                history_import_source, last_summary)
            VALUES (:id, :name, :scope, :cwd, :model, :system_prompt, :prompt_overlay,
                :status, :session_id, :provider_cost_baseline_usd, :cost_usd, :worktree_path, :branch, :base_branch,
                :spawn_repo_path, :spawn_git_common_dir, :needs_switch, :is_orchestrator,
                :color, :created_at, :finished_at, :context_pct, :context_tokens,
                :progress_pct, :progress_status, :backend_type, :task_id, :description,
                :cost_usd_cached, :context_cost,
                :total_turns, :total_input_tokens, :total_output_tokens,
                :total_cache_read_tokens, :total_cache_create_tokens, :total_tool_calls,
                :template_hash, :role, :parent_id, :parent_name, :mcp_servers_custom, :disabled_tools, :pipeline,
                :profile, :owned_dirs, :tg_topic, :session_id_history, :effort, :effort_pinned, :persistent_deadline_at,
                :runtime_handoff, :history_import_source, :last_summary)
            ON CONFLICT(id) DO UPDATE SET
                name=excluded.name,
                model=excluded.model,
                system_prompt=excluded.system_prompt,
                prompt_overlay=excluded.prompt_overlay,
                status=excluded.status,
                session_id=excluded.session_id,
                provider_cost_baseline_usd=excluded.provider_cost_baseline_usd,
                cost_usd=excluded.cost_usd,
                cost_usd_cached=excluded.cost_usd_cached,
                context_cost=excluded.context_cost,
                worktree_path=excluded.worktree_path,
                branch=excluded.branch,
                base_branch=excluded.base_branch,
                needs_switch=excluded.needs_switch,
                cwd=excluded.cwd,
                color=excluded.color,
                finished_at=excluded.finished_at,
                context_pct=excluded.context_pct,
                context_tokens=excluded.context_tokens,
                progress_pct=excluded.progress_pct,
                progress_status=excluded.progress_status,
                backend_type=excluded.backend_type,
                task_id=excluded.task_id,
                description=excluded.description,
                total_turns=excluded.total_turns,
                total_input_tokens=excluded.total_input_tokens,
                total_output_tokens=excluded.total_output_tokens,
                total_cache_read_tokens=excluded.total_cache_read_tokens,
                total_cache_create_tokens=excluded.total_cache_create_tokens,
                total_tool_calls=excluded.total_tool_calls,
                template_hash=excluded.template_hash,
                role=excluded.role,
                parent_id=excluded.parent_id,
                parent_name=excluded.parent_name,
                mcp_servers_custom=excluded.mcp_servers_custom,
                disabled_tools=excluded.disabled_tools,
                pipeline=excluded.pipeline,
                profile=excluded.profile,
                owned_dirs=excluded.owned_dirs,
                tg_topic=excluded.tg_topic,
                session_id_history=excluded.session_id_history,
                effort=excluded.effort,
                effort_pinned=excluded.effort_pinned,
                persistent_deadline_at=excluded.persistent_deadline_at,
                runtime_handoff=excluded.runtime_handoff,
                history_import_source=excluded.history_import_source,
                last_summary=excluded.last_summary
            WHERE NOT :preserve_archive OR (
                sessions.status != 'archived'
                -- A queued snapshot from before a direct relay terminal
                -- must not rewind its counters or restore its running status.
                AND (sessions.model NOT LIKE 'hub-%' OR sessions.backend_type NOT IN ('codex', 'grok')
                     OR COALESCE(sessions.total_turns, 0) <= excluded.total_turns)
            )
        """, dict(s, preserve_archive=preserve_archive))
        if not cursor.rowcount:
            return
        c.execute("""INSERT INTO session_model_reasons(session_id, model, reason, claude_profile_surface)
            VALUES (:id, :model, :model_reason, :claude_profile_surface)
            ON CONFLICT(session_id) DO UPDATE SET model=excluded.model, reason=excluded.reason,
                claude_profile_surface=excluded.claude_profile_surface""", s)


def has_persistent_worker() -> bool:
    with _conn() as c:
        return c.execute(
            "SELECT 1 FROM sessions WHERE effort='persistent' AND status!='archived' LIMIT 1"
        ).fetchone() is not None


def publish_ready_session(s: dict, task_identity: dict | None = None) -> None:
    """Atomically replace one archived identity with a fully prepared session."""
    from contextlib import nullcontext
    from app.task_runtime import active_runtime
    runtime = active_runtime() if task_identity else None
    with runtime.operation() if runtime else nullcontext():
        with _conn() as c:
            c.execute("BEGIN IMMEDIATE")
            if c.execute("SELECT 1 FROM sessions WHERE id=?", (s["id"],)).fetchone():
                raise sqlite3.IntegrityError(f"session id already exists: {s['id']}")
            c.execute(
                "DELETE FROM sessions WHERE name=? AND scope=? AND status='archived'",
                (s["name"], s["scope"]),
            )
            save_session(s, _connection=c)
            if task_identity:
                if c.execute(
                    "SELECT 1 FROM tm_task_reservations WHERE task_id = ?",
                    (task_identity["id"],),
                ).fetchone():
                    raise ValueError(f"task #{task_identity['par_number']} is reserved")
                cur = c.execute(
                    "UPDATE tm_tasks SET worker_session_id=?, status='in_progress', "
                    "sync_revision=sync_revision+1, updated_at=? "
                    "WHERE id=? AND project_id=? AND par_number=? AND sync_revision=? "
                    "AND worker_session_id IS NULL",
                    (
                        s["id"], datetime.now(timezone.utc).isoformat(),
                        task_identity["id"], task_identity["project_id"],
                        task_identity["par_number"], task_identity["sync_revision"],
                    ),
                )
                if cur.rowcount != 1:
                    raise ValueError(_task_binding_refusal(c, task_identity))
                published = runtime.publish(c, task_identity['id'])
                task_identity = {**task_identity, 'stable_id': published['id'],
                                 'task_snapshot_ref': f"git-task:{published['id']}@{runtime.store.head}"}
                stable_id = str(task_identity.get("stable_id") or "")
                snapshot_ref = task_identity["task_snapshot_ref"]
                task_run_receipt_open(
                    session_id=s["id"],
                    worker_name=s["name"],
                    scope=s["scope"],
                    task_id=public_task_ref(task_identity),
                    task_stable_id=stable_id,
                    task_snapshot_ref=snapshot_ref,
                    prompt_template_start=str(s.get("template_hash") or ""),
                    task_source=("canonical" if stable_id and snapshot_ref else "legacy"),
                    connection=c,
                )


def set_session_codex_speed(session_id: str, expected_model: str, speed: str) -> bool:
    with _conn() as c:
        result = c.execute(
            "UPDATE sessions SET codex_speed=? WHERE id=? AND model=? AND status!='archived'",
            (speed, session_id, expected_model),
        )
        return result.rowcount == 1


def update_session_lifecycle(
    session_id: str,
    *,
    branch: str,
    base_branch: str,
    task_id: str,
    needs_switch: bool,
) -> bool:
    """Persist the Git lifecycle snapshot for loaded and detached sessions alike."""
    with _conn() as c:
        cur = c.execute(
            """UPDATE sessions
               SET branch=?, base_branch=?, task_id=?, needs_switch=?
               WHERE id=? AND status != 'archived'""",
            (branch, base_branch, task_id, int(needs_switch), session_id),
        )
        if cur.rowcount == 0:
            # Ноль строк — это не «нечего менять», это промах по идентичности (#54):
            # строка либо архивная, либо её id не совпадает ни с чем (пустой/призрак).
            logger.warning(
                "UPDATE sessions changed 0 rows: lifecycle for id=%r not persisted",
                session_id,
            )
        return cur.rowcount == 1


def change_scope(session_id: str, old_scope: str, new_scope: str, new_cwd: str) -> dict:
    """Move an orchestrator's session to a new scope in one transaction.

    Migrates session.scope+cwd, and (best-effort) tm_projects.scope, active
    bg_jobs.target_scope, and test_lock.scope from old_scope to new_scope.
    session_id (Claude resume token) is left intact — context survives.

    Rejected if another session with the same name already lives in new_scope
    (UNIQUE(name, scope)). A task-associated session also rejects a target task-project
    collision; without a task association, tm_projects/test_lock migration is skipped
    on UNIQUE collision and the explicit session move still succeeds.
    """
    with _conn() as c:
        c.execute("BEGIN IMMEDIATE")
        row = c.execute(
            "SELECT name, task_id FROM sessions WHERE id=?", (session_id,)
        ).fetchone()
        if not row:
            return {"error": f"session not found: {session_id}"}
        name = row["name"]
        clash = c.execute(
            "SELECT 1 FROM sessions WHERE name=? AND scope=? AND id!=? AND status!='archived'",
            (name, new_scope, session_id),
        ).fetchone()
        if clash:
            return {"error": f"session '{name}' already exists in scope '{new_scope}'"}

        source_project = c.execute(
            "SELECT id FROM tm_projects WHERE scope=?", (old_scope,)
        ).fetchone()
        target_project = c.execute(
            "SELECT id FROM tm_projects WHERE scope=?", (new_scope,)
        ).fetchone()
        if (
            row["task_id"]
            and target_project
            and (not source_project or source_project["id"] != target_project["id"])
        ):
            return {
                "error": (
                    f"cannot change scope with task #{row['task_id']}: target scope "
                    f"belongs to task project '{target_project['id']}'"
                )
            }

        cur = c.execute(
            "UPDATE sessions SET scope=?, cwd=? WHERE id=? AND scope=?",
            (new_scope, new_cwd, session_id, old_scope),
        )
        if cur.rowcount == 0:
            return {"error": f"session no longer in scope '{old_scope}' (stale or concurrent move)"}

        # A move away and back between probes must still require reauthorization.
        if old_scope.rstrip("/") != new_scope.rstrip("/"):
            c.execute("""UPDATE pulse_policy SET state='paused', paused_by='breaker',
                         pause_reason='binding_mismatch',generation=generation+1,
                         lease_until=NULL,next_probe_at=NULL,updated_at=?
                         WHERE target_session_id=? AND state='shadow'""",
                      (datetime.now(timezone.utc).isoformat(), session_id))

        tm_migrated = False
        if not target_project:
            cur = c.execute("UPDATE tm_projects SET scope=? WHERE scope=?", (new_scope, old_scope))
            tm_migrated = cur.rowcount > 0

        c.execute(
            "UPDATE bg_jobs SET target_scope=? WHERE target_scope=? AND status IN ('active','triggering')",
            (new_scope, old_scope),
        )

        lock_target_taken = c.execute("SELECT 1 FROM test_lock WHERE scope=?", (new_scope,)).fetchone()
        if not lock_target_taken:
            c.execute("UPDATE test_lock SET scope=? WHERE scope=?", (new_scope, old_scope))

        return {"ok": True, "scope": new_scope, "cwd": new_cwd, "tm_project_migrated": tm_migrated}


def get_session(session_id: str) -> dict | None:
    with _conn() as c:
        row = c.execute(_SESSION_SELECT + " WHERE id = ?", (session_id,)).fetchone()
        return dict(row) if row else None


def get_session_by_name(name: str, scope: str) -> dict | None:
    with _conn() as c:
        row = c.execute(
            _SESSION_SELECT + " WHERE name = ? AND scope = ? AND status != 'archived'",
            (name, scope),
        ).fetchone()
        return dict(row) if row else None


# ── Профили Claude (CLAUDE_CONFIG_DIR per-session) ──

def list_profiles() -> list[dict]:
    """Все профили, отсортированы по имени: ``[{"name":..., "config_dir":...}]``."""
    with _conn() as c:
        rows = c.execute(
            "SELECT name, config_dir FROM profiles ORDER BY name"
        ).fetchall()
        return [{"name": r["name"], "config_dir": r["config_dir"]} for r in rows]


def get_profile(name: str) -> dict | None:
    """Один профиль по имени или ``None``, если не найден."""
    with _conn() as c:
        row = c.execute(
            "SELECT name, config_dir FROM profiles WHERE name = ?", (name,)
        ).fetchone()
        return {"name": row["name"], "config_dir": row["config_dir"]} if row else None


def validate_legacy_profile_config_dirs(*config_dirs: str | Path) -> None:
    """Keep legacy Claude config directories disjoint from isolated account homes."""
    from app.provider_accounts import load_provider_accounts

    try:
        targets = {Path(path).expanduser().resolve() for path in config_dirs if path}
        if not targets:
            return
        homes = {Path(account.auth_home).resolve() for account in load_provider_accounts().accounts.values()}
    except (OSError, RuntimeError, ValueError):
        raise ValueError("config_dir could not be resolved") from None
    if any(target.is_relative_to(home) or home.is_relative_to(target)
           for target in targets for home in homes):
        raise ValueError("config_dir overlaps an isolated provider account home")


def upsert_profile(name: str, config_dir: str) -> None:
    """Создать профиль или обновить его ``config_dir`` (по конфликту имени)."""
    validate_legacy_profile_config_dirs(config_dir)
    with _conn() as c:
        c.execute(
            "INSERT INTO profiles (name, config_dir) VALUES (?, ?) "
            "ON CONFLICT(name) DO UPDATE SET config_dir = excluded.config_dir",
            (name, config_dir),
        )


def delete_profile(name: str) -> None:
    """Удалить профиль. Сид-профиль ``personal`` удалять запрещено."""
    if name == "personal":
        raise ValueError("Профиль 'personal' является сид-профилем и не может быть удалён")
    with _conn() as c:
        c.execute("DELETE FROM profiles WHERE name = ?", (name,))


def get_all_sessions(
    scope: str | None = None, include_archived: bool = False, *,
    topic_names: tuple[str, ...] | None = None,
) -> list[dict]:
    """With topic_names, project topic metadata and restrict archives to configured names."""
    with _conn() as c:
        if topic_names is not None:
            # Both arms use covering indexes. Filter rowids before reading the
            # wide session records, and keep prompts out of the ORDER BY sorter.
            rows = c.execute(
                """SELECT name, scope, model, role, tg_topic, status FROM sessions
                   WHERE rowid IN (
                       SELECT rowid FROM sessions WHERE status != 'archived'
                       UNION
                       SELECT rowid FROM sessions WHERE name IN (SELECT value FROM json_each(?))
                   ) AND (? IS NULL OR scope = ?)
                   ORDER BY created_at DESC""",
                (json.dumps(topic_names if include_archived else ()), scope or None, scope),
            )
            return [dict(row) for row in rows]
        archived_filter = "" if include_archived else " AND status != 'archived'"
        if scope:
            rows = c.execute(
                _SESSION_SELECT + f" WHERE scope = ?{archived_filter} ORDER BY created_at DESC", (scope,)
            ).fetchall()
        else:
            rows = c.execute(
                _SESSION_SELECT + f" WHERE 1=1{archived_filter} ORDER BY created_at DESC"
            ).fetchall()
        return [dict(r) for r in rows]


def get_session_scopes_by_name(name: str) -> list[sqlite3.Row]:
    """Include archived matches so a retired local name blocks cross-project fallback."""
    with _conn() as c:
        return c.execute(
            "SELECT scope, status FROM sessions WHERE name = ?", (name,),
        ).fetchall()


def get_session_scopes() -> set[str]:
    """Known project scopes, including archived sessions, without loading session prompts."""
    with _conn() as c:
        return {row[0] for row in c.execute("SELECT DISTINCT scope FROM sessions WHERE scope <> ''")}


def get_last_turn_map(session_ids: list[str] | None = None) -> dict[str, str]:
    """{session_id: last 'turn ended' log ts} for cache-timer display."""
    with _conn() as c:
        if session_ids is not None:
            # One endpoint lookup per id in the existing partial (session_id, ts)
            # index. MAX(ts) with GROUP BY would walk every historical turn.
            rows = c.execute(
                "SELECT ids.value AS session_id, (SELECT MAX(ts) FROM logs "
                "WHERE session_id=ids.value AND type='status' AND content LIKE 'turn ended%') "
                "AS last_ts FROM json_each(?) AS ids",
                (json.dumps(list(dict.fromkeys(session_ids))),),
            )
            return {row["session_id"]: row["last_ts"] for row in rows if row["last_ts"] is not None}
        rows = c.execute(
            "SELECT session_id, MAX(ts) AS last_ts FROM logs "
            "WHERE type='status' AND content LIKE 'turn ended%' "
            "GROUP BY session_id"
        ).fetchall()
        return {r["session_id"]: r["last_ts"] for r in rows}


def get_last_assistant_log_map(session_ids: list[str] | None = None) -> dict[str, int]:
    """{session_id: max logs.id of non-blank type='text'} for unread orchestrator detection.

    Some runtimes close a silent turn with a whitespace-only text row. There is nothing to
    read in it, so it must not mark a viewed chat as unread.

    Uses per-session ``ORDER BY id DESC LIMIT 1`` over ``idx_logs_session(session_id, id DESC)``
    so SQLite stops at the latest assistant reply instead of scanning every historical
    row per session (``GROUP BY session_id`` with non-indexed ``type='text'`` reads
    hundreds of thousands of table rows across an 8+ GiB ``logs`` table).
    """
    with _conn() as c:
        if session_ids is not None:
            ids = list(dict.fromkeys(sid for sid in session_ids if sid))
        else:
            ids = [
                r["id"]
                for r in c.execute("SELECT id FROM sessions WHERE id <> ''").fetchall()
                if r["id"]
            ]
        if not ids:
            return {}
        result: dict[str, int] = {}
        for sid in ids:
            row = c.execute(
                "SELECT id FROM logs WHERE session_id = ? AND type = 'text' "
                "AND TRIM(content, char(9, 10, 11, 12, 13, 32, 160)) <> '' "
                "ORDER BY id DESC LIMIT 1",
                (sid,),
            ).fetchone()
            if row is not None and row["id"] is not None:
                result[sid] = int(row["id"])
        return result


def delete_session(session_id: str) -> None:
    with _conn() as c:
        c.execute("DELETE FROM sessions WHERE id = ?", (session_id,))


def delete_archived_session(name: str, scope: str) -> None:
    """Free the UNIQUE(name, scope) slot held by an archived row before re-spawn.

    get_session_by_name filters archived out, so the archived row is invisible to
    callers — this deletes it explicitly (name+scope scoped, never name-only).
    """
    with _conn() as c:
        c.execute(
            "DELETE FROM sessions WHERE name=? AND scope=? AND status='archived'",
            (name, scope),
        )


class SessionArchiveConflict(RuntimeError):
    """The session changed after a close path captured its identity."""


def archive_session(session_id: str, *, expected: dict | None = None,
                    preserve_pending_deliveries: bool = False) -> None:
    from app import message_deliveries, tm

    allowed = {
        "name", "scope", "backend_type", "worktree_path", "branch", "task_id",
        "status", "needs_switch", "spawn_repo_path", "spawn_git_common_dir",
    }
    if expected is not None and (not expected or not set(expected) <= allowed):
        raise ValueError("invalid expected session identity")
    with tm.active_runtime().operation():
        with _conn() as c:
            where = "id=?"
            values = [session_id]
            if expected is not None:
                where += " AND " + " AND ".join(f"{key} IS ?" for key in expected)
                values.extend(expected.values())
            if preserve_pending_deliveries:
                c.execute("BEGIN IMMEDIATE")
                pending = c.execute(
                    """SELECT 1 FROM message_deliveries
                       WHERE target_session_id=?
                         AND state IN ('QUEUED','PREPARING','DISPATCHING',
                                       'WAITING_NEXT_TURN','WAITING_QUOTA')
                       LIMIT 1""",
                    (session_id,),
                ).fetchone()
                if pending is not None:
                    raise SessionArchiveConflict("queued delivery prevents retained archive")
                initial_pending = c.execute(
                    """SELECT 1 FROM initial_deliveries
                       WHERE session_id=?
                         AND state IN ('QUEUED','PREPARING','DISPATCHING','WAITING_QUOTA')
                       LIMIT 1""",
                    (session_id,),
                ).fetchone()
                if initial_pending is not None:
                    raise SessionArchiveConflict("initial delivery prevents retained archive")
            cur = c.execute(
                f"UPDATE sessions SET status='archived', finished_at=? WHERE {where}",
                (datetime.now(timezone.utc).isoformat(), *values),
            )
            if expected is not None and cur.rowcount != 1:
                raise SessionArchiveConflict("session identity changed before archive")
            # Одна транзакция с архивацией: между «воркера больше нет» и «его задача
            # пересчитана» не должно существовать окна, в котором задача числится за мёртвым.
            tm.release_session_task_binding(c, session_id)
            # Archive and retirement of unsent work must survive the same crash.
            c.execute("DELETE FROM restart_cut_turns WHERE session_id=?", (session_id,))
            c.execute(
                "DELETE FROM kv WHERE key=? AND json_valid(value) AND json_extract(value,'$.session_id')=?",
                (RESTART_ORCHESTRA_WAKE_KEY, session_id),
            )
            message_deliveries.fail_pending_target(c, session_id, "session_archived")
            if cur.rowcount == 0:
                logger.warning(
                    "UPDATE sessions changed 0 rows: session id=%r not archived", session_id,
                )


def log_id_for_event(connection: sqlite3.Connection, session_id: str, event_id: str) -> int | None:
    """Find the latest matching log in this session. Blank IDs have no identity."""
    if not event_id:
        return None
    # idx_logs_event_id requires the literal nonempty predicate. Unary + keeps
    # the TEXT identity check but prevents a walk of idx_logs_session instead.
    # BETWEEN supplies a bounded fallback when ANALYZE rejects equality.
    return connection.execute(
        """SELECT MAX(rowid) FROM logs WHERE +session_id=:sid AND event_id=:event
             AND event_id <> '' AND event_id BETWEEN :event AND :event""",
        {"sid": session_id, "event": event_id},
    ).fetchone()[0]


def add_log(
    session_id: str,
    ts: datetime,
    type: str,
    content: str,
    event_id: str = "",
    *,
    provenance=None,
    tool_use_id: str | None = None,
    tool_name: str | None = None,
    tool_is_error: bool | None = None,
    tool_raw_input=None,
    invocation_id: str | None = None,
    invocation_seq: int | None = None,
    _connection: sqlite3.Connection | None = None,
) -> int:
    """ИНВАРИАНТ: строки logs неизменяемы — только этот INSERT и оптовый DELETE по
    возрасту в cleanup_old_logs. Ни одного UPDATE. На этом стоит зеркало журнала в
    браузере (#8): сохранённая строка не может стать неверной, только исчезнуть.
    Появится первый UPDATE logs (например, редактирование сообщения) — зеркало начнёт
    врать МОЛЧА; чинить придётся get_logs_sync и клиентское хранилище вместе.

    Здесь же — ЕДИНСТВЕННЫЙ шов маскирования для БД (#224): строки неизменяемы, значит
    замаскировать значение позже уже нельзя. Второй шов, живой SSE, идёт мимо этой функции
    и закрыт в live_broker.publish.
    """
    from app.events import MessageProvenance

    if type == "user_message" and provenance is None:
        raise ValueError("user_message provenance is required")
    if provenance is not None and not isinstance(provenance, MessageProvenance):
        raise TypeError("provenance must be MessageProvenance")
    if provenance is None:
        origin, origin_detail = "unknown", '{"senders":["unknown"]}'
    else:
        origin, origin_detail = provenance.to_storage()
    is_runtime_event = isinstance(event_id, str) and event_id.startswith("rt:")
    insert_verb = "INSERT OR IGNORE" if is_runtime_event else "INSERT"

    def _insert_log() -> int:
        with (nullcontext(_connection) if _connection is not None else _conn()) as c:
            cur = c.execute(
                f"""{insert_verb} INTO logs (
                       session_id, ts, type, content, event_id,
                       tool_use_id, tool_name, tool_is_error, origin, origin_detail, tool_raw_input_json,
                       invocation_id, invocation_seq
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    session_id, ts.isoformat(), type, content, event_id,
                    tool_use_id, tool_name,
                    None if tool_is_error is None else int(tool_is_error),
                    origin, origin_detail,
                    None if tool_raw_input is None else json.dumps(tool_raw_input, ensure_ascii=False),
                    invocation_id, invocation_seq,
                ),
            )
            if is_runtime_event and cur.rowcount == 0:
                existing = log_id_for_event(c, session_id, event_id)
                if existing is not None:
                    return existing
            if cur.rowcount == 1 and type == "user_message" and provenance is not None and provenance.origin == "user":
                _record_owner_message_activity(
                    c, int(cur.lastrowid), session_id, ts, len(content or ""), provenance,
                )
            return int(cur.lastrowid)

    # A borrower must leave both commit and retry to the enclosing transaction.
    if _connection is not None or _journal_retry_owned.get():
        return _insert_log()
    return _run_sqlite_write_with_lock_retry(_insert_log)


def dashboard_voice_enqueue(
    voice_id: str,
    session_id: str,
    session_name: str,
    scope: str,
    path: str,
    content_type: str,
) -> None:
    now = datetime.now(timezone.utc).isoformat()
    with _conn() as c:
        c.execute(
            """INSERT INTO dashboard_voice_transcriptions
               (voice_id, session_id, session_name, scope, path, content_type,
                state, error, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, 'QUEUED', '', ?, ?)""",
            (voice_id, session_id, session_name, scope, path, content_type, now, now),
        )


def dashboard_voice_pending() -> list[dict]:
    with _conn() as c:
        rows = c.execute(
            """SELECT * FROM dashboard_voice_transcriptions
               WHERE state IN ('QUEUED', 'RUNNING') ORDER BY created_at"""
        ).fetchall()
        return [dict(row) for row in rows]


def dashboard_voice_mark_running(voice_id: str) -> None:
    now = datetime.now(timezone.utc).isoformat()
    with _conn() as c:
        c.execute(
            "UPDATE dashboard_voice_transcriptions SET state='RUNNING', updated_at=? WHERE voice_id=?",
            (now, voice_id),
        )


def dashboard_voice_mark_sent(voice_id: str) -> None:
    now = datetime.now(timezone.utc).isoformat()
    with _conn() as c:
        c.execute(
            "UPDATE dashboard_voice_transcriptions SET state='SENT', updated_at=? WHERE voice_id=?",
            (now, voice_id),
        )


def dashboard_voice_mark_failed(voice_id: str, error: str) -> None:
    now = datetime.now(timezone.utc).isoformat()
    with _conn() as c:
        c.execute(
            """UPDATE dashboard_voice_transcriptions
               SET state='FAILED', error=?, updated_at=? WHERE voice_id=?""",
            (error, now, voice_id),
        )


def get_clean_handoff_evidence(session_id: str) -> dict:
    with _conn() as connection:
        task = connection.execute(
            "SELECT content FROM logs WHERE session_id=? AND type='user_message' "
            "AND COALESCE(origin,'') NOT IN ('platform','background_task') ORDER BY id LIMIT 1",
            (session_id,),
        ).fetchone()
        failure = connection.execute(
            "SELECT content FROM logs WHERE session_id=? AND "
            "(type='error' OR (type='tool_result' AND tool_is_error=1)) ORDER BY id DESC LIMIT 1",
            (session_id,),
        ).fetchone()
    return {"original_task": str(task[0])[:6000] if task else "",
            "last_failure": str(failure[0])[:4000] if failure else ""}


def get_recent_chat_logs(session_id: str) -> list[dict]:
    """Read a bounded chat window and any tool call paired across its boundary."""
    from app.chat_history import MAX_MESSAGES

    columns = "id,ts,type,substr(content,1,8000) AS content,length(content) AS content_length,tool_use_id,origin"
    with _conn() as connection:
        connection.execute("BEGIN")
        rows = [dict(row) for row in connection.execute(
            f"SELECT {columns} FROM logs WHERE session_id=? "
            "AND type IN ('user_message','text','tool','tool_result') "
            "AND NOT (type='user_message' AND origin='platform') "
            "ORDER BY id DESC LIMIT ?", (session_id, MAX_MESSAGES),
        )]
        present = {row['tool_use_id'] for row in rows if row['type'] == 'tool'}
        missing = {row['tool_use_id'] for row in rows
                   if row['type'] == 'tool_result' and row['tool_use_id']} - present
        if missing:
            placeholders = ','.join('?' for _ in missing)
            calls = connection.execute(
                f"SELECT {columns} FROM logs WHERE id IN ("
                "SELECT MAX(id) FROM logs WHERE session_id=? AND type='tool' "
                f"AND tool_use_id IN ({placeholders}) AND id<? GROUP BY tool_use_id)",
                (session_id, *sorted(missing), min(row['id'] for row in rows)),
            ).fetchall()
            rows.extend(dict(call) for call in calls)
    return sorted(rows, key=lambda row: row['id'])


def get_history_logs(session_id: str, conn=None) -> tuple[int, list[dict]]:
    """Return one immutable log boundary without the dashboard's 5k row cap."""
    c = conn or _conn()
    try:
        max_id = int(c.execute(
            "SELECT COALESCE(MAX(id), 0) FROM logs WHERE session_id = :session_id",
            {"session_id": session_id},
        ).fetchone()[0])
        rows = c.execute(
            """SELECT * FROM logs
               WHERE session_id = :session_id AND id <= :max_id
               ORDER BY id ASC""",
            {"session_id": session_id, "max_id": max_id},
        ).fetchall()
        return max_id, [_decode_log_provenance(dict(row)) for row in rows]
    finally:
        if conn is None:
            c.close()


_HANDOFF_COLUMNS = (
    "handoff_id", "session_id", "idempotency_key", "status",
    "source_runtime", "source_model", "source_session_id",
    "target_runtime", "target_model", "snapshot_log_id",
    "snapshot_sha256", "packet_json", "packet_sha256", "preferred_mode",
    "confirmed_attempt_no", "failure_code", "created_at", "updated_at",
    "confirmed_at",
)


def _insert_runtime_handoff(c: sqlite3.Connection, record: dict) -> dict:
    existing = c.execute(
        "SELECT * FROM runtime_handoffs WHERE session_id=? AND idempotency_key=?",
        (record["session_id"], record["idempotency_key"]),
    ).fetchone()
    if existing:
        return dict(existing)
    columns = [column for column in _HANDOFF_COLUMNS if column in record]
    placeholders = ", ".join("?" for _ in columns)
    c.execute(
        f"INSERT INTO runtime_handoffs ({', '.join(columns)}) "
        f"VALUES ({placeholders})",
        tuple(record[column] for column in columns),
    )
    return dict(c.execute(
        "SELECT * FROM runtime_handoffs WHERE handoff_id=?",
        (record["handoff_id"],),
    ).fetchone())


def create_runtime_handoff(record: dict) -> dict:
    """Insert an idempotent handoff operation without duplicating its packet."""
    with _conn() as c:
        return _insert_runtime_handoff(c, record)


def prepare_runtime_handoff_snapshot(
    session_id: str,
    idempotency_key: str,
    builder,
) -> tuple[dict | None, object | None]:
    """Freeze logs and create the prepared row under one SQLite write lock.

    ``builder`` receives the current session row, snapshot id, and rows. It returns
    ``(record, side_result)``; ``record=None`` is an ineligible preparation and does
    not create a live operation.
    """
    with _conn() as c:
        c.execute("BEGIN IMMEDIATE")
        existing = c.execute(
            "SELECT * FROM runtime_handoffs WHERE session_id=? AND idempotency_key=?",
            (session_id, idempotency_key),
        ).fetchone()
        if existing:
            return dict(existing), None
        session = c.execute(
            "SELECT * FROM sessions WHERE id=?", (session_id,)
        ).fetchone()
        if not session:
            raise RuntimeError("runtime handoff source session not found")
        snapshot_id, rows = get_history_logs(session_id, conn=c)
        record, side_result = builder(dict(session), snapshot_id, rows)
        if record is None:
            return None, side_result
        return _insert_runtime_handoff(c, record), side_result


def get_runtime_handoff(handoff_id: str) -> dict | None:
    with _conn() as c:
        try:
            row = c.execute(
                "SELECT * FROM runtime_handoffs WHERE handoff_id=?", (handoff_id,)
            ).fetchone()
        except sqlite3.OperationalError as error:
            if "no such table" not in str(error):
                raise
            return None
        return dict(row) if row else None


def list_runtime_handoff_attempts(handoff_id: str) -> list[dict]:
    with _conn() as c:
        rows = c.execute(
            "SELECT * FROM runtime_handoff_attempts WHERE handoff_id=? "
            "ORDER BY attempt_no",
            (handoff_id,),
        ).fetchall()
        return [dict(row) for row in rows]


def list_latest_runtime_handoffs() -> list[dict]:
    """Return the one unfinished operation that can affect each session owner."""
    with _conn() as c:
        try:
            rows = c.execute(
                """SELECT h.*
                   FROM runtime_handoffs AS h
                   JOIN (
                       SELECT session_id, MAX(rowid) AS newest_rowid
                       FROM runtime_handoffs
                       WHERE status IN (
                           'prepared', 'target_staged', 'ingress_validated',
                           'capability_validated', 'source_released',
                           'recovery_required'
                       )
                       GROUP BY session_id
                   ) AS latest ON latest.newest_rowid = h.rowid
                   ORDER BY h.rowid"""
            ).fetchall()
        except sqlite3.OperationalError as error:
            if "no such table" not in str(error):
                raise
            return []
        return [dict(row) for row in rows]


def get_latest_runtime_handoff_for_session(session_id: str) -> dict | None:
    """Return the unfinished operation that owns a session's recovery gate."""
    with _conn() as c:
        try:
            row = c.execute(
                """SELECT * FROM runtime_handoffs
                   WHERE session_id=? AND status IN (
                       'prepared', 'target_staged', 'ingress_validated',
                       'capability_validated', 'source_released',
                       'recovery_required'
                   )
                   ORDER BY rowid DESC LIMIT 1""",
                (session_id,),
            ).fetchone()
        except sqlite3.OperationalError as error:
            if "no such table" not in str(error):
                raise
            return None
        return dict(row) if row else None


def get_confirmed_runtime_handoff_attempt(
    session_id: str,
    target_session_id: str | None,
) -> dict | None:
    """Locate the provider-owned target store for the current confirmed owner."""
    if not target_session_id:
        return None
    with _conn() as c:
        row = c.execute(
            """SELECT a.*, h.target_runtime, h.target_model
               FROM runtime_handoffs AS h
               JOIN runtime_handoff_attempts AS a
                 ON a.handoff_id=h.handoff_id
                AND a.attempt_no=h.confirmed_attempt_no
               WHERE h.session_id=? AND h.status='confirmed'
                 AND a.status='confirmed' AND a.target_session_id=?
               ORDER BY h.rowid DESC LIMIT 1""",
            (session_id, target_session_id),
        ).fetchone()
        return dict(row) if row else None


def retire_runtime_handoff(
    handoff_id: str,
    *,
    status: str,
    failure_code: str,
) -> None:
    """Atomically terminate an operation and retire every allocated target owner."""
    if status not in {"failed", "recovery_required"}:
        raise ValueError("runtime handoff retirement status must be terminal")
    now = datetime.now(timezone.utc).isoformat()
    with _conn() as c:
        c.execute("BEGIN IMMEDIATE")
        changed = c.execute(
            """UPDATE runtime_handoffs
               SET status=?, failure_code=?, updated_at=?
               WHERE handoff_id=?""",
            (status, failure_code, now, handoff_id),
        )
        if changed.rowcount != 1:
            raise RuntimeError("runtime handoff not found")
        c.execute(
            """UPDATE runtime_handoff_attempts
               SET status=CASE WHEN status='confirmed' THEN status ELSE 'retired' END,
                   error_code=COALESCE(error_code, ?),
                   retired_at=COALESCE(retired_at, ?), updated_at=?
               WHERE handoff_id=?""",
            (failure_code, now, now, handoff_id),
        )


def allocate_runtime_handoff_attempt(
    handoff_id: str,
    *,
    mode: str,
    candidate_sha256: str,
    cleanup_locator: str,
) -> dict:
    """Persist the cleanup owner before an external target can be created."""
    now = datetime.now(timezone.utc).isoformat()
    with _conn() as c:
        c.execute("BEGIN IMMEDIATE")
        row = c.execute(
            "SELECT COALESCE(MAX(attempt_no), 0) FROM runtime_handoff_attempts "
            "WHERE handoff_id=?",
            (handoff_id,),
        ).fetchone()
        attempt_no = int(row[0]) + 1
        if attempt_no > 2:
            raise RuntimeError("runtime handoff fallback exhausted")
        c.execute(
            """INSERT INTO runtime_handoff_attempts
               (handoff_id, attempt_no, mode, status, cleanup_locator,
                candidate_sha256, created_at, updated_at)
               VALUES (?, ?, ?, 'allocated', ?, ?, ?, ?)""",
            (
                handoff_id, attempt_no, mode, cleanup_locator,
                candidate_sha256, now, now,
            ),
        )
        return dict(c.execute(
            "SELECT * FROM runtime_handoff_attempts "
            "WHERE handoff_id=? AND attempt_no=?",
            (handoff_id, attempt_no),
        ).fetchone())


def update_runtime_handoff_attempt(
    handoff_id: str,
    attempt_no: int,
    *,
    status: str,
    target_session_id: str | None = None,
    preflight_json: str | None = None,
    ingress_json: str | None = None,
    capability_json: str | None = None,
    error_code: str | None = None,
    retired_at: str | None = None,
) -> None:
    now = datetime.now(timezone.utc).isoformat()
    with _conn() as c:
        cur = c.execute(
            """UPDATE runtime_handoff_attempts SET
                   status=?, target_session_id=COALESCE(?, target_session_id),
                   preflight_json=COALESCE(?, preflight_json),
                   ingress_json=COALESCE(?, ingress_json),
                   capability_json=COALESCE(?, capability_json),
                   error_code=COALESCE(?, error_code),
                   retired_at=COALESCE(?, retired_at), updated_at=?
               WHERE handoff_id=? AND attempt_no=?""",
            (
                status, target_session_id, preflight_json, ingress_json,
                capability_json, error_code, retired_at, now,
                handoff_id, attempt_no,
            ),
        )
        if cur.rowcount != 1:
            raise RuntimeError("runtime handoff attempt not found")


def update_runtime_handoff_status(
    handoff_id: str, status: str, *, failure_code: str | None = None
) -> None:
    with _conn() as c:
        cur = c.execute(
            "UPDATE runtime_handoffs SET status=?, failure_code=?, updated_at=? "
            "WHERE handoff_id=?",
            (
                status, failure_code, datetime.now(timezone.utc).isoformat(),
                handoff_id,
            ),
        )
        if cur.rowcount != 1:
            raise RuntimeError("runtime handoff not found")


def confirm_runtime_handoff(
    *,
    handoff_id: str,
    attempt_no: int,
    expected_source: dict,
    target_session_id: str,
) -> None:
    """Commit target ownership and the operation ledger in one transaction."""
    now = datetime.now(timezone.utc).isoformat()
    with _conn() as c:
        c.execute("BEGIN IMMEDIATE")
        handoff = c.execute(
            "SELECT * FROM runtime_handoffs WHERE handoff_id=?", (handoff_id,)
        ).fetchone()
        if not handoff:
            raise RuntimeError("runtime handoff not found")
        session = c.execute(
            "SELECT model, session_id, backend_type FROM sessions WHERE id=?",
            (handoff["session_id"],),
        ).fetchone()
        actual_source = {
            "runtime": session["backend_type"],
            "model": session["model"],
            "session_id": session["session_id"],
        } if session else None
        if actual_source != expected_source:
            raise RuntimeError("runtime handoff source changed before confirmation")
        if handoff["status"] != "source_released":
            raise RuntimeError("runtime handoff source was not released")
        attempt = c.execute(
            "SELECT * FROM runtime_handoff_attempts "
            "WHERE handoff_id=? AND attempt_no=?",
            (handoff_id, attempt_no),
        ).fetchone()
        if not attempt or attempt["status"] != "capability_validated":
            raise RuntimeError("runtime handoff attempt was not capability validated")
        expected_candidate_sha256 = handoff["packet_sha256"]
        if attempt["mode"] in {"packet_delta", "fallback_packet"}:
            # The delivered candidate is a projection of the ledger packet, so its hash
            # is recomputed here rather than read from the attempt it must verify. The
            # projection is unconditional in `_stage_runtime_handoff_target`, so it must
            # be unconditional here too: a ledger packet the staging step still projects
            # but this one skips would fail confirmation after the source was released.
            from app.runtime_history import (
                build_runtime_delivery_packet,
                build_runtime_packet_fallback,
            )

            packet = build_runtime_delivery_packet(json.loads(handoff["packet_json"]))
            if attempt["mode"] == "fallback_packet":
                packet = build_runtime_packet_fallback(packet)
            expected_candidate_sha256 = packet["integrity"]["canonical_sha256"]
        if attempt["candidate_sha256"] != expected_candidate_sha256:
            raise RuntimeError("runtime handoff attempt hash mismatch")
        if not target_session_id or attempt["target_session_id"] != target_session_id:
            raise RuntimeError("runtime handoff target session mismatch")
        c.execute(
            "UPDATE sessions SET model=?, session_id=?, backend_type=?, "
            "runtime_handoff='', history_import_source=NULL WHERE id=?",
            (
                handoff["target_model"], target_session_id,
                handoff["target_runtime"], handoff["session_id"],
            ),
        )
        c.execute(
            "UPDATE runtime_handoffs SET status='confirmed', "
            "confirmed_attempt_no=?, confirmed_at=?, updated_at=? "
            "WHERE handoff_id=?",
            (attempt_no, now, now, handoff_id),
        )
        c.execute(
            "UPDATE runtime_handoff_attempts SET status='confirmed', updated_at=? "
            "WHERE handoff_id=? AND attempt_no=?",
            (now, handoff_id, attempt_no),
        )


# Sub-agent telemetry columns that upsert may set. Text cols use NULLIF-COALESCE
# (empty from a progress event must NOT wipe a value set by start/end). Numeric
# cols take the incoming value when > 0 (TaskUsage is cumulative → latest wins,
# never summed — session total already counts subagents, see backend_claude).
_SA_TEXT = ("sdk_session_id", "tool_use_id", "description", "task_type",
            "status", "last_tool_name", "output_file", "summary", "raw_json", "ended_at")
_SA_NUM = ("total_tokens", "tool_uses", "duration_ms")


def subagent_upsert(session_id: str, task_id: str, **fields) -> None:
    """Insert or update one sub-agent row (keyed by session_id+task_id).

    start creates the row; progress/end update only the fields they carry.
    Empty text / zero numbers never overwrite an existing value.
    Explicit starts keep the earliest known lifecycle timestamp.
    """
    started_at = fields.get("started_at") or datetime.now(timezone.utc).isoformat()
    cols = ["session_id", "task_id", "started_at"]
    vals = [session_id, task_id, started_at]
    updates = [
        "started_at=CASE WHEN julianday(excluded.started_at) < "
        "julianday(subagents.started_at) THEN excluded.started_at "
        "ELSE subagents.started_at END"
    ]
    for k in _SA_TEXT:
        if k in fields and fields[k] is not None:
            cols.append(k); vals.append(fields[k])
            updates.append(f"{k}=COALESCE(NULLIF(excluded.{k}, ''), subagents.{k})")
    for k in _SA_NUM:
        if k in fields and fields[k]:
            cols.append(k); vals.append(int(fields[k]))
            updates.append(f"{k}=MAX(excluded.{k}, subagents.{k})")
    if fields.get("ended_at") and not fields.get("duration_ms"):
        # local_bash notifications carry no TaskUsage. Preserve SDK duration
        # when present; otherwise derive wall time from the persisted lifecycle.
        updates.append(
            "duration_ms=CASE WHEN subagents.duration_ms > 0 "
            "THEN subagents.duration_ms ELSE MAX(0, CAST("
            "(julianday(excluded.ended_at) - julianday(subagents.started_at)) "
            "* 86400000 AS INTEGER)) END"
        )
    placeholders = ", ".join("?" for _ in cols)
    set_clause = ", ".join(updates) if updates else "task_id=task_id"
    with _conn() as c:
        c.execute(
            f"INSERT INTO subagents ({', '.join(cols)}) VALUES ({placeholders}) "
            f"ON CONFLICT(session_id, task_id) DO UPDATE SET {set_clause}",
            vals,
        )


def get_subagents(session_id: str) -> list[dict]:
    with _conn() as c:
        rows = c.execute(
            "SELECT * FROM subagents WHERE session_id = ? ORDER BY started_at ASC",
            (session_id,),
        ).fetchall()
        return [dict(r) for r in rows]


def get_subagent(session_id: str, task_id: str) -> dict | None:
    with _conn() as c:
        row = c.execute(
            "SELECT * FROM subagents WHERE session_id = ? AND task_id = ?",
            (session_id, task_id),
        ).fetchone()
        return dict(row) if row else None


def _decode_log_provenance(row: dict) -> dict:
    from app.events import MessageProvenance

    if not isinstance(row.get("origin"), str) or not row["origin"]:
        raise ValueError("stored log provenance origin is missing")
    if "origin_detail" not in row:
        raise ValueError("stored log provenance detail is missing")
    provenance = MessageProvenance.from_storage(
        row["origin"], row["origin_detail"],
    )
    raw_input = row.pop("tool_raw_input_json", None)
    if raw_input is not None:
        row["raw_input"] = json.loads(raw_input)
    return {
        **row,
        "origin": provenance.origin,
        "origin_detail": provenance.detail(),
    }


def get_logs_forward(session_id: str, after_id: int = 0, limit: int = 100, conn=None) -> list[dict]:
    """Cursor scan, including an empty-journal cursor of zero. get_logs retains tail semantics."""
    c = conn or _conn()
    try:
        rows = c.execute(
            "SELECT * FROM logs WHERE session_id = ? AND id > ? ORDER BY id ASC LIMIT ?",
            (session_id, after_id, limit),
        ).fetchall()
        return [_decode_log_provenance(dict(r)) for r in rows]
    finally:
        if conn is None:
            c.close()


def get_last_log_id(session_id: str, conn=None) -> int:
    """Return latest logs.id for a session using idx_logs_session without reading row payloads."""
    c = conn or _conn()
    try:
        row = c.execute(
            "SELECT COALESCE(MAX(id), 0) FROM logs WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        return int(row[0]) if row and row[0] is not None else 0
    finally:
        if conn is None:
            c.close()


def get_logs(session_id: str, after_id: int = 0, limit: int = 5000, conn=None) -> list[dict]:
    if after_id > 0:
        return get_logs_forward(session_id, after_id=after_id, limit=limit, conn=conn)
    c = conn or _conn()
    try:
        rows = c.execute(
            "SELECT * FROM logs WHERE session_id = ? ORDER BY id DESC LIMIT ?",
            (session_id, limit),
        ).fetchall()
        return [_decode_log_provenance(dict(r)) for r in reversed(rows)]
    finally:
        if conn is None:
            c.close()


def _tail_id(session_id: str, *, conn):
    return get_last_log_id(session_id, conn=conn)


# A page reader may also provide a cheap cursor without loading any rows.
get_logs.tail_id = _tail_id


def log_stream_cursor(reader, session_id: str, *, conn) -> int:
    tail = getattr(reader, "tail_id", None)
    if tail is not None:
        return tail(session_id, conn=conn)
    page = reader(session_id, after_id=0, conn=conn)
    return page[-1]["id"] if page else 0


def get_compact_segment(session_id: str, tool_cap: int = 4000) -> list[dict]:
    """Речь и инструменты сессии от последней преамбулы компакта (включительно) до конца.

    Это то, что было в контексте модели к моменту компакта: прежняя сводка плюс всё
    после неё. Результаты инструментов режутся в SQL — одна строка бывает на мегабайты
    base64, и тащить её в память ради агентного аудита незачем.
    """
    with _conn() as c:
        row = c.execute(
            "SELECT MAX(id) FROM logs WHERE session_id = ? AND type = 'user_message' "
            "AND content LIKE '[PREVIOUS CONTEXT SUMMARY%'",
            (session_id,),
        ).fetchone()
        start = row[0] or 0
        rows = c.execute(
            "SELECT id, ts, type, tool_name, tool_is_error, origin, origin_detail, "
            "CASE WHEN type IN ('tool', 'tool_result') THEN substr(content, 1, ?) "
            "ELSE content END AS content "
            "FROM logs WHERE session_id = ? AND id >= ? "
            "AND type IN ('user_message', 'text', 'tool', 'tool_result') ORDER BY id",
            (tool_cap, session_id, start),
        ).fetchall()
        return [dict(r) for r in rows]


def get_log(log_id: int) -> dict | None:
    """Одна строка журнала целиком, без потолка — за ней приходят по кнопке «загрузить
    целиком», когда обрезанного текста не хватило (#74)."""
    with _conn() as c:
        row = c.execute("SELECT * FROM logs WHERE id = ?", (log_id,)).fetchone()
        return _decode_log_provenance(dict(row)) if row else None


def get_logs_before(session_id: str, before_id: int, limit: int = 500, max_bytes: int = 0,
                    cap: int = 0) -> list[dict]:
    """Страница истории НАЗАД от before_id.

    ``max_bytes > 0`` — потолок на суммарный content ответа (#72). Считать порцию строками
    недостаточно: 25 строк в разных чатах дают от 5.2 до 46.6 КБ gzip, а канал юзера рвёт
    крупные ответы. Первая строка отдаётся всегда, даже если одна перебирает бюджет: иначе
    жирная строка даёт пустой ответ, и клиентский добор зациклится, ни разу не сдвинувшись.

    ``cap > 0`` — потолок на ОДНУ строку, тот же механизм, что у зеркала (#74). Без него
    бюджет выше бессилен против одиночного base64-блоба: у seo-cro такая строка едет одна
    на 507 КБ. Обрезанная строка помечается ``trunc`` и в чате получает видимый маркер.
    """
    with _conn() as c:
        rows = c.execute(
            "SELECT * FROM logs WHERE session_id = ? AND id < ? ORDER BY id DESC LIMIT ?",
            (session_id, before_id, limit),
        ).fetchall()
        out, used = [], 0
        for r in rows:
            # Сперва потолок, потом бюджет: бюджет обязан считать то, что реально поедет,
            # иначе жирная строка съедает его целиком, будучи обрезанной до килобайта.
            decoded = _decode_log_provenance(dict(r))
            d = _cap_content(decoded, cap) if cap else decoded
            size = len((d.get("content") or "").encode())
            if max_bytes and out and used + size > max_bytes:
                break
            out.append(d)
            used += size
        return list(reversed(out))


LOG_SEARCH_SCAN_LIMIT = 10_000
LOG_SEARCH_TEXT_CAP = 200_000
LOG_SEARCH_PATTERN_CAP = 200
# Conversation only: tool/tool_result are 65% of rows and ~all of the bytes, so scanning
# them by default shrank the 10k-row window to 1-3 days.
LOG_SEARCH_DEFAULT_KINDS = ("user_message", "text")
LOG_SEARCH_KINDS = frozenset({
    "user_message", "text", "tool", "tool_result", "thinking", "status", "system", "error",
    "warning", "policy_violation", "provider_limit", "compact_event", "subagent_start",
    "subagent_progress", "subagent_end", "checklist_update", "checklist_reminder",
})
_REGEX_META = re.compile(r"[\\^$.*+?()\[\]{}|]")
# A quantified group that is itself quantified, e.g. (a+)+ or (a|aa)*: exponential backtracking.
_NESTED_QUANTIFIER = re.compile(r"[+*}]\)?[+*{]|\)[+*{]")


def parse_log_kinds(kinds: str | None) -> tuple[str, ...] | None:
    """Comma-separated log types -> tuple; None means every type; ValueError on unknown."""
    if kinds is None or not kinds.strip():
        return LOG_SEARCH_DEFAULT_KINDS
    items = tuple(dict.fromkeys(k.strip() for k in kinds.split(",") if k.strip()))
    if items == ("all",):
        return None
    unknown = [k for k in items if k not in LOG_SEARCH_KINDS]
    if unknown:
        raise ValueError(
            f"unknown kinds: {', '.join(unknown[:5])}. "
            f"Allowed: {', '.join(sorted(LOG_SEARCH_KINDS))}. Use all alone."
        )
    return items


def _log_matcher(query: str):
    """Return text -> (start, end) | None for a case-insensitive query.

    Plain text keeps casefold matching (ß/ss, İ). A query with regex syntax is compiled
    with IGNORECASE; a syntax error or a nested-quantifier shape falls back to the
    literal substring, so a pattern can neither crash nor stall the search.
    """
    if _REGEX_META.search(query):
        pattern = None
        if len(query) <= LOG_SEARCH_PATTERN_CAP and not _NESTED_QUANTIFIER.search(query):
            try:
                pattern = re.compile(query, re.IGNORECASE)
            except re.error:
                pattern = None
        if pattern is None:
            pattern = re.compile(re.escape(query[:LOG_SEARCH_PATTERN_CAP]), re.IGNORECASE)

        def regex_match(text: str):
            m = pattern.search(text[:LOG_SEARCH_TEXT_CAP])
            return (m.start(), m.end()) if m and m.end() > m.start() else None
        return regex_match

    needle = query.casefold()

    def literal_match(content: str):
        folded = content.casefold()
        at = folded.find(needle)
        if at < 0:
            return None
        # casefold may expand characters (ß → ss, İ → i + combining dot).
        # Convert folded offsets back before slicing the original transcript.
        match_end = at + len(needle)
        if len(folded) != len(content):
            offset = 0
            for index, char in enumerate(content):
                next_offset = offset + len(char.casefold())
                if offset <= at < next_offset:
                    original_at = index
                if next_offset >= match_end:
                    return original_at, index + 1
                offset = next_offset
        return at, match_end
    return literal_match


def _next_log_in_range(c, date_from, before):
    """Return the newest remaining ID across projects and the number of eligible UTC days.

    Step between distinct days with idx_logs_day, then seek within each day's
    rowids. A lower ID can have a much later timestamp, even a future date.
    """
    return c.execute(
        """WITH RECURSIVE days(day) AS (
               SELECT min(date(ts)) FROM logs WHERE date(ts) >= date(?)
               UNION ALL
               SELECT (SELECT min(date(ts)) FROM logs WHERE date(ts) > days.day)
               FROM days WHERE day IS NOT NULL
           )
           SELECT max((SELECT id FROM logs WHERE date(ts) = days.day AND id < ?
                       ORDER BY id DESC LIMIT 1)), count(day)
           FROM days""",
        (date_from, before),
    ).fetchone()


def _scoped_log_candidates(c, scope, date_from, kind_list):
    """Merge session-index walks by descending ID. Keep payloads out of the merge."""
    scope_filter = " WHERE s.scope = ?" if scope is not None else ""
    scope_args = (scope,) if scope is not None else ()
    recent = "date(l.ts) >= date(?)" if date_from else "1"
    kinds = "1" if kind_list is None else "l.type IN (%s)" % ",".join("?" * len(kind_list))
    params = ([date_from] if date_from else []) + list(kind_list or ())

    many_sessions = c.execute(
        "SELECT 1 FROM sessions s" + scope_filter + " LIMIT 1 OFFSET 63", scope_args,
    ).fetchone()
    if scope is None and many_sessions:
        # All projects can use one ordered walk regardless of session count.
        # Exclude orphan logs as the sessions join does on the other paths.
        heads = [(None, (1 << 63) - 1)]
        source = "NOT INDEXED WHERE EXISTS (SELECT 1 FROM sessions s WHERE s.id = l.session_id)"
    else:
        # A short rowid walk can satisfy the result limit before probing many
        # session indexes. Count raw rows, including foreign and old ones.
        before = None
        if many_sessions:
            prefix = c.execute(
                f"""SELECT l.id, {recent}, {kinds},
                           EXISTS (SELECT 1 FROM sessions s WHERE s.id = l.session_id AND s.scope = ?)
                    FROM logs l NOT INDEXED ORDER BY l.id DESC LIMIT 64""",
                (*params, scope),
            )
            for row in prefix:
                before = row[0]
                if row[1] and row[2] and row[3]:
                    yield row
            if before is None:
                return

        # Resolve one index-only head per session. Finding the first *filtered*
        # row per session here could exhaust old histories before the first hit.
        bound = " AND id < ?" if before is not None else ""
        heads = c.execute(
            f"""SELECT s.id, (SELECT id FROM logs WHERE session_id = s.id {bound}
                              ORDER BY id DESC LIMIT 1)
                FROM sessions s""" + scope_filter,
            (before, *scope_args) if before is not None else scope_args,
        )
        source = "WHERE l.session_id = ?"

    sql = f"""SELECT l.id, {recent}, {kinds} FROM logs l {source}
              AND l.id <= ? ORDER BY l.id DESC LIMIT ?"""
    ceiling = None

    def stream(session_id, head):
        # Merge a pointer first. Page metadata only when this session reaches
        # the front, without retaining an open SQLite cursor per session.
        yield head, None
        args = [*params, session_id] if session_id is not None else params
        size = 1
        while True:
            if ceiling is not None:
                head = min(head, ceiling)
            rows = c.execute(sql, (*args, head, size)).fetchall()
            for row in rows:
                if ceiling is not None and row[0] > ceiling:
                    head = ceiling
                    break
                yield row[0], row
            else:
                if len(rows) < size or rows[-1][0] == -(1 << 63):
                    return
                head = rows[-1][0] - 1
                size = min(size * 4, 64)

    probe_after = 16
    missed = 0
    streams = (stream(sid, head) for sid, head in heads if head is not None)
    for log_id, row in heapq.merge(*streams, key=lambda pair: pair[0], reverse=True):
        if row is None or (ceiling is not None and log_id > ceiling):
            continue
        if row[1]:
            missed = 0
            if row[2]:
                yield row
        else:
            # Stay on the ordered walk for dense ranges and early matches. After
            # a run of old rows, skip the gap in every session using a safe ID
            # ceiling from the day index, without assuming timestamp order.
            missed += 1
            if missed == probe_after:
                ceiling, days = _next_log_in_range(c, date_from, log_id)
                if ceiling is None:
                    return
                # Amortize repeated probes if a wide date range is interleaved
                # with older rows. Each probe costs one seek per distinct day.
                probe_after = max(16, days)
                missed = 0


def _log_search_candidates(c, scope, agent, date_from, date_to, kind_list):
    if not agent and not date_to and (scope is not None or date_from):
        return _scoped_log_candidates(c, scope, date_from, kind_list)

    clauses = []
    params: list[object] = []
    single_day = bool(date_from) and date_from == date_to
    exact_session = scope is not None and bool(agent)
    if exact_session:
        # UNIQUE(name, scope) identifies at most one session. Resolve it once,
        # rather than walking other projects' logs before applying visibility.
        clauses.append("l.session_id = (SELECT id FROM sessions WHERE scope = ? AND name = ?)")
        params.extend((scope, agent))
    elif scope is not None:
        clauses.append("s.scope = ?")
        params.append(scope)
    if agent and not exact_session:
        clauses.append("s.name = ?")
        params.append(agent)
    # Keep both indexes eligible for one day. ANALYZE may find that the day
    # covers the entire table, or that it's a tiny slice of a long session.
    # For ranges, unary + keeps the session index's descending ID order.
    day = "+date(l.ts)" if exact_session and not single_day else "date(l.ts)"
    if single_day:
        # Equality on the expression index also supplies descending rowid order.
        # Two range predicates make SQLite sort even for a single UTC day.
        clauses.append(f"{day} = date(?)")
        params.append(date_from)
    elif date_from:
        clauses.append(f"{day} >= date(?)")
        params.append(date_from)
    if date_to and date_to != date_from:
        clauses.append(f"{day} <= date(?)")
        params.append(date_to)
    if kind_list is not None:
        clauses.append("l.type IN (%s)" % ",".join("?" * len(kind_list)))
        params.extend(kind_list)
    where = " AND ".join(clauses) or "1"
    tables = "logs AS l" if exact_session else "logs AS l CROSS JOIN sessions AS s"
    if not exact_session:
        where = "s.id = l.session_id AND " + where
    return iter(c.execute(
        f"""SELECT l.id
            FROM {tables}
            WHERE {where}
            ORDER BY l.id DESC LIMIT ?""",
        (*params, LOG_SEARCH_SCAN_LIMIT + 1),
    ))


def search_logs(query: str, *, scope: str | None, agent: str | None = None,
                date_from: str | None = None, date_to: str | None = None,
                limit: int = 20, kinds: str | None = None) -> dict:
    """Search a bounded newest-first slice of project logs, including voice transcripts.

    Only conversation (user_message, text) is scanned unless ``kinds`` names other log types.
    The query is a case-insensitive regex (``a|b`` alternatives); regex matching looks at the
    first LOG_SEARCH_TEXT_CAP characters of each row, plain text at the whole row.
    """
    kind_list = parse_log_kinds(kinds)
    match = _log_matcher(query)
    results = []
    scanned = 0
    oldest_scanned = None
    # Keep payloads out of any range-query sorter. Load only the bounded ids, then
    # fetch content on demand so an early result limit never materializes old blobs.
    # One explicit read transaction keeps both phases in the same WAL snapshot.
    with _conn() as c:
        c.execute("BEGIN")
        candidates = _log_search_candidates(c, scope, agent, date_from, date_to, kind_list)
        while scanned < LOG_SEARCH_SCAN_LIMIT and (candidate := next(candidates, None)) is not None:
            row = c.execute(
                """SELECT l.id, l.ts, l.type, l.content, l.origin,
                          s.name AS agent, s.scope AS project
                   FROM logs AS l JOIN sessions AS s ON s.id = l.session_id
                   WHERE l.id = ?""",
                (candidate["id"],),
            ).fetchone()
            scanned += 1
            oldest_scanned = row["ts"]
            content = str(row["content"] or "")
            found = match(content)
            if found is None:
                continue
            at, match_end = found
            start = max(0, at - 120)
            end = min(len(content), match_end + 180)
            snippet = ("…" if start else "") + content[start:end] + ("…" if end < len(content) else "")
            log_type = row["type"]
            if log_type == "user_message" and row["origin"] == "agent":
                kind = "agent message"
            elif log_type == "user_message":
                kind = "user message"
            elif log_type == "text":
                kind = "assistant text"
            else:
                kind = "tool"
            results.append({
                "id": row["id"], "timestamp": row["ts"], "agent": row["agent"],
                "project": row["project"], "type": kind, "snippet": snippet,
            })
            if len(results) >= limit:
                break
        scan_truncated = scanned == LOG_SEARCH_SCAN_LIMIT and next(candidates, None) is not None
    return {
        "results": results,
        "scanned": scanned,
        "scan_truncated": scan_truncated,
        "oldest_scanned": oldest_scanned,
        "limit": limit,
        "result_limit_reached": len(results) == limit,
    }


def get_log_context(log_id: int, *, scope: str | None, before: int = 5,
                    after: int = 5) -> list[dict] | None:
    with _conn() as c:
        owner = c.execute(
            "SELECT l.session_id FROM logs AS l JOIN sessions AS s ON s.id=l.session_id "
            "WHERE l.id=? AND (? IS NULL OR s.scope=?)",
            (log_id, scope, scope),
        ).fetchone()
        if not owner:
            return None
        session_id = owner["session_id"]
        pivot = c.execute("SELECT * FROM logs WHERE id=?", (log_id,)).fetchone()
        if not pivot:
            return None
        prior = c.execute(
            "SELECT * FROM logs WHERE session_id=? AND id<? ORDER BY id DESC LIMIT ?",
            (session_id, log_id, before),
        ).fetchall()
        following = c.execute(
            "SELECT * FROM logs WHERE session_id=? AND id>? ORDER BY id LIMIT ?",
            (session_id, log_id, after),
        ).fetchall()
        return [
            *[_decode_log_provenance(dict(row)) for row in reversed(prior)],
            _decode_log_provenance(dict(pivot)),
            *[_decode_log_provenance(dict(row)) for row in following],
        ]


_SYNC_COLS = (
    "id, session_id, ts, type, content, event_id, "
    "tool_use_id, tool_name, tool_is_error, origin, origin_detail, tool_raw_input_json"
)


def _project_image_generation_result(row: dict, cap: int) -> dict | None:
    """Return the useful, bounded part of a persisted ImageGeneration result.

    The PNG already lives at ``saved_path``. Shipping its multi-megabyte base64 field in
    dashboard history both blows the row cap and cuts off the path/prompt stored after it.
    """
    if row.get("type") != "tool_result" or row.get("tool_name") != "ImageGeneration":
        return None
    source = row.get("content") or ""
    try:
        data = json.loads(source)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(data, dict) or not any(
        key in data for key in ("saved_path", "revised_prompt", "status")
    ):
        return None

    projected = {
        "status": str(data.get("status") or ""),
        "saved_path": str(data.get("saved_path") or ""),
        "revised_prompt": str(data.get("revised_prompt") or ""),
    }
    encoded = json.dumps(projected, ensure_ascii=False, separators=(",", ":"))
    if cap and len(encoded.encode()) > cap:
        # Keep valid JSON and the path even when an abnormal revised prompt alone exceeds
        # the row cap. The ordinary byte-prefix truncation would make JSON unparsable again.
        prompt = projected["revised_prompt"].encode()
        projected["revised_prompt"] = ""
        base_size = len(json.dumps(
            projected, ensure_ascii=False, separators=(",", ":"),
        ).encode())
        available = max(0, cap - base_size)
        projected["revised_prompt"] = prompt[:available].decode(errors="ignore")
        encoded = json.dumps(projected, ensure_ascii=False, separators=(",", ":"))
    if cap and len(encoded.encode()) > cap:
        return None

    row["content"] = encoded
    row["projection"] = "image_generation"
    row["source_bytes"] = len(source.encode())
    row.pop("trunc", None)
    return row


def _cap_content(row: dict, cap: int) -> dict:
    """Обрезать content до cap БАЙТ (не символов) и пометить обрезку.

    Байты, а не символы: бюджет клиентского зеркала считается в байтах, а кириллица
    в UTF-8 даёт 2 байта на символ — по символам потолок уехал бы вдвое. Срез может
    разрубить символ пополам, поэтому errors="ignore".
    """
    projected = _project_image_generation_result(row, cap)
    if projected is not None:
        return projected
    raw = (row.get("content") or "").encode()
    if len(raw) <= cap:
        return row
    if row.get("type") == "compact_event":
        try:
            event = json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError):
            event = None
        content_field = (
            "content" if isinstance(event, dict) and isinstance(event.get("content"), str)
            else "summary" if isinstance(event, dict) and isinstance(event.get("summary"), str)
            else ""
        )
        if isinstance(event, dict) and content_field:
            source = event[content_field].encode()
            event["content_truncated_bytes"] = len(source)
            keep = max(
                0,
                cap - len(json.dumps({**event, content_field: ""}, ensure_ascii=False).encode()) - 8,
            )
            while True:
                event[content_field] = source[:keep].decode(errors="ignore") + "…"
                encoded = json.dumps(event, ensure_ascii=False).encode()
                if len(encoded) <= cap or keep == 0:
                    break
                keep //= 2
            event["content_truncated_bytes"] = max(
                0, len(source) - len(event[content_field].encode()),
            )
            encoded = json.dumps(event, ensure_ascii=False).encode()
            row["content"] = encoded.decode()
            return row
    if row.get("type") in {"tool", "tool_update"}:
        src_text = row.get("content") or ""
        head, sep, tail = src_text.partition(":")
        raw_obj = row.get("raw_input") if isinstance(row.get("raw_input"), dict) else None
        if raw_obj is None and sep and tail.strip().startswith("{"):
            try:
                parsed = json.loads(tail)
                if isinstance(parsed, dict):
                    raw_obj = parsed
            except (json.JSONDecodeError, TypeError):
                raw_obj = None
        if isinstance(raw_obj, dict):
            projected = {}
            for k, v in raw_obj.items():
                if isinstance(v, str) and len(v) > 256:
                    projected[k] = v[:256] + "…"
                else:
                    projected[k] = v
            encoded_obj = json.dumps(projected, ensure_ascii=False, separators=(",", ":"))
            if len(encoded_obj.encode()) > max(128, cap - 64):
                projected = {k: (v[:48] + "…" if isinstance(v, str) and len(v) > 48 else v) for k, v in list(raw_obj.items())[:8]}
                encoded_obj = json.dumps(projected, ensure_ascii=False, separators=(",", ":"))
            prefix = f"{head}: " if sep else ""
            row["content"] = prefix + encoded_obj
            row["raw_input"] = projected
            row["projection"] = "tool_args"
            row["trunc"] = len(raw)
            return row
    row["content"] = raw[:cap].decode(errors="ignore")
    row["trunc"] = len(raw)  # исходная длина в байтах — её показывает кнопка «загрузить целиком»
    return row


def get_logs_sync(after_id: int = 0, tail: int = 20, cap: int = 16384) -> dict:
    """Журнал всех сессий всех проектов одним ответом — для зеркала в браузере.

    after_id == 0 — холодный старт: последние ``tail`` строк на каждую сессию.
    ``tail == 0`` — только карта сессий и отметка, без единой строки журнала: зеркало
    наполняется тем, что юзер реально открыл (#72). Раньше клиент просил tail=20 на все
    сессии и получал 145 КБ по проводу ради строк, из которых рисовалось ~5%.
    after_id > 0  — инкремент: всё, что появилось после этой отметки.

    ``live_sessions`` — полный список сессий БЕЗ фильтров, по ``{id, name, scope}``.
    Логи висят на sessions(id) с ON DELETE CASCADE (и foreign_keys=ON), поэтому
    удалённая сессия уносит свой журнал, и клиент обязан это повторить. Отсюда же
    требование к вызывающему: пустой список означает сбой, а не «сессий нет» — по нему
    нельзя вычищать зеркало.

    Имя и scope нужны не для красоты: после F5 браузер знает, какого агента показывать,
    но не знает его session_id, а логи ключуются именно по нему. Сохранённая карта
    имя+scope → id даёт показать историю до первого сетевого ответа.
    """
    with _conn() as c:
        max_log_id = c.execute("SELECT COALESCE(MAX(id), 0) FROM logs").fetchone()[0]
        live = [{"id": r["id"], "name": r["name"], "scope": r["scope"]}
                for r in c.execute("SELECT id, name, scope FROM sessions")]
        if after_id > 0:
            rows = c.execute(
                f"SELECT {_SYNC_COLS} FROM logs WHERE id > ? ORDER BY id ASC",
                (after_id,),
            ).fetchall()
        elif tail == 0:
            rows = []
        else:
            rows = c.execute(
                f"""WITH ranked AS (
                        SELECT {_SYNC_COLS},
                               ROW_NUMBER() OVER (PARTITION BY session_id ORDER BY id DESC) rn
                        FROM logs
                    )
                    SELECT {_SYNC_COLS} FROM ranked WHERE rn <= ? ORDER BY id ASC""",
                (tail,),
            ).fetchall()
        return {
            "max_log_id": max_log_id,
            "live_sessions": live,
            "logs": [
                _cap_content(_decode_log_provenance(dict(r)), cap) for r in rows
            ],
        }


def get_stats(scope: str | None = None) -> dict:
    with _conn() as c:
        where = "WHERE scope = ?" if scope else ""
        params = (scope,) if scope else ()
        total = c.execute(f"SELECT COUNT(*) FROM sessions {where}", params).fetchone()[0]
        active = c.execute(
            f"SELECT COUNT(*) FROM sessions {where + ' AND ' if where else 'WHERE '}"
            "status IN ('running', 'starting')",
            params,
        ).fetchone()[0]
        archived = c.execute(
            f"SELECT COUNT(*) FROM sessions {where + ' AND ' if where else 'WHERE '}"
            "status = 'archived'",
            params,
        ).fetchone()[0]
        cost = c.execute(
            f"SELECT COALESCE(SUM(cost_usd), 0) FROM sessions {where}", params
        ).fetchone()[0]
        agg = c.execute(
            f"""SELECT COALESCE(SUM(total_turns), 0),
                       COALESCE(SUM(total_input_tokens), 0),
                       COALESCE(SUM(total_output_tokens), 0),
                       COALESCE(SUM(total_tool_calls), 0)
                FROM sessions {where}""",
            params,
        ).fetchone()
        return {
            "total_sessions": total,
            "active": active,
            "archived": archived,
            "total_cost_usd": round(cost, 4),
            "total_turns": agg[0],
            "total_input_tokens": agg[1],
            "total_output_tokens": agg[2],
            "total_tool_calls": agg[3],
        }


def cleanup_old_logs(days: int = 7) -> int:
    """REMOVED by owner decision — agent history is research data, never delete it.

    Kept as a loud tombstone: this function used to drop `logs` older than 7 days on a
    6-hour timer, which silently destroyed every diary older than a week while `sessions`
    rows survived since May. Any caller is a bug.
    """
    raise RuntimeError(
        "cleanup_old_logs is disabled: agent logs must never be deleted. "
        "If disk pressure is real, export to files first and ask the owner."
    )


# ── Review receipts ──

_REVIEW_RECEIPT_COLUMNS = (
    "receipt_id", "schema_version", "runtime", "reviewer_model", "model_source",
    "session_id", "worker_name", "scope", "task_id", "task_source", "artifact_path",
    "mode", "round", "job_id", "usage_event_id", "requested_at", "completed_at",
    "status", "return_code", "failure_code", "artifact_exists", "artifact_bytes",
    "artifact_sha256", "verdict_present", "verdict_value", "jsonl_response_present",
    "recovery_source",
    "notification_event_id", "subject_kind", "target_sha", "worker_head",
    "requested_by_session_id", "requested_by_worker",
    "policy_ref", "task_stable_id", "task_snapshot_ref",
    "prompt_template_start", "prompt_template_end", "terminal_operation_id",
)
_REVIEW_RECEIPT_SOURCES = frozenset({"direct", "derived", "unknown"})



def task_run_receipt_open(
    *,
    session_id: str,
    worker_name: str,
    scope: str,
    task_id: str,
    task_stable_id: str = "",
    task_snapshot_ref: str = "",
    prompt_template_start: str = "",
    task_source: str = "",
    requested_at: str = "",
    connection: sqlite3.Connection | None = None,
) -> dict:
    """Open one task assignment receipt; identical live replay returns the row."""
    session_id = str(session_id or "").strip()
    worker_name = str(worker_name or "").strip()
    scope = str(scope or "").rstrip("/")
    task_id = str(task_id or "").strip()
    task_stable_id = str(task_stable_id or "").strip()
    task_snapshot_ref = str(task_snapshot_ref or "").strip()
    prompt_template_start = str(prompt_template_start or "").strip()
    task_source = str(task_source or "").strip() or (
        "canonical" if task_stable_id and task_snapshot_ref else "legacy"
    )
    if not session_id or not worker_name or not scope or not task_id:
        raise ValueError("task run requires session, worker, scope, and task id")
    expected = {
        "session_id": session_id,
        "worker_name": worker_name,
        "scope": scope,
        "task_id": task_id,
        "task_source": task_source,
        "task_stable_id": task_stable_id,
        "task_snapshot_ref": task_snapshot_ref,
        "prompt_template_start": prompt_template_start,
    }
    owner = nullcontext(connection) if connection is not None else _conn()
    with owner as c:
        if connection is None:
            c.execute("BEGIN IMMEDIATE")
        existing = c.execute(
            "SELECT * FROM review_receipts WHERE subject_kind='task_run' "
            "AND session_id=? AND status='requested' ORDER BY requested_at DESC",
            (session_id,),
        ).fetchall()
        if len(existing) > 1:
            raise ValueError(f"session '{session_id}' has multiple open task runs")
        if existing:
            saved = dict(existing[0])
            if any(str(saved[key] or "") != value for key, value in expected.items()):
                raise ValueError("open task run conflicts with current assignment provenance")
            return saved
        from app.work_review import ASSIGNMENT_VERSION

        values = {key: None for key in _REVIEW_RECEIPT_COLUMNS}
        values.update({
            "receipt_id": f"task-run:{uuid4()}",
            "schema_version": ASSIGNMENT_VERSION,
            "runtime": "",
            "reviewer_model": "",
            "model_source": "unknown",
            **expected,
            "artifact_path": "",
            "mode": "task_run",
            "round": None,
            "job_id": "",
            "usage_event_id": "",
            "requested_at": requested_at or datetime.now(timezone.utc).isoformat(),
            "completed_at": None,
            "status": "requested",
            "return_code": None,
            "failure_code": "",
            "artifact_exists": None,
            "artifact_bytes": None,
            "artifact_sha256": "",
            "verdict_present": None,
            "verdict_value": "",
            "jsonl_response_present": None,
            "recovery_source": "",
            "notification_event_id": "",
            "subject_kind": "task_run",
            "target_sha": "",
            "worker_head": "",
            "requested_by_session_id": "",
            "requested_by_worker": "",
            "policy_ref": "",
            "prompt_template_end": "",
            "terminal_operation_id": "",
        })
        columns = ", ".join(_REVIEW_RECEIPT_COLUMNS)
        placeholders = ", ".join("?" for _ in _REVIEW_RECEIPT_COLUMNS)
        try:
            c.execute(
                f"INSERT INTO review_receipts ({columns}) VALUES ({placeholders})",
                tuple(values[key] for key in _REVIEW_RECEIPT_COLUMNS),
            )
        except sqlite3.IntegrityError as error:
            replay = c.execute(
                "SELECT * FROM review_receipts WHERE subject_kind='task_run' "
                "AND session_id=? AND status='requested'",
                (session_id,),
            ).fetchone()
            if replay is None:
                raise ValueError("task run conflicts with another open assignment") from error
            saved = dict(replay)
            if any(str(saved[key] or "") != value for key, value in expected.items()):
                raise ValueError("open task run conflicts with current assignment provenance") from error
            return saved
        return dict(c.execute(
            "SELECT * FROM review_receipts WHERE receipt_id=?",
            (values["receipt_id"],),
        ).fetchone())


def task_run_receipt_finish(
    *,
    session_id: str,
    task_id: str,
    status: str,
    prompt_template_end: str,
    terminal_operation_id: str = "",
    failure_code: str = "",
    acceptance_note: str = "",
    worker_head: str = "",
    connection: sqlite3.Connection | None = None,
) -> dict:
    """Finish the single open task run; identical terminal replay is safe.

    `acceptance_note`/`worker_head` record why and at which HEAD an orchestrator declared
    the run done outside a merge; they land in the run's verdict columns.
    """
    if status not in {"completed", "interrupted"}:
        raise ValueError("task run terminal status must be completed or interrupted")
    terminal_operation_id = str(terminal_operation_id or "")
    prompt_template_end = str(prompt_template_end or "")
    failure_code = str(failure_code or "")
    owner = nullcontext(connection) if connection is not None else _conn()
    with owner as c:
        if connection is None:
            c.execute("BEGIN IMMEDIATE")
        if terminal_operation_id:
            replay = c.execute(
                "SELECT * FROM review_receipts WHERE subject_kind='task_run' "
                "AND session_id=? AND task_id=? AND terminal_operation_id=?",
                (session_id, str(task_id), terminal_operation_id),
            ).fetchone()
            if replay is not None:
                saved = dict(replay)
                if (
                    saved["status"] == status
                    and str(saved["prompt_template_end"] or "") == prompt_template_end
                    and str(saved["failure_code"] or "") == failure_code
                ):
                    return saved
                raise ValueError("task run operation already has a different outcome")
        rows = c.execute(
            "SELECT * FROM review_receipts WHERE subject_kind='task_run' "
            "AND session_id=? AND task_id=? AND status='requested'",
            (session_id, str(task_id)),
        ).fetchall()
        if len(rows) > 1:
            raise ValueError("multiple open task runs match one assignment")
        if not rows:
            prior = c.execute(
                "SELECT * FROM review_receipts WHERE subject_kind='task_run' "
                "AND session_id=? AND task_id=? ORDER BY requested_at DESC LIMIT 1",
                (session_id, str(task_id)),
            ).fetchone()
            if prior is None:
                raise LookupError("open task run not found")
            saved = dict(prior)
            if (
                saved["status"] == status
                and str(saved["prompt_template_end"] or "") == prompt_template_end
                and str(saved["terminal_operation_id"] or "") == terminal_operation_id
                and str(saved["failure_code"] or "") == failure_code
            ):
                return saved
            raise ValueError("task run already has a different terminal outcome")
        receipt_id = rows[0]["receipt_id"]
        c.execute(
            "UPDATE review_receipts SET status=?,completed_at=?,failure_code=?,"
            "prompt_template_end=?,terminal_operation_id=?,"
            "verdict_present=?,verdict_value=?,worker_head=? "
            "WHERE receipt_id=? AND status='requested'",
            (
                status,
                datetime.now(timezone.utc).isoformat(),
                failure_code,
                prompt_template_end,
                terminal_operation_id,
                1 if acceptance_note else None,
                str(acceptance_note or ""),
                str(worker_head or ""),
                receipt_id,
            ),
        )
        return dict(c.execute(
            "SELECT * FROM review_receipts WHERE receipt_id=?", (receipt_id,),
        ).fetchone())



def _require_bound_task_run_for_review(
    connection: sqlite3.Connection,
    receipt: dict,
) -> None:
    from app.work_review import ReviewBudgetError, VERIFICATION_KINDS, require_verification_binding

    verification = receipt["mode"] in VERIFICATION_KINDS
    if verification and (receipt.get("verification_kind") != receipt["mode"]
                         or receipt.get("subject_kind") not in {"implementation", "deliverable"}
                         or not receipt.get("task_id")):
        raise ReviewBudgetError("invalid_verification", "Invalid verification kind or subject.")
    if not verification and any(receipt.get(key) for key in _VERIFICATION_COLUMNS):
        raise ValueError("verification fields require a verification mode")
    if receipt.get("subject_kind") not in {"implementation", "deliverable"} or not receipt.get("task_id"):
        return
    bound = connection.execute(
        "SELECT s.name, RTRIM(s.scope,'/') AS scope, t.stable_id, t.task_revision, "
        "t.acceptance_command, t.acceptance_oracle_json FROM sessions s JOIN tm_projects p "
        "ON RTRIM(p.scope,'/')=RTRIM(s.scope,'/') "
        "JOIN tm_tasks t ON t.project_id=p.id "
        "AND (CASE WHEN t.ref_prefix='' THEN '' ELSE t.ref_prefix || '-' END || CAST(t.par_number AS TEXT))=s.task_id "
        "WHERE s.id=? AND s.status!='archived' AND s.task_id=? "
        "AND t.status='in_progress' AND t.worker_session_id=s.id",
        (receipt["session_id"], str(receipt["task_id"])),
    ).fetchone()
    if bound is None and not verification:
        return
    runs = connection.execute(
        "SELECT * FROM review_receipts WHERE subject_kind='task_run' "
        "AND session_id=? AND task_id=? AND status='requested'",
        (receipt["session_id"], str(receipt["task_id"])),
    ).fetchall()
    if verification:
        require_verification_binding(receipt, bound, runs[0] if len(runs) == 1 else None)
    elif len(runs) != 1:
        raise ValueError(
            f"{receipt['subject_kind']} review requires exactly one open task-run receipt"
        )


def review_receipt_create(receipt: dict) -> bool:
    """Insert one immutable review start receipt; duplicate ids are replay-safe."""
    if not isinstance(receipt, dict):
        raise TypeError("review receipt must be a dict")
    missing = [
        key for key in (
            "receipt_id", "runtime", "reviewer_model", "model_source", "session_id",
            "worker_name", "scope", "task_id", "task_source", "artifact_path", "mode",
            "job_id", "usage_event_id", "status",
        ) if key not in receipt
    ]
    if missing:
        raise ValueError("review receipt missing fields: " + ", ".join(missing))
    from app.work_review import VERIFICATION_KINDS
    if receipt["mode"] in VERIFICATION_KINDS or any(receipt.get(key) for key in _VERIFICATION_COLUMNS):
        raise ValueError("verification requires review_receipt_reserve")
    if receipt["model_source"] not in _REVIEW_RECEIPT_SOURCES:
        raise ValueError("invalid review receipt model_source")
    values = {key: receipt.get(key) for key in _REVIEW_RECEIPT_COLUMNS}
    values["schema_version"] = int(values["schema_version"] or 1)
    values["round"] = None if values["round"] is None else int(values["round"])
    values["status"] = values["status"] or "requested"
    values["requested_at"] = values["requested_at"] or datetime.now(timezone.utc).isoformat()
    values["failure_code"] = values["failure_code"] or ""
    values["artifact_sha256"] = values["artifact_sha256"] or ""
    values["verdict_value"] = values["verdict_value"] or ""
    values["recovery_source"] = values["recovery_source"] or ""
    values["notification_event_id"] = values["notification_event_id"] or ""
    values["subject_kind"] = values["subject_kind"] or "unknown"
    values["target_sha"] = values["target_sha"] or ""
    values["worker_head"] = values["worker_head"] or ""
    values["requested_by_session_id"] = values["requested_by_session_id"] or ""
    values["requested_by_worker"] = values["requested_by_worker"] or ""
    values["policy_ref"] = values["policy_ref"] or ""
    values["task_stable_id"] = values["task_stable_id"] or ""
    values["task_snapshot_ref"] = values["task_snapshot_ref"] or ""
    values["prompt_template_start"] = values["prompt_template_start"] or ""
    values["prompt_template_end"] = values["prompt_template_end"] or ""
    values["terminal_operation_id"] = values["terminal_operation_id"] or ""
    placeholders = ", ".join("?" for _ in _REVIEW_RECEIPT_COLUMNS)
    columns = ", ".join(_REVIEW_RECEIPT_COLUMNS)
    with _conn() as c:
        cursor = c.execute(
            f"INSERT INTO review_receipts ({columns}) VALUES ({placeholders}) "
            "ON CONFLICT(receipt_id) DO NOTHING",
            tuple(values[key] for key in _REVIEW_RECEIPT_COLUMNS),
        )
        if cursor.rowcount == 0:
            existing = c.execute(
                "SELECT * FROM review_receipts WHERE receipt_id=?",
                (values["receipt_id"],),
            ).fetchone()
            if existing is None or any(
                existing[key] != values[key] for key in _REVIEW_RECEIPT_COLUMNS
            ):
                raise ValueError("review receipt id conflicts with existing provenance")
        return cursor.rowcount == 1


def review_receipt_get(receipt_id: str) -> dict | None:
    if not receipt_id:
        return None
    with _conn() as c:
        row = c.execute(
            "SELECT * FROM review_receipts WHERE receipt_id=?", (receipt_id,)
        ).fetchone()
    return dict(row) if row else None




def review_receipt_reserve(receipt: dict, *, connection: sqlite3.Connection | None = None) -> dict:
    """Reserve atomically or return a verification replay. Borrowers own BEGIN IMMEDIATE."""
    if not isinstance(receipt, dict):
        raise TypeError("review receipt must be a dict")
    artifact_path = str(receipt.get("artifact_path") or "")
    if not artifact_path:
        raise ValueError("review receipt artifact_path is required")
    values = dict(receipt)
    values["round"] = None
    values.setdefault("schema_version", 1)
    values.setdefault("requested_at", datetime.now(timezone.utc).isoformat())
    values.setdefault("status", "requested")
    values.setdefault("failure_code", "")
    values.setdefault("artifact_sha256", "")
    values.setdefault("verdict_value", "")
    values.setdefault("recovery_source", "")
    values.setdefault("notification_event_id", "")
    values.setdefault("subject_kind", "unknown")
    values.setdefault("target_sha", "")
    values.setdefault("worker_head", "")
    values.setdefault("requested_by_session_id", "")
    values.setdefault("requested_by_worker", "")
    values.setdefault("policy_ref", "")
    values.setdefault("task_stable_id", "")
    values.setdefault("task_snapshot_ref", "")
    values.setdefault("prompt_template_start", "")
    values.setdefault("prompt_template_end", "")
    values.setdefault("terminal_operation_id", "")
    with nullcontext(connection) if connection is not None else _conn() as c:
        if connection is None:
            c.execute("BEGIN IMMEDIATE")
        elif not c.in_transaction:
            raise ValueError("review reservation requires a write transaction")
        _require_bound_task_run_for_review(c, values)
        from app.work_review import reserve_budget, reserve_verification
        fields = _REVIEW_RECEIPT_COLUMNS
        if values.get("verification_kind"):
            values.setdefault("verification_retry_of", "")
            replay = reserve_verification(c, values)
            if replay is not None:
                return {**replay, "replayed": True}
            values["failure_signature"] = ""
            fields += tuple(_VERIFICATION_COLUMNS)
        else:
            reserve_budget(c, values)
        row = c.execute(
            "SELECT COALESCE(MAX(round), 0) FROM review_receipts WHERE artifact_path=?",
            (artifact_path,),
        ).fetchone()
        values["round"] = int(row[0] or 0) + 1
        placeholders = ", ".join("?" for _ in fields)
        columns = ", ".join(fields)
        c.execute(
            f"INSERT INTO review_receipts ({columns}) VALUES ({placeholders})",
            tuple(values.get(key) for key in fields),
        )
        saved = c.execute(
            "SELECT * FROM review_receipts WHERE receipt_id=?",
            (values["receipt_id"],),
        ).fetchone()
    return {**saved, "replayed": False} if values.get("verification_kind") else dict(saved)


def review_receipt_finish(receipt_id: str, updates: dict, *, connection: sqlite3.Connection | None = None,
                          verified_task_revision: str | None = None) -> bool:
    """Record terminal execution facts without allowing start provenance to drift."""
    allowed = {
        "job_id", "completed_at", "status", "return_code", "failure_code",
        "artifact_exists", "artifact_bytes", "artifact_sha256", "verdict_present",
        "verdict_value", "jsonl_response_present", "recovery_source",
        "notification_event_id", "failure_signature",
    }
    unknown = set(updates) - allowed
    if unknown:
        raise ValueError("review receipt terminal fields not allowed: " + ", ".join(sorted(unknown)))
    if updates.get("status") not in {None, "requested", "completed", "failed", "timed_out", "interrupted"}:
        raise ValueError("invalid review receipt status")
    if not updates:
        return False
    assignments = ", ".join(f"{key}=?" for key in updates)
    with nullcontext(connection) if connection is not None else _conn() as c:
        if connection is None:
            c.execute("BEGIN IMMEDIATE")
        elif not c.in_transaction:
            raise ValueError("review finish requires a write transaction")
        row = c.execute("SELECT * FROM review_receipts WHERE receipt_id=?", (receipt_id,)).fetchone()
        if row is None:
            return False
        if row["verification_kind"]:
            if row["status"] != "requested":
                if all(row[key] == value for key, value in updates.items()):
                    return True
                raise ValueError("verification already has a different outcome")
            status = updates.get("status")
            if status not in {"completed", "failed", "timed_out", "interrupted"}:
                raise ValueError("verification finish requires a terminal outcome")
            if status != "interrupted":
                binding = dict(row)
                # The durable oracle revalidates the Git projection under the task lock.
                # Keep the original receipt immutable and raw receipt callers revision-bound.
                if verified_task_revision is not None and verified_task_revision != binding["task_revision"]:
                    if connection is None or not c.execute(
                        "SELECT 1 FROM task_verifications WHERE operation_id=? AND result IS NULL", (receipt_id,),
                    ).fetchone():
                        raise ValueError("revision revalidation requires an active verification transaction")
                    binding["task_revision"] = verified_task_revision
                _require_bound_task_run_for_review(c, binding)
            verdict = updates.get("verdict_value", "")
            if (verdict not in {"", "passed", "failed", "inconclusive"}
                    or (status != "completed" and verdict == "passed")
                    or (status in {"timed_out", "interrupted"} and verdict == "failed")):
                raise ValueError("verification verdict conflicts with terminal status")
            signature = updates.get("failure_signature", "")
            failed = verdict == "failed" or (status == "failed" and not verdict)
            # An explicit empty signature records a confirmed failure without
            # enough diagnostic evidence to identify a repeated cause.
            if failed and "failure_signature" not in updates:
                raise ValueError("verification failure requires an explicit failure signature field")
            if (not isinstance(signature, str) or signature != signature.strip()
                    or (signature and not failed)):
                raise ValueError("invalid verification failure signature")
        cursor = c.execute(
            f"UPDATE review_receipts SET {assignments} WHERE receipt_id=?",
            tuple(updates[key] for key in updates) + (receipt_id,),
        )
        return cursor.rowcount == 1




# ── Background Jobs ──

_BG_IDEM_INTERNAL_CONFIG_KEYS = frozenset({
    "_process",
    "_progress",
    "_creator_session_id",
    "_wake_started",
    "last_fired_at",
    "fire_count",
    "last_delivery_id",
})


def _bg_config_without_internal(raw_config: dict | str | None) -> dict:
    if isinstance(raw_config, str):
        try:
            parsed = json.loads(raw_config or "{}")
        except (TypeError, ValueError):
            parsed = {}
    elif isinstance(raw_config, dict):
        parsed = raw_config
    else:
        parsed = {}
    if not isinstance(parsed, dict):
        return {}
    return {
        key: value
        for key, value in parsed.items()
        if not str(key).startswith("_") and key not in _BG_IDEM_INTERNAL_CONFIG_KEYS
    }


def _bg_idempotency_signature(job_type: str, target_name: str, raw_config: dict | str | None, message: str) -> tuple:
    return (
        str(job_type or ""),
        str(target_name or ""),
        _bg_config_without_internal(raw_config),
        str(message or ""),
    )


def bg_save_job(job: dict) -> None:
    params = {**job, "idempotency_key": (str(job.get("idempotency_key") or "").strip() or None)}
    with _conn() as c:
        c.execute("""
            INSERT INTO bg_jobs (id, type, config, message, target_session_id,
                target_name, target_scope, created_by_name, status, expires_at,
                trigger_at, created_at, last_output, idempotency_key)
            VALUES (:id, :type, :config, :message, :target_session_id,
                :target_name, :target_scope, :created_by_name, :status, :expires_at,
                :trigger_at, :created_at, :last_output, :idempotency_key)
        """, params)


def bg_replace_job(job: dict, replace_key: str) -> list[str]:
    """Atomically cancel an earlier keyed job and insert its replacement."""
    params = {**job, "idempotency_key": (str(job.get("idempotency_key") or "").strip() or None)}
    with _conn() as c:
        c.execute("BEGIN IMMEDIATE")
        rows = c.execute(
            "SELECT id FROM bg_jobs "
            "WHERE status IN ('active','triggering') "
            "AND json_extract(config, '$.replace_key')=?",
            (replace_key,),
        ).fetchall()
        replaced_ids = [row["id"] for row in rows]
        if replaced_ids:
            placeholders = ",".join("?" for _ in replaced_ids)
            c.execute(
                f"UPDATE bg_jobs SET status='cancelled' "
                f"WHERE id IN ({placeholders})",
                replaced_ids,
            )
        c.execute("""
            INSERT INTO bg_jobs (id, type, config, message, target_session_id,
                target_name, target_scope, created_by_name, status, expires_at,
                trigger_at, created_at, last_output, idempotency_key)
            VALUES (:id, :type, :config, :message, :target_session_id,
                :target_name, :target_scope, :created_by_name, :status, :expires_at,
                :trigger_at, :created_at, :last_output, :idempotency_key)
        """, params)
        c.execute("COMMIT")
        return replaced_ids


def bg_create_job_atomic(
    job: dict,
    *,
    max_jobs_per_scope: int,
    replace_key: str = "",
    idempotency_key: str = "",
    merge_operation_id: str = "",
    review_check: dict | None = None,
) -> dict:
    """Atomically check idempotency/review/merge/quota and insert a bg_jobs row under BEGIN IMMEDIATE."""
    norm_key = str(idempotency_key or "").strip()
    params = {**job, "idempotency_key": norm_key or None}
    with _conn() as c:
        c.execute("BEGIN IMMEDIATE")

        if norm_key:
            existing = c.execute(
                "SELECT * FROM bg_jobs WHERE target_scope=? AND idempotency_key=? LIMIT 1",
                (job["target_scope"], norm_key),
            ).fetchone()
            if existing is not None:
                existing_dict = dict(existing)
                existing_sig = _bg_idempotency_signature(
                    existing_dict.get("type", ""),
                    existing_dict.get("target_name", ""),
                    existing_dict.get("config"),
                    existing_dict.get("message", ""),
                )
                incoming_sig = _bg_idempotency_signature(
                    job.get("type", ""),
                    job.get("target_name", ""),
                    job.get("config"),
                    job.get("message", ""),
                )
                c.rollback()
                if existing_sig == incoming_sig:
                    return {"status": "deduplicated", "existing": existing_dict}
                return {
                    "status": "conflict",
                    "http_status": 409,
                    "error": "IDEMPOTENCY_CONFLICT",
                    "existing_id": existing_dict["id"],
                }

        if review_check is not None:
            from app.work_review import MAX_REVIEW_REQUESTS, _task_reviews, assignment

            receipt_id = review_check["receipt_id"]
            session_id = review_check["session_id"]
            scope = review_check["scope"]
            task_id = review_check["task_id"]
            receipt_row = c.execute(
                "SELECT * FROM review_receipts WHERE receipt_id=?",
                (receipt_id,),
            ).fetchone()
            receipt = dict(receipt_row) if receipt_row is not None else None
            if (
                not receipt
                or receipt.get("verification_kind")
                or receipt["session_id"] != session_id
                or receipt["scope"] != scope
            ):
                c.rollback()
                return {
                    "status": "error",
                    "http_status": 409,
                    "error": "review_protocol_upgrade_required: reconnect MCP before requesting review",
                }
            if review_check.get("success_file") != receipt["artifact_path"]:
                c.rollback()
                return {
                    "status": "error",
                    "http_status": 409,
                    "error": "review_artifact_mismatch",
                }
            prior_rows = c.execute(
                "SELECT * FROM bg_jobs WHERE target_session_id=? "
                "ORDER BY (status IN ('active','triggering')) DESC, created_at DESC LIMIT 200",
                (session_id,),
            ).fetchall()
            for row in prior_rows:
                try:
                    previous = json.loads(row["config"] or "{}")
                except (TypeError, ValueError):
                    previous = {}
                if previous.get("review_receipt_id") == receipt_id:
                    c.rollback()
                    if previous.get("command") != review_check.get("command"):
                        return {
                            "status": "error",
                            "http_status": 409,
                            "error": "review_job_payload_changed",
                        }
                    return {"status": "review_replay", "existing": dict(row)}
            run = assignment(scope, session_id, task_id, connection=c)
            if run is None or run["status"] != "requested" or receipt["task_id"] != task_id:
                c.rollback()
                return {
                    "status": "error",
                    "http_status": 409,
                    "error": "review_task_not_active",
                }
            rows = _task_reviews(c, run)
            if (
                receipt["status"] != "requested"
                or len(rows) > MAX_REVIEW_REQUESTS
                or any(r["status"] == "requested" and r["receipt_id"] != receipt_id for r in rows)
            ):
                c.rollback()
                return {
                    "status": "error",
                    "http_status": 409,
                    "error": "review_budget_or_active_request_conflict",
                }

        if merge_operation_id:
            active_merges = c.execute(
                "SELECT * FROM bg_jobs WHERE target_session_id=? "
                "AND status IN ('active','triggering') AND type='merge'",
                (job["target_session_id"],),
            ).fetchall()
            for row in active_merges:
                try:
                    existing_cfg = json.loads(row["config"] or "{}")
                except (TypeError, ValueError):
                    existing_cfg = {}
                if existing_cfg.get("operation_id") == merge_operation_id:
                    c.rollback()
                    return {"status": "merge_replay", "existing": dict(row)}

        replaced_ids: list[str] = []
        if replace_key:
            rows = c.execute(
                "SELECT id FROM bg_jobs "
                "WHERE status IN ('active','triggering') "
                "AND json_extract(config, '$.replace_key')=?",
                (replace_key,),
            ).fetchall()
            replaced_ids = [row["id"] for row in rows]
            if replaced_ids:
                placeholders = ",".join("?" for _ in replaced_ids)
                c.execute(
                    f"UPDATE bg_jobs SET status='cancelled' WHERE id IN ({placeholders})",
                    replaced_ids,
                )
        else:
            count = c.execute(
                "SELECT COUNT(*) FROM bg_jobs WHERE target_scope=? AND status IN ('active','triggering')",
                (job["target_scope"],),
            ).fetchone()[0]
            if count >= max_jobs_per_scope:
                c.rollback()
                return {
                    "status": "error",
                    "http_status": 400,
                    "error": f"too many active jobs ({count}/{max_jobs_per_scope})",
                }

        c.execute("""
            INSERT INTO bg_jobs (id, type, config, message, target_session_id,
                target_name, target_scope, created_by_name, status, expires_at,
                trigger_at, created_at, last_output, idempotency_key)
            VALUES (:id, :type, :config, :message, :target_session_id,
                :target_name, :target_scope, :created_by_name, :status, :expires_at,
                :trigger_at, :created_at, :last_output, :idempotency_key)
        """, params)
        if review_check is not None:
            review_receipt_finish(
                review_check["receipt_id"],
                {"job_id": job["id"]},
                connection=c,
            )
        c.execute("COMMIT")
        return {"status": "created", "replaced_ids": replaced_ids}


def bg_cron_should_fire(job_id: str) -> bool:
    now = datetime.now(timezone.utc).isoformat()
    with _conn() as c:
        row = c.execute(
            "SELECT 1 FROM bg_jobs WHERE id=? AND status='active' AND expires_at >= ?",
            (job_id, now),
        ).fetchone()
        return row is not None


def bg_cron_record_fire(
    job_id: str, *, delivery_id: str | None = None,
    _connection: sqlite3.Connection | None = None,
) -> None:
    # Durable cron acceptance lends its transaction so the marker and receipt
    # commit together. Legacy callers still own an IMMEDIATE transaction.
    connection_scope = nullcontext(_connection) if _connection is not None else _conn()
    with connection_scope as c:
        if _connection is None:
            c.execute("BEGIN IMMEDIATE")
        row = c.execute("SELECT config, status, type, last_output FROM bg_jobs WHERE id=?", (job_id,)).fetchone()
        if not row or row["status"] != "active":
            if _connection is None:
                c.execute("ROLLBACK")
            return
        try:
            cfg = json.loads(row["config"])
        except (json.JSONDecodeError, TypeError):
            cfg = {}
        now_iso = datetime.now(timezone.utc).isoformat()
        cfg["last_fired_at"] = now_iso
        cfg["fire_count"] = cfg.get("fire_count", 0) + 1
        if delivery_id is not None:
            cfg["last_delivery_id"] = delivery_id
        display = f"fired #{cfg['fire_count']} at {now_iso}"
        if delivery_id is not None and row["type"] == "cron_command":
            display = row["last_output"]
        c.execute(
            "UPDATE bg_jobs SET config=?, last_output=? WHERE id=? AND status='active'",
            (json.dumps(cfg), display, job_id),
        )
        if _connection is None:
            c.execute("COMMIT")


def bg_claim_trigger(job_id: str) -> bool:
    # Atomic CAS: only one concurrent checker can move job to 'triggering' —
    # multiple scheduler ticks could race here without this guard
    with _conn() as c:
        cur = c.execute(
            "UPDATE bg_jobs SET status='triggering', triggered_at=? WHERE id=? AND status='active'",
            (datetime.now(timezone.utc).isoformat(), job_id),
        )
        return cur.rowcount > 0


def bg_get_job(job_id: str) -> dict | None:
    with _conn() as c:
        row = c.execute("SELECT * FROM bg_jobs WHERE id = ?", (job_id,)).fetchone()
        return dict(row) if row else None


def bg_finish_trigger(job_id: str, last_output: str = "") -> None:
    with _conn() as c:
        c.execute(
            "UPDATE bg_jobs SET status='triggered', last_output=? WHERE id=?",
            (last_output[-3000:], job_id),
        )


def bg_fail_job(job_id: str, error: str, claimed: bool = False) -> bool:
    # Only the completion owner may fail a claimed run. Timer batches also
    # settle their own claims here when a wake fails.
    with _conn() as c:
        return c.execute(
            """UPDATE bg_jobs SET status='failed', error=? WHERE id=?
               AND (status='active' OR (status='triggering' AND (type!='run' OR ?)))""",
            (error[:1000], job_id, claimed),
        ).rowcount > 0


def bg_fail_job_if_active(job_id: str, error: str) -> bool:
    with _conn() as c:
        return c.execute(
            "UPDATE bg_jobs SET status='failed', error=? WHERE id=? AND status='active'",
            (error[:1000], job_id),
        ).rowcount > 0


def bg_cancel_job(job_id: str) -> bool:
    with _conn() as c:
        cur = c.execute(
            "UPDATE bg_jobs SET status='cancelled' WHERE id=? AND status='active'",
            (job_id,),
        )
        return cur.rowcount > 0


def bg_cancel_removed_idle() -> int:
    """The `idle` job type no longer exists; stop its leftover rows from waking anyone."""
    with _conn() as conn:
        return conn.execute(
            "UPDATE bg_jobs SET status='cancelled', "
            "error='job type idle was removed; the platform reports worker turn ends itself' "
            "WHERE type='idle' AND status IN ('active','triggering')"
        ).rowcount


def bg_expire_job(job_id: str) -> bool:
    with _conn() as c:
        cur = c.execute(
            "UPDATE bg_jobs SET status='expired' WHERE id=? AND status='active'",
            (job_id,),
        )
        return cur.rowcount > 0


def bg_update_output(job_id: str, output: str) -> None:
    with _conn() as c:
        c.execute("UPDATE bg_jobs SET last_output=? WHERE id=?", (output[-3000:], job_id))


def bg_update_config(job_id: str, config: dict, output: str = "") -> bool:
    with _conn() as c:
        cur = c.execute(
            "UPDATE bg_jobs SET config=?, last_output=? "
            "WHERE id=? AND status='triggering'",
            (json.dumps(config), output[-3000:], job_id),
        )
        return cur.rowcount > 0


def bg_record_process(job_id: str, process: dict) -> bool:
    """Remember which OS process group an active run job started (V-915)."""
    with _conn() as c:
        cur = c.execute(
            "UPDATE bg_jobs SET config=json_set(config,'$._process',json(?)) "
            "WHERE id=? AND status='active'",
            (json.dumps(process), job_id),
        )
        return cur.rowcount > 0


def bg_record_progress(job_id: str, record: dict) -> bool:
    """Store the latest progress sample of an active run job (V-1135); never revives a finished one."""
    with _conn() as c:
        cur = c.execute(
            "UPDATE bg_jobs SET config=json_set(config,'$._progress',json(?)) "
            "WHERE id=? AND status='active'",
            (json.dumps(record), job_id),
        )
        return cur.rowcount > 0


def bg_get_jobs(scope: str | None = None, session_id: str | None = None,
                active_only: bool = False) -> list[dict]:
    with _conn() as c:
        clauses, params = [], []
        if scope:
            clauses.append("target_scope = ?")
            params.append(scope)
        if session_id:
            clauses.append("target_session_id = ?")
            params.append(session_id)
        if active_only:
            clauses.append("status IN ('active','triggering')")
        where = "WHERE " + " AND ".join(clauses) if clauses else ""
        rows = c.execute(
            f"SELECT * FROM bg_jobs {where} ORDER BY (status IN ('active','triggering')) DESC, created_at DESC LIMIT 200", params
        ).fetchall()
        return [dict(r) for r in rows]


def bg_cancel_by_session(session_id: str) -> int:
    with _conn() as c:
        cur = c.execute(
            "UPDATE bg_jobs SET status='cancelled' WHERE target_session_id=? AND status='active'",
            (session_id,),
        )
        return cur.rowcount


def bg_get_active_all() -> list[dict]:
    with _conn() as c:
        rows = c.execute(
            "SELECT * FROM bg_jobs WHERE status IN ('active','triggering')"
        ).fetchall()
        return [dict(r) for r in rows]


def bg_expire_overdue() -> list[str]:
    # Triggering rows belong to interrupted-delivery recovery, never expiry.
    with _conn() as c:
        return [r["id"] for r in c.execute(
            "UPDATE bg_jobs SET status='expired' WHERE status='active' AND expires_at < ? RETURNING id",
            (datetime.now(timezone.utc).isoformat(),),
        )]


def bg_reset_stale_triggering() -> list[str]:
    """Зовётся только при старте, где ЛЮБОЙ 'triggering' — сирота: процесс, забравший
    его через bg_claim_trigger, мёртв. Порог по возрасту оставлял джоб, чей триггер
    убит рестартом секунды назад, в 'triggering' навсегда: никто больше этот статус
    не трогает, а слот scope он занимать продолжает.
    """
    with _conn() as c:
        rows = c.execute("SELECT id FROM bg_jobs WHERE status='triggering'").fetchall()
        ids = [r["id"] for r in rows]
        if ids:
            placeholders = ",".join("?" * len(ids))
            c.execute(f"UPDATE bg_jobs SET status='active' WHERE id IN ({placeholders})", ids)
        return ids


def bg_reset_wake_triggering() -> list[str]:
    """Wake batches are safe to replay because each target turn is revalidated."""
    with _conn() as c:
        rows = c.execute(
            "SELECT id FROM bg_jobs WHERE status='triggering' "
            "AND json_extract(config, '$.action')='wake_subscription_limited'"
        ).fetchall()
        ids = [row["id"] for row in rows]
        if ids:
            placeholders = ",".join("?" * len(ids))
            c.execute(
                f"UPDATE bg_jobs SET status='active' WHERE id IN ({placeholders})",
                ids,
            )
        return ids


def bg_count_active(scope: str) -> int:
    with _conn() as c:
        return c.execute(
            "SELECT COUNT(*) FROM bg_jobs WHERE target_scope=? AND status IN ('active','triggering')",
            (scope,),
        ).fetchone()[0]


def bg_cleanup_old(max_age_hours: int = 24) -> int:
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=max_age_hours)).isoformat()
    with _conn() as c:
        cur = c.execute(
            "DELETE FROM bg_jobs WHERE status IN ('triggered','expired','cancelled','failed') AND created_at < ?",
            (cutoff,),
        )
        return cur.rowcount


def tool_error_add(
    session_name: str,
    scope: str,
    tool_name: str,
    error_text: str,
    *,
    runtime: str = "unknown",
    tool_use_id: str = "",
) -> bool:
    """Atomically record one bounded tool failure; return false on replay."""
    detail = str(error_text or "")[:4000]
    with _conn() as c:
        cursor = c.execute(
            """INSERT OR IGNORE INTO tool_errors
               (session_name, scope, tool_name, error_text, runtime, tool_use_id)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (
                session_name,
                scope,
                tool_name or "unknown",
                detail,
                runtime or "unknown",
                tool_use_id or "",
            ),
        )
        if cursor.rowcount == 1:
            return True
        marker = "FAILED_NO_DIAGNOSTIC"
        if tool_use_id and detail.strip() and detail != marker and not detail.startswith(marker + " "):
            c.execute(
                """UPDATE tool_errors SET error_text = ?
                   WHERE runtime = ? AND tool_use_id = ?
                     AND (trim(error_text) = '' OR error_text = ? OR error_text GLOB ?)""",
                (detail, runtime or "unknown", tool_use_id, marker, marker + " *"),
            )
        return False


def turn_usage_recorded(session_id: str, event_id: str) -> bool:
    with _conn() as c:
        return c.execute(
            "SELECT 1 FROM turn_usage WHERE session_id=? AND event_id=?", (session_id, event_id),
        ).fetchone() is not None


def turn_usage_add(
    *,
    event_id: str,
    invocation_id: str | None = None,
    invocation_events: int | None = None,
    invocation_exclusion: str | None = None,
    session_id: str,
    scope: str = "",
    task_id: str = "",
    runtime: str,
    model: str,
    billing_mode: str = "subscription",
    codex_speed: str | None = None,
    ok: bool,
    stop_reason: str,
    cost_usd: float | None,
    cost_unaccounted: bool = False,
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int,
    cache_create_tokens: int,
    quota_five_hour_pct: float | None = None,
    quota_seven_day_pct: float | None = None,
    quota_primary_pct: float | None = None,
    quota_sampled_at: str | None = None,
    turn_duration_ms: int | None = None,
    api_duration_ms: int | None = None,
    reasoning_tokens: int | None = None,
    duration_basis: str | None = None,
    provider_api_duration_ms: int | None = None,
    model_estimate_duration_ms: int | None = None,
    tool_duration_sum_ms: int | None = None,
    tool_union_duration_ms: int | None = None,
    tool_intervals_count: int | None = None,
    tool_intervals_missing: int | None = None,
    native_session_id: str | None = None,
    provider_cost_usd: float | None = None,
    provider_source_records: list[dict] | None = None,
    normalized_usage: dict | None = None,
    runtime_turn_ref: str | None = None,
    session_totals: tuple[int, int, int, int, int] | None = None,
    ts: str | None = None,
) -> bool:
    """Persist one provider-identified terminal turn; return false on replay."""
    if not event_id:
        return False
    if billing_mode not in {"subscription", "api_credit", "openrouter_credit", "free"}:
        raise ValueError("unsupported billing_mode")
    if codex_speed not in (None, "standard", "fast") or (codex_speed and runtime != "codex"):
        raise ValueError("unsupported Codex speed for turn usage")
    quota_pcts = (
        quota_five_hour_pct,
        quota_seven_day_pct,
        quota_primary_pct,
    )
    if any(
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or not 0 <= value <= 100
        for value in quota_pcts
        if value is not None
    ):
        raise ValueError("quota percentages must be finite numbers from 0 to 100")
    if any(value is not None for value in quota_pcts) and not quota_sampled_at:
        raise ValueError("quota_sampled_at is required with quota percentages")
    if all(value is None for value in quota_pcts):
        quota_sampled_at = None
    for name, value in (
        ("turn_duration_ms", turn_duration_ms),
        ("api_duration_ms", api_duration_ms),
        ("reasoning_tokens", reasoning_tokens),
        ("provider_api_duration_ms", provider_api_duration_ms),
        ("model_estimate_duration_ms", model_estimate_duration_ms),
        ("tool_duration_sum_ms", tool_duration_sum_ms),
        ("tool_union_duration_ms", tool_union_duration_ms),
        ("tool_intervals_count", tool_intervals_count),
        ("tool_intervals_missing", tool_intervals_missing),
    ):
        if value is not None and (
            isinstance(value, bool) or not isinstance(value, int) or value < 0
        ):
            raise ValueError(f"{name} must be a nonnegative integer or None")
    if duration_basis not in {None, "api", "model_estimate", "turn", "incomplete"}:
        raise ValueError("unsupported duration_basis")
    observed_at = ts or datetime.now(timezone.utc).isoformat()
    cost_unaccounted = cost_unaccounted or cost_usd is None
    eff_runtime_turn_ref = (runtime_turn_ref or "").strip() or None
    if eff_runtime_turn_ref is None and isinstance(event_id, str) and event_id.startswith("rt:") and event_id.endswith(":turn_end"):
        eff_runtime_turn_ref = event_id[:-len(":turn_end")] or None
    with _conn() as c:
        cursor = c.execute(
            """INSERT OR IGNORE INTO turn_usage
               (event_id, ts, session_id, scope, task_id,
                runtime, model, ok, stop_reason,
                billing_mode,
                cost_usd, cost_unaccounted, input_tokens, output_tokens,
                cache_read_tokens, cache_create_tokens,
                quota_five_hour_pct, quota_seven_day_pct,
                turn_duration_ms, api_duration_ms, reasoning_tokens, duration_basis,
                provider_api_duration_ms, model_estimate_duration_ms,
                tool_duration_sum_ms, tool_union_duration_ms,
                tool_intervals_count, tool_intervals_missing, source_records_json,
                quota_primary_pct, quota_sampled_at, invocation_id, invocation_events, invocation_exclusion,
                codex_speed, runtime_turn_ref)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                event_id,
                observed_at,
                session_id,
                scope,
                task_id,
                runtime,
                model,
                int(bool(ok)),
                stop_reason,
                billing_mode,
                None if cost_unaccounted else max(0.0, float(cost_usd or 0)),
                int(bool(cost_unaccounted)),
                max(0, int(input_tokens or 0)),
                max(0, int(output_tokens or 0)),
                max(0, int(cache_read_tokens or 0)),
                max(0, int(cache_create_tokens or 0)),
                quota_five_hour_pct,
                quota_seven_day_pct,
                turn_duration_ms,
                api_duration_ms,
                reasoning_tokens,
                duration_basis,
                provider_api_duration_ms,
                model_estimate_duration_ms,
                tool_duration_sum_ms,
                tool_union_duration_ms,
                tool_intervals_count,
                tool_intervals_missing,
                json.dumps(provider_source_records or [], ensure_ascii=False, separators=(",", ":")),
                quota_primary_pct,
                quota_sampled_at,
                invocation_id, invocation_events, invocation_exclusion,
                codex_speed,
                eff_runtime_turn_ref,
            ),
        )
        inserted = cursor.rowcount == 1
        if inserted:
            from app.usage_contract import usage_for_runtime

            measurement = normalized_usage if normalized_usage is not None else usage_for_runtime(
                runtime, input_tokens=input_tokens, output_tokens=output_tokens,
                cache_read_tokens=cache_read_tokens, cache_create_tokens=cache_create_tokens,
            ).derived()
            c.execute(
                "INSERT INTO turn_usage_measurements(event_id, normalized_json) VALUES (?, ?)",
                (event_id, json.dumps(measurement, separators=(",", ":"))),
            )
            if session_totals is not None:
                # The runner can ACK this write before the coalesced session
                # save. Commit the same absolute counters, never another delta.
                c.execute(
                    """UPDATE sessions SET total_turns=?, total_input_tokens=?, total_output_tokens=?,
                       total_cache_read_tokens=?, total_cache_create_tokens=?
                       WHERE id=? AND COALESCE(total_turns, 0) < ?""",
                    (*session_totals, session_id, session_totals[0]),
                )
        if inserted and native_session_id and provider_cost_usd is not None:
            # The provider total and its native session id are one baseline.  Commit
            # them with the terminal usage row so a crash cannot leave a durable
            # baseline for a turn whose accounting event was not recorded.  The
            # session-id predicate prevents a delayed old event from overwriting a
            # newer fresh-session switch.
            c.execute(
                "UPDATE sessions SET session_id=?, provider_cost_baseline_usd=? "
                "WHERE id=? AND (session_id IS NULL OR session_id='' OR session_id=?)",
                (
                    native_session_id,
                    max(0.0, float(provider_cost_usd)),
                    session_id,
                    native_session_id,
                ),
            )
        return inserted


add_turn_usage = turn_usage_add


# ── Usage Snapshots ──

def voice_cost_add(session_name: str, scope: str, duration_sec: float,
                   cost_usd: float, file_id: str, model: str = "nova-3") -> None:
    with _conn() as c:
        c.execute(
            """INSERT INTO voice_costs
               (ts, session_name, scope, duration_sec, cost_usd, model, file_id)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (datetime.now(timezone.utc).isoformat(), session_name, scope,
             duration_sec, cost_usd, model, file_id),
        )


def voice_cost_total_usd() -> float:
    with _conn() as c:
        return float(c.execute(
            "SELECT COALESCE(SUM(cost_usd), 0) FROM voice_costs"
        ).fetchone()[0])


def usage_save_snapshot(five_hour_pct: float | None, seven_day_pct: float | None,
                        five_hour_resets_at: str, seven_day_resets_at: str,
                        total_cost_usd: float, active_agents: int,
                        providers: dict | None = None, *,
                        observed_at: float | None = None) -> None:
    timestamp = (datetime.now(timezone.utc) if observed_at is None
                 else datetime.fromtimestamp(observed_at, timezone.utc))
    with _conn() as c:
        c.execute(
            """INSERT INTO usage_snapshots
               (ts, five_hour_pct, seven_day_pct, five_hour_resets_at,
                seven_day_resets_at, total_cost_usd, active_agents, provider_usage)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (timestamp.isoformat(),
             five_hour_pct, seven_day_pct,
             five_hour_resets_at or "", seven_day_resets_at or "",
             total_cost_usd, active_agents,
             json.dumps(providers or {}, ensure_ascii=False)),
        )


def latest_usage_snapshot(provider_ids: tuple[str, ...], *, since: float) -> tuple[float, dict] | None:
    cutoff = datetime.fromtimestamp(since, timezone.utc).isoformat()
    with _conn() as c:
        rows = c.execute(
            "SELECT ts, provider_usage FROM usage_snapshots WHERE ts >= ? ORDER BY ts DESC, id DESC",
            (cutoff,),
        )
        for row in rows:
            try:
                providers = json.loads(row["provider_usage"] or "{}")
                timestamp = datetime.fromisoformat(row["ts"]).timestamp()
            except (ValueError, TypeError):
                continue
            if not isinstance(providers, dict):
                continue
            selected = {key: providers[key] for key in provider_ids if key in providers}
            if selected:
                return timestamp, selected
    return None


def _quota_policy_history_schema(connection: sqlite3.Connection) -> None:
    connection.executescript(
        """CREATE TABLE IF NOT EXISTS quota_policy_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            effective_from REAL NOT NULL,
            policy_json TEXT NOT NULL,
            source TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_quota_policy_history_effective
            ON quota_policy_history(effective_from, id);
        """
    )


def append_quota_policy_history(
    policy: dict,
    effective_from: float,
    *,
    source: str = "observed",
    path: Path | None = None,
) -> bool:
    """Append a rule snapshot only when it differs from the last known rule."""
    policy_json = json.dumps(policy, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    with _conn(path) as connection:
        _quota_policy_history_schema(connection)
        connection.execute("BEGIN IMMEDIATE")
        latest = connection.execute(
            "SELECT policy_json FROM quota_policy_history ORDER BY effective_from DESC, id DESC LIMIT 1"
        ).fetchone()
        if latest and latest[0] == policy_json:
            return False
        connection.execute(
            "INSERT INTO quota_policy_history(effective_from, policy_json, source) VALUES (?, ?, ?)",
            (float(effective_from), policy_json, source),
        )
        return True


def initialize_quota_policy_history(
    reconstructed: list[dict],
    current_policy: dict,
    *,
    effective_from: float,
    path: Path | None = None,
) -> int:
    """Seed a new history from evidenced past rules, then append the live startup rule."""
    inserted = 0
    with _conn(path) as connection:
        _quota_policy_history_schema(connection)
        connection.execute("BEGIN IMMEDIATE")
        has_reconstruction = connection.execute(
            "SELECT 1 FROM quota_policy_history WHERE source LIKE 'reconstructed:%' LIMIT 1"
        ).fetchone()
        if not has_reconstruction:
            for item in sorted(reconstructed, key=lambda event: event["effective_from"]):
                policy_json = json.dumps(
                    item["policy"], sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                )
                connection.execute(
                    "INSERT INTO quota_policy_history(effective_from, policy_json, source) VALUES (?, ?, ?)",
                    (float(item["effective_from"]), policy_json, str(item["source"])),
                )
                inserted += 1
        policy_json = json.dumps(
            current_policy, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
        )
        latest = connection.execute(
            "SELECT policy_json FROM quota_policy_history ORDER BY effective_from DESC, id DESC LIMIT 1"
        ).fetchone()
        if not latest or latest[0] != policy_json:
            connection.execute(
                "INSERT INTO quota_policy_history(effective_from, policy_json, source) VALUES (?, ?, 'startup')",
                (float(effective_from), policy_json),
            )
            inserted += 1
    return inserted


def correct_v745_quota_policy_history_effective_from(path: Path | None = None) -> str:
    """Correct the V-744 probe row to the V-745 owner-reported restart time."""
    wrong_effective_from = 1791366137.5606716
    restart_effective_from = 1791369761.0
    with _conn(path) as connection:
        if not connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='quota_policy_history'"
        ).fetchone():
            logger.info("V-745 quota history correction skipped: table is absent")
            return "table_absent"
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            "SELECT effective_from, policy_json, source FROM quota_policy_history WHERE id=1"
        ).fetchone()
        if row is None:
            logger.info("V-745 quota history correction skipped: row id=1 is absent")
            return "row_absent"
        if float(row[0]) == restart_effective_from:
            logger.info("V-745 quota history correction already applied: row id=1")
            return "already_corrected"
        policy = json.loads(row[1])
        matches_probe = (
            abs(float(row[0]) - wrong_effective_from) < 0.001
            and row[2] == "observed"
            and policy.get("claude_weekly_shift_hours") == 8.0
            and policy.get("claude_day_start_hour") == 8.0
            and policy.get("claude_night_quota_share") == 0.057
        )
        if not matches_probe:
            logger.warning("V-745 quota history correction skipped: row id=1 did not match probe")
            return "row_mismatch"
        connection.execute(
            "UPDATE quota_policy_history SET effective_from=? WHERE id=1 AND effective_from=?",
            (restart_effective_from, float(row[0])),
        )
        logger.warning(
            "V-745 quota history correction applied: id=1 effective_from %.6f -> %.0f",
            float(row[0]), restart_effective_from,
        )
        return "corrected"


def quota_policy_history_for_window(start: float, end: float, *, path: Path | None = None) -> list[dict]:
    """Return the last policy at/before the window and each change through its end."""
    with _conn(path) as connection:
        if not connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='quota_policy_history'"
        ).fetchone():
            return []
        previous = connection.execute(
            """SELECT effective_from, policy_json, source FROM quota_policy_history
               WHERE effective_from <= ? ORDER BY effective_from DESC, id DESC LIMIT 1""",
            (float(start),),
        ).fetchone()
        changes = connection.execute(
            """SELECT effective_from, policy_json, source FROM quota_policy_history
               WHERE effective_from > ? AND effective_from <= ? ORDER BY effective_from, id""",
            (float(start), float(end)),
        ).fetchall()
    rows = ([previous] if previous else []) + list(changes)
    return [
        {"effective_from": float(row[0]), "policy": json.loads(row[1]), "source": row[2]}
        for row in rows
    ]


def usage_exchange_rate(hours: int = 72, min_five_hour_pct: float = 30.0) -> dict | None:
    """Сколько п.п. недельного окна съедает 1 п.п. пятичасового — по своей же истории (#162)."""
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    with _conn() as c:
        rows = c.execute(
            "SELECT ts, five_hour_pct, seven_day_pct, five_hour_resets_at, seven_day_resets_at"
            " FROM usage_snapshots WHERE ts > ? ORDER BY ts ASC", (cutoff,)
        ).fetchall()
    clean = []
    for row in rows:
        if row["five_hour_pct"] is None or row["seven_day_pct"] is None:
            continue
        if (row["five_hour_pct"] == 0 and row["seven_day_pct"] == 0
                and not (row["five_hour_resets_at"] or "")
                and not (row["seven_day_resets_at"] or "")):
            continue
        clean.append((datetime.fromisoformat(row["ts"]),
                      float(row["five_hour_pct"]), float(row["seven_day_pct"])))
    five = seven = 0.0
    for (t1, a5, a7), (t2, b5, b7) in zip(clean, clean[1:]):
        if (t2 - t1).total_seconds() > 1800:
            continue
        five += max(0.0, b5 - a5)
        seven += max(0.0, b7 - a7)
    if five < min_five_hour_pct or seven <= 0:
        return None
    return {"rate": seven / five, "five_hour_pct_sum": five,
            "seven_day_pct_sum": seven, "window_hours": hours}


def latest_profile_observations(profiles, wanted: set[str], now: float) -> dict:
    """One indexed pass over at most a weekly window, bypassing the chart grid."""
    from app.usage_profiles import current_windows

    cutoff = datetime.fromtimestamp(now - 7 * 86400, timezone.utc).isoformat()
    end = datetime.fromtimestamp(now, timezone.utc).isoformat()
    found = {}
    fallback = {}
    with _conn() as c:
        rows = c.execute(
            "SELECT ts, provider_usage FROM usage_snapshots WHERE ts >= ? AND ts <= ? "
            "ORDER BY ts DESC, id DESC", (cutoff, end),
        )
        for row in rows:
            try:
                ts = datetime.fromisoformat(row["ts"]).timestamp()
                providers = json.loads(row["provider_usage"] or "{}")
            except (ValueError, TypeError):
                continue
            if not isinstance(providers, dict):
                continue
            for obs in profiles.normalize(providers, ts).values():
                pid = obs["profile_id"]
                if pid not in wanted or not obs["windows"]:
                    continue
                if current_windows(obs["windows"], obs["observed_at"], now):
                    found.setdefault(pid, obs)
                elif 0 < obs["observed_at"] <= now:
                    prev = fallback.get(pid)
                    if prev is None or obs["observed_at"] > prev["observed_at"]:
                        fallback[pid] = obs
            if len(found) == len(wanted):
                break
    return {**fallback, **found}


def _usage_providers_from_row(row: dict) -> dict:
    try:
        providers = json.loads(row.pop("provider_usage", "{}") or "{}")
    except (ValueError, TypeError):
        providers = {}
    if isinstance(providers, dict) and providers:
        return providers
    windows = []
    # NULL в колонке = источник молчал (#150). Окно без числа — не точка данных:
    # отдать его с `utilization: None` значило бы переложить ноль на потребителя.
    fh_pct, sd_pct = row.get("five_hour_pct"), row.get("seven_day_pct")
    if fh_pct is not None:
        windows.append({
            "id": "five_hour", "label": "5h",
            "utilization": fh_pct,
            "window_minutes": 300,
            "resets_at": row.get("five_hour_resets_at") or None,
        })
    if sd_pct is not None:
        windows.append({
            "id": "seven_day", "label": "7d",
            "utilization": sd_pct,
            "window_minutes": 10080,
            "resets_at": row.get("seven_day_resets_at") or None,
        })
    return {"anthropic": {"label": "Claude", "windows": windows}} if windows else {}


def usage_history_oldest_ts() -> str:
    """Время самого первого снимка — по нему фронт понимает, есть ли что грузить дальше."""
    with _conn() as c:
        row = c.execute("SELECT ts FROM usage_snapshots ORDER BY id ASC LIMIT 1").fetchone()
        return row["ts"] if row else ""


def usage_history_ts_before(ts: str) -> str:
    """Ближайший снимок старше ts. Окно навигации привязано к данным, а не к календарю."""
    with _conn() as c:
        row = c.execute(
            "SELECT ts FROM usage_snapshots WHERE ts < ? ORDER BY ts DESC LIMIT 1", (ts,)
        ).fetchone()
        return row["ts"] if row else ""


def usage_get_history(hours: int = 24, step_minutes: int = 5, until: str = "", *,
                      profile_timeline=None) -> list[dict]:
    # until — правая граница окна, исключительно: фронт передаёт время самой старой
    # уже загруженной точки, и следующий кусок обязан к ней примыкать, а не дублировать её.
    end = datetime.fromisoformat(until) if until else datetime.now(timezone.utc)
    cutoff = (end - timedelta(hours=hours)).isoformat()
    with _conn() as c:
        rows = c.execute(
            "SELECT * FROM usage_snapshots WHERE ts > ? AND ts < ? ORDER BY ts ASC",
            (cutoff, end.isoformat()),
        ).fetchall()
        raw = []
        for db_row in rows:
            row = dict(db_row)
            row["providers"] = _usage_providers_from_row(row)
            if profile_timeline is not None:
                profile_timeline.add(row)
            raw.append(row)
    if not raw:
        return []
    step = timedelta(minutes=step_minutes)
    # Дольше двух шагов тянуть последнее значение нельзя: снимки регулярно
    # прерываются на часы (ночь, рестарт), и forward-fill рисовал ровную линию
    # там, где данных не было вовсе. Точку не выдаём — на графике будет разрыв.
    stale_limit = step * 2
    start = datetime.fromisoformat(raw[0]["ts"]).replace(tzinfo=timezone.utc)
    grid: list[dict] = []
    ri = 0
    t = start
    prev = raw[0]
    prev_ts = start
    while t < end:
        # Step-forward interpolation: for each grid point, use the last known
        # snapshot at or before that time — matches "last-value" chart semantics
        while ri < len(raw) - 1:
            next_ts = datetime.fromisoformat(raw[ri + 1]["ts"]).replace(tzinfo=timezone.utc)
            if next_ts > t:
                break
            ri += 1
            prev = raw[ri]
            prev_ts = next_ts
        if t - prev_ts <= stale_limit:
            # Static charts need the stored time, not the time of a carried grid value.
            grid.append({**prev, "ts": t.isoformat(), "sample_ts": prev["ts"]})
        t += step
    if not grid or grid[-1].get("id") != raw[-1].get("id"):
        grid.append(raw[-1])
    return grid


def find_merge_proof(scope: str, branch: str) -> dict | None:
    """Доказательство, что ветка УЖЕ слита в базу (#61).

    После сквош-мержа git этого доказать не может: предок не сохраняется, а сравнение
    деревьев (`branch_content_status`) даёт «конфликт», как только база правит те же
    строки. Единственный надёжный источник — наша собственная запись об операции.

    Возвращает {"heads": [...], "operation_id": ...} с головами, на которых мерж
    состоялся: принятой при приёме операции и фактически слитой (они расходятся, когда
    воркер дописал коммит во время ожидания хода — BENIGN_ADVANCE из #17).
    """
    scope = (scope or "").rstrip("/")
    with _conn() as c:
        row = c.execute(
            """SELECT operation_id, accepted_worker_head, result_json
                 FROM merge_operations
                WHERE scope = ? AND accepted_worker_branch = ?
                  AND state = 'SUCCEEDED' AND commit_point = 'REACHED'
                ORDER BY rowid DESC LIMIT 1""",
            (scope, branch),
        ).fetchone()
    if not row:
        return None
    heads = {row["accepted_worker_head"]}
    try:
        merged = (json.loads(row["result_json"]).get("git") or {}).get("worker_head")
    except (ValueError, TypeError, AttributeError):
        merged = None
    if merged:
        heads.add(merged)
    return {"operation_id": row["operation_id"], "heads": sorted(h for h in heads if h)}


# Потолок фактов на сессию. Цифра НЕ измерена: недоставки редки по построению, мерить
# было бы не на чем. Переполнение не отбрасывается молча — оно сворачивается в видимую
# строку, поэтому реальный масштаб станет виден на первом же инциденте (#50).
FACTS_PER_SESSION = 20


def enqueue_fact(session_id: str, dedupe_key: str, text: str) -> bool:
    """Поставить в очередь ФАКТ недоставки для сессии. Повтор того же события — не дубль.

    Очередь durable намеренно: недоставка и рестарт — один и тот же сценарий, и очередь
    в памяти (`_pending_messages`, P1 из #35) терялась бы ровно тогда, когда нужна.
    """
    with _conn() as c:
        cur = c.execute(
            """INSERT INTO undelivered_facts (session_id, dedupe_key, text, created_at)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(session_id, dedupe_key) DO NOTHING""",
            (session_id, dedupe_key, text, datetime.now(timezone.utc).isoformat()),
        )
        return cur.rowcount == 1


def peek_facts(session_id: str, limit: int = FACTS_PER_SESSION) -> dict:
    """Факты для показа агенту: последние `limit` плюс число свёрнутых старых.

    Ключи возвращаются ВСЕ, включая свёрнутые: их существование агенту сообщено, значит
    гасить надо и их — иначе счётчик «и ещё N» рос бы вечно.
    """
    with _conn() as c:
        rows = c.execute(
            """SELECT dedupe_key, text, created_at FROM undelivered_facts
                WHERE session_id = ? ORDER BY id""",
            (session_id,),
        ).fetchall()
    if not rows:
        return {"facts": [], "collapsed": 0, "keys": []}
    shown = rows[-limit:] if limit > 0 else []
    return {
        "facts": [{"text": r["text"], "created_at": r["created_at"]} for r in shown],
        "collapsed": len(rows) - len(shown),
        "keys": [r["dedupe_key"] for r in rows],
    }


def ack_facts(session_id: str, keys: list[str]) -> int:
    """Погасить факты, которые ДОШЛИ. Зовётся только после возврата из backend.send."""
    if not keys:
        return 0
    with _conn() as c:
        cur = c.execute(
            f"DELETE FROM undelivered_facts WHERE session_id = ? AND dedupe_key IN "
            f"({','.join('?' * len(keys))})",
            (session_id, *keys),
        )
        return cur.rowcount


# ── Глобальный лок полного прогона тестов: не больше одной строки test_lock на scope ──

def _same_lock_holder(row, holder: str, holder_session_id: str) -> bool:
    """Тот же держатель?

    По НЕИЗМЕНЯЕМОМУ id, когда он известен обеим сторонам: имя агента меняется
    `rename_worker` и может быть занято другим агентом — тогда сравнение по строке либо
    не даёт снять свой лок, либо даёт снять ЧУЖОЙ. Строка от старого сервера id не имеет,
    и для неё остаётся сравнение по имени — иначе живой лок стал бы неснимаемым в окне
    между мержем и рестартом.
    """
    stored_id = row["holder_session_id"] if "holder_session_id" in row.keys() else ""
    if stored_id and holder_session_id:
        return stored_id == holder_session_id
    return row["holder"] == holder


def acquire_test_lock(scope: str, holder: str, reason: str = "",
                      holder_session_id: str = "") -> tuple[bool, str | None]:
    """Взять лок полного прогона тестов в scope → (взят ли, держатель до вызова).

    (True, None) — лок был свободен; (True, holder) — повторный захват тем же
    держателем продлил лок и заменил reason; (False, держатель) — лок чужой и не тронут.
    Вставка идёт первой: при гонке двух захватов PRIMARY KEY scope пропускает одну.
    """
    taken_at = datetime.now(timezone.utc).isoformat()
    with _conn() as connection:
        inserted = connection.execute(
            "INSERT INTO test_lock (scope, holder, holder_session_id, reason, acquired_at) "
            "VALUES (?, ?, ?, ?, ?) ON CONFLICT(scope) DO NOTHING",
            (scope, holder, holder_session_id, reason, taken_at),
        ).rowcount
        if inserted:
            return True, None
        current = connection.execute(
            "SELECT * FROM test_lock WHERE scope = ?", (scope,),
        ).fetchone()
        if not _same_lock_holder(current, holder, holder_session_id):
            return False, current["holder"]
        # Имя держателя могло смениться с момента захвата — показываем текущее.
        connection.execute(
            "UPDATE test_lock SET holder = ?, holder_session_id = ?, reason = ?, "
            "acquired_at = ? WHERE scope = ?",
            (holder, holder_session_id or current["holder_session_id"], reason, taken_at, scope),
        )
    return True, holder


def release_test_lock(scope: str, holder: str, holder_session_id: str = "") -> bool:
    """Снять лок. Снимает только его держатель; True — лок был его и удалён."""
    with _conn() as connection:
        current = connection.execute(
            "SELECT * FROM test_lock WHERE scope = ?", (scope,),
        ).fetchone()
        mine = current is not None and _same_lock_holder(current, holder, holder_session_id)
        if mine:
            connection.execute("DELETE FROM test_lock WHERE scope = ?", (scope,))
    return mine


def get_test_lock(scope: str) -> dict[str, str] | None:
    """Лок scope словарём со всеми колонками; None — лок свободен."""
    with _conn() as connection:
        found = connection.execute(
            "SELECT * FROM test_lock WHERE scope = ?", (scope,),
        ).fetchone()
    return dict(found) if found is not None else None


# ── Shared runtime reattach seam (PR-2A Hub T3, PR-2C Antigravity, PR-3C Runner) ──

_INACTIVE_ATTACHMENT_PHASES = ("completed", "cleared", "closed", "cancelled")


def _format_runtime_attachment_row(row) -> dict:
    item = dict(row)
    raw = item.get("payload_json") or "{}"
    try:
        parsed = json.loads(raw)
        item["payload"] = parsed if isinstance(parsed, dict) else {}
    except (TypeError, ValueError):
        item["payload"] = {}
    return item


def _older_checkpoint(new: dict, previous: dict) -> bool:
    # after_seq is the durable replay cursor. Received frames can be ahead of it.
    return any(int(new.get(key) or 0) < int(previous.get(key) or 0)
               for key in ("after_seq", "last_seen_seq"))


@dataclass
class _AttachmentWrite:
    action: str
    kind: str
    turn: str
    phase: str
    payload: dict
    done: asyncio.Future


# One drain per session, including across backend replacement. Only the event
# loop mutates the queue. An abandoned waiter never cancels an in-flight write.
_attachment_writers: dict[tuple, tuple[deque[_AttachmentWrite], asyncio.Task]] = {}


def queue_runtime_attachment(
    session_id: str, action: str, runtime_kind: str, turn_ref: str, phase: str, payload: dict,
) -> asyncio.Future:
    """Return a commit receipt. Only adjacent progress updates share a receipt."""
    if action not in ("upsert", "clear", "clear_if_known"):
        raise ValueError("Invalid runtime attachment operation")
    if not turn_ref:
        raise ValueError("Runtime attachment requires a turn reference")
    loop = asyncio.get_running_loop()
    key = (loop, DB_PATH, session_id)
    writer = _attachment_writers.get(key)
    pending = writer[0] if writer else deque()
    if pending and action == "upsert" and phase == "active":
        last = pending[-1]
        if (last.action, last.kind, last.turn, last.phase) == (action, runtime_kind, turn_ref, phase):
            if not _older_checkpoint(payload, last.payload):
                last.payload = dict(payload)
            return last.done
    done = loop.create_future()
    pending.append(_AttachmentWrite(action, runtime_kind, turn_ref, phase, dict(payload), done))
    if writer is None:
        _attachment_writers[key] = pending, loop.create_task(_drain_attachments(key, pending))
    return done


async def drain_runtime_attachments(session_id: str) -> None:
    writer = _attachment_writers.get((asyncio.get_running_loop(), DB_PATH, session_id))
    if writer:
        await asyncio.shield(writer[1])


async def _drain_attachments(key, pending):
    _, path, session_id = key
    try:
        while pending:
            item = pending.popleft()
            if item.phase == "submitting" and item.done.cancelled():
                continue
            try:
                if item.action == "upsert":
                    await run_session_db(
                        runtime_attachment_upsert, session_id, item.kind, item.turn, item.phase,
                        item.payload, path=path, checkpoint=True,
                    )
                else:
                    await run_session_db(
                        runtime_attachment_delete, session_id, turn_ref=item.turn or None,
                        path=path, preserve_unknown=item.action == "clear_if_known",
                    )
            except asyncio.CancelledError:
                item.done.cancel()
                raise
            except Exception as exc:
                logger.warning("runtime attachment %s failed for %s: %s", item.action, session_id, exc)
                if not item.done.done():
                    item.done.set_exception(exc)
                    item.done.exception()  # Background checkpoints may have no waiter.
            else:
                if not item.done.done():
                    item.done.set_result(None)
    finally:
        _attachment_writers.pop(key, None)
        for item in pending:
            item.done.cancel()


def runtime_attachment_upsert(
    session_id: str,
    runtime_kind: str,
    turn_ref: str,
    phase: str,
    payload: dict | str | None = None,
    *,
    path: Path | None = None,
    checkpoint: bool = False,
) -> dict | None:
    """Insert or update an active runtime attachment for `session_id`."""
    if not session_id or not runtime_kind or not turn_ref or not phase:
        raise ValueError("session_id, runtime_kind, turn_ref, and phase are required")
    if payload is None:
        payload_json = "{}"
    elif isinstance(payload, str):
        payload_json = payload
    else:
        payload_json = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    now = datetime.now(timezone.utc).isoformat()
    with _conn(path) as connection:
        if checkpoint:
            # Only submission may create or replace a row. Check under the same
            # writer lock so a stale callback cannot undo a delete or a new turn.
            connection.execute("BEGIN IMMEDIATE")
            current = connection.execute(
                "SELECT runtime_kind, turn_ref, phase, payload_json FROM runtime_attachments WHERE session_id=?",
                (session_id,),
            ).fetchone()
            same_turn = current and (current["runtime_kind"], current["turn_ref"]) == (runtime_kind, turn_ref)
            initial = {"acp_mux": "submitting", "runner_jsonrpc": "starting", "hub": "prepared"}.get(runtime_kind)
            if initial and phase != initial and not same_turn:
                return None
            if same_turn:
                if phase == "submitting" and current["phase"] != "submitting":
                    raise ValueError("ACP step already submitted")
                if _older_checkpoint(json.loads(payload_json), json.loads(current["payload_json"])):
                    return None
        connection.execute(
            """INSERT INTO runtime_attachments
               (session_id, runtime_kind, turn_ref, phase, payload_json, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(session_id) DO UPDATE SET
                   runtime_kind = excluded.runtime_kind,
                   turn_ref = excluded.turn_ref,
                   phase = excluded.phase,
                   payload_json = excluded.payload_json,
                   created_at = CASE
                       WHEN runtime_attachments.turn_ref = excluded.turn_ref
                       THEN runtime_attachments.created_at
                       ELSE excluded.created_at
                   END,
                   updated_at = excluded.updated_at""",
            (session_id, runtime_kind, turn_ref, phase, payload_json, now, now),
        )
        row = connection.execute(
            """SELECT session_id, runtime_kind, turn_ref, phase, payload_json, created_at, updated_at
                 FROM runtime_attachments
                WHERE session_id = ?""",
            (session_id,),
        ).fetchone()
    return _format_runtime_attachment_row(row)


def runtime_attachment_get(session_id: str, *, path: Path | None = None) -> dict | None:
    if not session_id:
        return None
    with _conn(path) as connection:
        row = connection.execute(
            """SELECT session_id, runtime_kind, turn_ref, phase, payload_json, created_at, updated_at
                 FROM runtime_attachments
                WHERE session_id = ?""",
            (session_id,),
        ).fetchone()
    return _format_runtime_attachment_row(row) if row is not None else None


def runtime_attachment_delete(
    session_id: str,
    *,
    turn_ref: str | None = None,
    path: Path | None = None,
    preserve_unknown: bool = False,
) -> bool:
    if not session_id:
        return False
    with _conn(path) as connection:
        if turn_ref:
            cur = connection.execute(
                """DELETE FROM runtime_attachments WHERE session_id = ? AND turn_ref = ?
                   AND (? = 0 OR phase != 'unknown_submission')""",
                (session_id, turn_ref, preserve_unknown),
            )
        else:
            cur = connection.execute(
                "DELETE FROM runtime_attachments WHERE session_id = ?",
                (session_id,),
            )
        return cur.rowcount > 0


def runtime_attachment_list_active(
    *,
    runtime_kind: str | None = None,
    path: Path | None = None,
) -> list[dict]:
    placeholders = ",".join("?" for _ in _INACTIVE_ATTACHMENT_PHASES)
    params: list[object] = list(_INACTIVE_ATTACHMENT_PHASES)
    sql = (
        "SELECT session_id, runtime_kind, turn_ref, phase, payload_json, created_at, updated_at "
        f"FROM runtime_attachments WHERE phase NOT IN ({placeholders})"
    )
    if runtime_kind:
        sql += " AND runtime_kind = ?"
        params.append(runtime_kind)
    sql += " ORDER BY updated_at ASC, session_id ASC"
    with _conn(path) as connection:
        rows = connection.execute(sql, params).fetchall()
    return [_format_runtime_attachment_row(row) for row in rows]


class RuntimeReceiptConflictError(RuntimeError):
    """Raised when a replayed `(turn_ref, seq)` carries a different `payload_hash`."""

    def __init__(
        self,
        turn_ref: str,
        seq: int,
        *,
        expected_hash: str,
        actual_hash: str,
    ) -> None:
        self.turn_ref = turn_ref
        self.seq = int(seq)
        self.expected_hash = expected_hash
        self.actual_hash = actual_hash
        super().__init__(
            f"Conflicting runtime event receipt for turn_ref={turn_ref!r} seq={seq}: "
            f"expected payload_hash={expected_hash!r}, got {actual_hash!r}"
        )


def runtime_event_last_seq(turn_ref: str, *, path: Path | None = None) -> int:
    """Return the highest committed `seq` for `turn_ref`, or 0 if none."""
    if not turn_ref:
        return 0
    with _conn(path) as connection:
        row = connection.execute(
            "SELECT COALESCE(MAX(seq), 0) AS max_seq FROM runtime_event_receipts WHERE turn_ref = ?",
            (turn_ref,),
        ).fetchone()
    return int(row["max_seq"]) if row is not None and row["max_seq"] is not None else 0


def _insert_runtime_log_in_tx(
    connection: sqlite3.Connection,
    entry: dict,
    default_event_id: str,
    default_ts: datetime,
) -> int:
    from app.events import MessageProvenance

    session_id = str(entry["session_id"])
    log_type = str(entry["type"])
    content = str(entry.get("content", ""))
    event_id = str(entry.get("event_id") or default_event_id)
    ts_val = entry.get("ts")
    if isinstance(ts_val, datetime):
        ts_dt = ts_val
        ts_iso = ts_val.isoformat()
    elif isinstance(ts_val, str) and ts_val:
        ts_dt = default_ts
        ts_iso = ts_val
    else:
        ts_dt = default_ts
        ts_iso = default_ts.isoformat()
    provenance = entry.get("provenance")
    if log_type == "user_message" and provenance is None:
        raise ValueError("user_message provenance is required")
    if provenance is not None and not isinstance(provenance, MessageProvenance):
        raise TypeError("provenance must be MessageProvenance")
    if provenance is None:
        origin, origin_detail = "unknown", '{"senders":["unknown"]}'
    else:
        origin, origin_detail = provenance.to_storage()
    tool_use_id = entry.get("tool_use_id")
    tool_name = entry.get("tool_name")
    tool_is_error = entry.get("tool_is_error")
    tool_raw_input = entry.get("tool_raw_input")
    invocation_id = entry.get("invocation_id")
    invocation_seq = entry.get("invocation_seq")
    cur = connection.execute(
        """INSERT OR IGNORE INTO logs (
               session_id, ts, type, content, event_id,
               tool_use_id, tool_name, tool_is_error, origin, origin_detail, tool_raw_input_json,
               invocation_id, invocation_seq
           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            session_id,
            ts_iso,
            log_type,
            content,
            event_id,
            tool_use_id,
            tool_name,
            None if tool_is_error is None else int(tool_is_error),
            origin,
            origin_detail,
            None if tool_raw_input is None else json.dumps(tool_raw_input, ensure_ascii=False),
            invocation_id,
            invocation_seq,
        ),
    )
    if cur.rowcount == 0 and event_id:
        existing = log_id_for_event(connection, session_id, event_id)
        if existing is not None:
            return existing
    if cur.rowcount == 1 and log_type == "user_message" and provenance is not None and provenance.origin == "user":
        _record_owner_message_activity(
            connection, int(cur.lastrowid), session_id, ts_dt, len(content or ""), provenance,
        )
    return int(cur.lastrowid)


# One thread owns one connection. SQLite serializes writers anyway, and opening
# the database and loading its schema for every token can swamp the HTTP pool.
_receipt_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="runtime-receipts")
_receipt_db: sqlite3.Connection | None = None
_receipt_identity: tuple[Path, int, int] | None = None


def _close_receipt_db():
    global _receipt_db, _receipt_identity
    if _receipt_db is not None:
        _receipt_db.close()
        _receipt_db = None
        _receipt_identity = None


async def close_receipt_writer():
    # Order close after any already submitted commits, on their owning thread.
    await asyncio.get_running_loop().run_in_executor(_receipt_executor, _close_receipt_db)


@contextmanager
def _receipt_transaction(path: Path):
    """Only called on the receipt executor. Never retain a failed transaction."""
    global _receipt_db, _receipt_identity
    try:
        if _receipt_db is not None:
            try:
                st = path.stat()
            except FileNotFoundError:
                _close_receipt_db()
            else:
                if _receipt_identity != (path, st.st_dev, st.st_ino):
                    _close_receipt_db()
        if _receipt_db is None:
            _receipt_db = _conn(path)
            st = path.stat()
            _receipt_identity = (path, st.st_dev, st.st_ino)
        yield _receipt_db
        _receipt_db.commit()
    except BaseException:
        _close_receipt_db()  # rolls back the outstanding transaction
        raise


async def commit_runner_frame(turn_ref, seq, event_id, payload_hash, logs, checkpoint):
    """Await the durable receipt and matching active checkpoint before ACK."""
    return await asyncio.get_running_loop().run_in_executor(
        _receipt_executor, _commit_runner_frame, DB_PATH, turn_ref, seq, event_id,
        payload_hash, logs, checkpoint,
    )


def _commit_runner_frame(path, turn_ref, seq, event_id, payload_hash, logs, checkpoint):
    def write():
        with _receipt_transaction(path) as connection:
            result = commit_runtime_event_receipt(
                turn_ref, seq, event_id, payload_hash, logs, connection=connection,
            )
            if checkpoint is not None:
                session_id, payload = checkpoint
                # A concurrent detach, clear or new turn owns its row. Never
                # recreate it or overwrite a later checkpoint from replay.
                connection.execute(
                    """UPDATE runtime_attachments SET payload_json=?, updated_at=?
                       WHERE session_id=? AND runtime_kind='runner_jsonrpc'
                         AND turn_ref=? AND phase='active'
                         AND COALESCE(json_extract(payload_json, '$.after_seq'), 0) < ?""",
                    (json.dumps(payload, ensure_ascii=False), datetime.now(timezone.utc).isoformat(),
                     session_id, turn_ref, seq),
                )
            return result

    return _run_sqlite_write_with_lock_retry(write)


def commit_runtime_event_receipt(
    turn_ref: str,
    seq: int,
    event_id: str,
    payload_hash: str,
    log_kwargs: dict | list[dict] | None = None,
    *,
    path: Path | None = None,
    connection: sqlite3.Connection | None = None,
) -> dict:
    """Atomically commit a runtime event receipt (and optional log row(s)) in one SQLite transaction.

    - Existing `(turn_ref, seq)` with identical `payload_hash` -> idempotent `{"status": "duplicate", ...}`
      (0 duplicate log inserts).
    - Existing `(turn_ref, seq)` with divergent `payload_hash` -> raises `RuntimeReceiptConflictError`
      (fail-closed, DB unchanged).
    - New `(turn_ref, seq)` -> inserts receipt and optional `logs` row(s) via `INSERT OR IGNORE`
      inside the same `BEGIN IMMEDIATE` transaction.
    """
    if not turn_ref or not event_id or not payload_hash:
        raise ValueError("turn_ref, event_id, and payload_hash are required")
    if isinstance(seq, bool) or not isinstance(seq, int) or seq < 0:
        raise ValueError("seq must be a non-negative integer")

    def _op() -> dict:
        now_dt = datetime.now(timezone.utc)
        now_iso = now_dt.isoformat()
        with (nullcontext(connection) if connection is not None else _conn(path)) as c:
            c.execute("BEGIN IMMEDIATE")
            existing = c.execute(
                """SELECT event_id, payload_hash
                     FROM runtime_event_receipts
                    WHERE turn_ref = ? AND seq = ?""",
                (turn_ref, seq),
            ).fetchone()
            if existing is not None:
                if str(existing["payload_hash"]) != payload_hash:
                    raise RuntimeReceiptConflictError(
                        turn_ref,
                        seq,
                        expected_hash=str(existing["payload_hash"]),
                        actual_hash=payload_hash,
                    )
                existing_log_id = None
                if isinstance(log_kwargs, dict) and log_kwargs.get("session_id"):
                    lookup_eid = str(log_kwargs.get("event_id") or existing["event_id"])
                    existing_log_id = log_id_for_event(c, str(log_kwargs["session_id"]), lookup_eid)
                return {
                    "status": "duplicate",
                    "seq": seq,
                    "event_id": str(existing["event_id"]),
                    "log_id": existing_log_id,
                }

            c.execute(
                """INSERT INTO runtime_event_receipts
                   (turn_ref, seq, event_id, payload_hash, committed_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (turn_ref, seq, event_id, payload_hash, now_iso),
            )
            log_id: int | None = None
            log_ids: list[int] = []
            if isinstance(log_kwargs, dict):
                log_id = _insert_runtime_log_in_tx(c, log_kwargs, event_id, now_dt)
                log_ids.append(log_id)
            elif isinstance(log_kwargs, list):
                for entry in log_kwargs:
                    if isinstance(entry, dict):
                        lid = _insert_runtime_log_in_tx(c, entry, event_id, now_dt)
                        log_ids.append(lid)
                if log_ids:
                    log_id = log_ids[-1]
            result: dict = {
                "status": "committed",
                "seq": seq,
                "event_id": event_id,
                "log_id": log_id,
            }
            if len(log_ids) > 1:
                result["log_ids"] = log_ids
            return result

    return _op() if connection is not None else _run_sqlite_write_with_lock_retry(_op)
