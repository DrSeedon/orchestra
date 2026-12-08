"""JSONL session store — resumable, crash-tolerant history.

The JSONL file is the source of truth for resume. Each line is one OpenAI-format
message dict (role/content/tool_calls/tool_call_id) plus optional meta entries.
A partial trailing line (crash mid-write) is skipped on load, never fatal, and is cut
off on disk so the next append starts on a clean line.
"""

import asyncio
import hashlib
import json
import os
import tempfile
import uuid
from pathlib import Path


class SessionStore:
    """One JSONL file per session. Batched append, atomic compact snapshot, tolerant load.

    Concurrency: a single asyncio.Lock guards append/flush so overlapping
    disconnect/interrupt/turn-persistence cannot interleave a partial line.
    """

    def __init__(self, session_dir: str, session_id: str | None = None):
        self._dir = Path(session_dir)
        self.session_id = session_id or self.new_session_id()
        self._path = self._dir / f"{self.session_id}.jsonl"
        self._lock = asyncio.Lock()
        self._fh = None

    @staticmethod
    def new_session_id() -> str:
        # uuid4 — no Date.now()/clock dependency for determinism in tests.
        return uuid.uuid4().hex

    @property
    def path(self) -> Path:
        return self._path

    @property
    def transcript_dir(self) -> Path:
        """Dedicated directory; never share transcript.json across session IDs."""
        return self._dir / self.session_id

    def _ensure_open(self) -> None:
        if self._fh is None:
            self._dir.mkdir(parents=True, exist_ok=True)
            self._fh = open(self._path, "a", encoding="utf-8")

    async def append(self, entry: dict) -> None:
        """Append one JSON entry as a single LF-terminated line, flushed to disk."""
        await self.append_messages([entry])

    async def append_messages(self, messages: list[dict]) -> None:
        """Append a batch with one flush/fsync instead of one disk barrier per message."""
        if not messages:
            return
        lines = [json.dumps(message, ensure_ascii=False) + "\n" for message in messages]
        async with self._lock:
            self._ensure_open()
            fh = self._fh
            assert fh is not None
            fh.writelines(lines)
            fh.flush()
            os.fsync(fh.fileno())

    async def replace_messages(self, messages: list[dict]) -> None:
        """Atomically replace the JSONL snapshot after context compaction.

        Append-only persistence would resurrect discarded history on the next process
        start. The temp file lives beside the target so os.replace stays atomic.
        """
        async with self._lock:
            self._dir.mkdir(parents=True, exist_ok=True)
            if self._fh is not None:
                self._fh.flush()
                os.fsync(self._fh.fileno())
                self._fh.close()
                self._fh = None

            tmp_path: str | None = None
            try:
                with tempfile.NamedTemporaryFile(
                    mode="w", encoding="utf-8", dir=self._dir,
                    prefix=f".{self.session_id}.", suffix=".tmp", delete=False,
                ) as tmp:
                    tmp_path = tmp.name
                    for message in messages:
                        tmp.write(json.dumps(message, ensure_ascii=False) + "\n")
                    tmp.flush()
                    os.fsync(tmp.fileno())
                os.replace(tmp_path, self._path)
                tmp_path = None
                dir_fd = os.open(self._dir, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
            finally:
                if tmp_path is not None:
                    try:
                        os.unlink(tmp_path)
                    except FileNotFoundError:
                        pass

    def load(self) -> list[dict]:
        """Read JSONL → messages; tolerate only a crash-truncated final record.

        Corruption in the middle means later history cannot be trusted and is loud.
        Only OpenAI-message-shaped entries (have a supported role) are returned.
        """
        if not self._path.exists():
            return []
        out: list[dict] = []
        data = self._path.read_bytes()
        lines = data.splitlines(keepends=True)
        nonempty = [i for i, line in enumerate(lines) if line.strip()]
        last_nonempty = nonempty[-1] if nonempty else -1
        offset = 0
        repair_at: int | None = None
        for index, raw in enumerate(lines):
            start, offset = offset, offset + len(raw)
            ln = raw.strip()
            if not ln:
                continue
            try:
                obj = json.loads(ln.decode("utf-8"))
            except (ValueError, TypeError) as exc:
                if index == last_nonempty:
                    # Crash mid-write. Cut the torn record off the DISK too: the next
                    # append would otherwise glue its JSON to it, and the following load
                    # would find that glued line in the middle and refuse the whole file.
                    repair_at = start
                    continue
                raise RuntimeError(
                    f"corrupt harness session {self.session_id}: invalid JSONL line {index + 1}"
                ) from exc
            if isinstance(obj, dict) and obj.get("role") in ("user", "assistant", "tool", "system"):
                out.append(obj)
        if repair_at is not None:
            self._repair_tail(truncate_to=repair_at)
        elif data and not data.endswith(b"\n"):
            # A complete last record without its LF: terminate it before anything is appended.
            self._repair_tail(terminate=True)
        return out

    def _repair_tail(self, *, truncate_to: int | None = None, terminate: bool = False) -> None:
        with open(self._path, "r+b") as f:
            if truncate_to is not None:
                f.truncate(truncate_to)
                f.seek(0, os.SEEK_END)
                if truncate_to and not self._ends_with_lf(f):
                    f.write(b"\n")
            elif terminate:
                f.seek(0, os.SEEK_END)
                f.write(b"\n")
            f.flush()
            os.fsync(f.fileno())

    @staticmethod
    def _ends_with_lf(f) -> bool:
        end = f.tell()
        if end == 0:
            return True
        f.seek(end - 1)
        last = f.read(1)
        f.seek(0, os.SEEK_END)
        return last == b"\n"

    async def close(self) -> None:
        async with self._lock:
            if self._fh is not None:
                try:
                    self._fh.flush()
                    os.fsync(self._fh.fileno())
                finally:
                    self._fh.close()
                    self._fh = None


def _transcript_bytes(messages: list[dict]) -> bytes:
    return (json.dumps(messages, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")


def _atomic_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".transcript-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        os.replace(tmp, path)
        dir_fd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    finally:
        Path(tmp).unlink(missing_ok=True)


def validate_transcript(messages: object) -> None:
    """Validate the harness's stored OpenAI text-message format, not provider wire blocks."""
    if not isinstance(messages, list) or not messages:
        raise ValueError("expected a nonempty message list")
    pending: set[str] = set()
    seen_conversation = False
    for msg in messages:
        if not isinstance(msg, dict) or msg.get("role") not in ("system", "user", "assistant", "tool"):
            raise ValueError("invalid message role")
        role = msg["role"]
        content = msg.get("content")
        allowed = {"role", "content"}
        if role == "assistant":
            allowed |= {"tool_calls", "reasoning_details"}
        elif role == "tool":
            allowed.add("tool_call_id")
        if set(msg) - allowed or "content" not in msg:
            raise ValueError("invalid message fields")
        if role == "system":
            if seen_conversation:
                raise ValueError("system messages must precede conversation")
        else:
            seen_conversation = True
        if role == "tool":
            call_id = msg.get("tool_call_id")
            if not isinstance(call_id, str) or call_id not in pending:
                raise ValueError("orphaned or duplicate tool result")
            pending.remove(call_id)
        elif pending:
            raise ValueError("tool results must immediately follow all assistant calls")
        calls = msg.get("tool_calls", [])
        if not isinstance(calls, list):
            raise ValueError("invalid tool_calls")
        if not isinstance(content, str) and not (role == "assistant" and content is None and calls):
            raise ValueError("invalid message content")
        if "reasoning_details" in msg and not isinstance(msg["reasoning_details"], list):
            raise ValueError("invalid reasoning_details")
        for call in calls:
            if not isinstance(call, dict) or call.get("type") != "function":
                raise ValueError("invalid tool call")
            call_id = call.get("id")
            fn = call.get("function")
            if (not isinstance(call_id, str) or not call_id or call_id in pending
                    or not isinstance(fn, dict) or not isinstance(fn.get("name"), str)
                    or not fn["name"] or not isinstance(fn.get("arguments"), str)):
                raise ValueError("invalid or duplicate tool call")
            try:
                args = json.loads(fn["arguments"])
            except ValueError as exc:
                raise ValueError("invalid tool arguments JSON") from exc
            if not isinstance(args, dict):
                raise ValueError("tool arguments must be an object")
            pending.add(call_id)
    if pending:
        raise ValueError("missing tool results")


class EditableTranscript:
    """Session-private editable projection of canonical history.

    The published snapshot is the SHA baseline and records the exact prefix the
    editor saw. last_good records ONLY a successful LLM request's durable history.
    A candidate is transactional until that request succeeds; the in-memory
    rollback includes any newer messages not present in the published file.
    """

    def __init__(self, session_dir: str | Path):
        self.path = Path(session_dir).resolve() / "transcript.json"
        self.last_good = self.path.parent / ".state" / "transcript.last_good.json"
        self.published = self.path.parent / ".state" / "transcript.published.json"
        self.rollback: list[dict] | None = None

    @staticmethod
    def _sha(data: bytes) -> bytes:
        return hashlib.sha256(data).digest()

    def publish(self, history: list[dict]) -> None:
        data = _transcript_bytes(history)
        if (self.published.is_file() and not self.has_edit()
                and self.published.read_bytes() == data):
            return
        _atomic_bytes(self.path, data)
        _atomic_bytes(self.published, data)

    def has_edit(self) -> bool:
        if not self.published.exists():
            return False
        if self.path.is_symlink() or not self.path.is_file():
            return True
        return self._sha(self.path.read_bytes()) != self._sha(self.published.read_bytes())

    def prepare(self, history: list[dict]) -> tuple[bool, str]:
        """Adopt an edited prefix, leaving the unedited suffix (e.g. this tool batch) intact."""
        if not self.published.exists():
            return False, ""
        try:
            base_bytes = self.published.read_bytes()
            if self.path.is_symlink() or not self.path.is_file():
                raise ValueError("transcript must be a regular file")
            edited_bytes = self.path.read_bytes()
            if self._sha(edited_bytes) == self._sha(base_bytes):
                return False, ""
            base = json.loads(base_bytes)
            edited = json.loads(edited_bytes)
            validate_transcript(edited)
            # System instructions are not stale context. Keep the current system prompt,
            # which the backend may have refreshed between turns.
            systems = lambda items: [m for m in items if m["role"] == "system"]
            conversation = lambda items: [m for m in items if m["role"] != "system"]
            if systems(edited) != systems(base):
                raise ValueError("system instructions cannot be edited")
            old = conversation(base)
            current = conversation(history)
            if current[:len(old)] != old:
                raise ValueError("edited snapshot no longer matches current history")
            candidate = systems(history) + conversation(edited) + current[len(old):]
            validate_transcript(candidate)
            _transcript_bytes(candidate)  # reject non-finite values before any request
            # Deep independent copy: later context compaction or tool mutation cannot
            # corrupt rollback. Prefer last_good and retain messages appended since it.
            self.rollback = self._safe_history(history)
            history[:] = candidate
            return True, ""
        except (ValueError, OSError, TypeError, KeyError) as exc:
            history[:] = self._safe_history(history)
            self.publish(history)
            reason = str(exc) if isinstance(exc, ValueError) else "unreadable transcript"
            return False, f"[harness] transcript edit reverted: {(reason.splitlines() or ['invalid transcript'])[0][:160]}"

    def _safe_history(self, history: list[dict]) -> list[dict]:
        # The current canonical history is never edited in place by the model.
        # Reconstruct from the last successful request plus newer entries when
        # possible; context compaction or a refreshed system prompt can legitimately
        # make the canonical prefix differ from the checkpoint.
        if self.last_good.exists():
            try:
                good = json.loads(self.last_good.read_bytes())
                validate_transcript(good)
            except (OSError, ValueError):
                pass  # canonical in-memory history remains available
            else:
                if history[:len(good)] == good:
                    return json.loads(_transcript_bytes(good + history[len(good):]))
        return json.loads(_transcript_bytes(history))

    def reject(self, history: list[dict]) -> None:
        if self.rollback is not None:
            history[:] = self.rollback
            self.rollback = None

    def accept(self, history: list[dict]) -> None:
        data = _transcript_bytes(history)
        was_edited = self.rollback is not None
        _atomic_bytes(self.last_good, data)
        self.rollback = None
        # If no edit was pending, the model already saw the published file.
        # Do not overwrite an edit that arrived during a streaming request.
        if was_edited or not self.has_edit():
            self.publish(history)
