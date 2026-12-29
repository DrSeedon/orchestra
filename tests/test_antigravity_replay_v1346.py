"""Replay synthetic ACP v1 incident transcripts, without a CLI or network."""

import asyncio
import json
from pathlib import Path
import re
import socket
import time
from types import SimpleNamespace

import pytest


FIXTURES = Path(__file__).parent / "fixtures" / "antigravity"
FILES = sorted(FIXTURES.glob("*.jsonl"))
REQUIRED = {
    "v1-normal-tool-turn.jsonl",
    "v1-empty-output-retry.jsonl",
    "v1-steer-cancel-unconfirmed.jsonl",
    "v1-quota-individual-reset.jsonl",
    "v1-late-revision-terminal.jsonl",
    "v1-malformed-and-oversized-frame.jsonl",
}
FRAME_LIMIT = 1024 * 1024
SID = "replay-session"
MODEL = "gemini-4-carbon-medium"
STREAM_FAILURE = "ACP stream ended/invalid; operator recovery required"
QUOTA_DETAIL = "Individual quota reached. Resets in 1h 15m."


def cases(path):
    """Every JSONL record is either a case boundary, wire frame or replay action."""
    result = {}
    current = None
    for line in path.read_text(encoding="utf-8").splitlines():
        row = json.loads(line)
        assert isinstance(row, dict) and len(row) == 1
        if "case" in row:
            current = row["case"]
            assert re.fullmatch(r"[a-z0-9_]+", current)
            assert current not in result
            result[current] = []
        else:
            assert current is not None
            assert next(iter(row)) in {"frame", "raw", "oversized_text_chars", "action"}
            result[current].append(row)
    assert result and all(result.values())
    return result


REPLAYS = [
    pytest.param(case, rows, id=f"{path.stem}/{case}")
    for path in FILES
    for case, rows in cases(path).items()
]


def wire(row):
    if "raw" in row:
        return (row["raw"] + "\n").encode()
    if "oversized_text_chars" in row:
        # Materialize at runtime to exercise asyncio's real readline limit without
        # committing a megabyte of repetitive text to the fixture library.
        assert row["oversized_text_chars"] == FRAME_LIMIT + 1
        frame = {
            "jsonrpc": "2.0", "method": "session/update",
            "params": {"sessionId": SID, "update": {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": "x" * row["oversized_text_chars"]},
            }},
        }
    else:
        frame = row["frame"]
        assert frame["jsonrpc"] == "2.0"
    return (json.dumps(frame, ensure_ascii=False) + "\n").encode()


def test_required_fixture_inventory():
    assert REQUIRED <= {path.name for path in FILES}


# Supplement the canonical secret masker with PII and common credential shapes
# it is not intended to detect. All current fixture text is invented, not scrubbed
# customer text. These checks are tripwires, not a proof of anonymization.
SENSITIVE = re.compile(
    r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b"
    r"|(?:/home/|/Users/|[A-Z]:\\Users\\)"
    r"|\b(?:\d{1,3}\.){3}\d{1,3}\b"
    r"|\+?\d[\d ().-]{8,}\d"
    r"|\b(?:ya29\.|AIza|gh[pousr]_|github_pat_|sk-|xox[baprs]-)[\w-]{12,}"
    r"|\b(?:Bearer|Basic)\s+[\w+/=-]{8,}"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----",
    re.IGNORECASE,
)


def decoded_strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from decoded_strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from decoded_strings(item)


@pytest.mark.parametrize("path", FILES, ids=lambda path: path.stem)
def test_fixture_format_and_pii(path):
    assert re.fullmatch(r"v\d+(?:\.\d+)*-[a-z0-9-]+\.jsonl", path.name)
    for rows in cases(path).values():
        for row in rows:
            # Scan decoded strings, including malformed wire records, so JSON
            # escaping does not conceal email, paths or credential prefixes.
            for value in decoded_strings(row):
                assert not SENSITIVE.search(value), "sensitive pattern in replay fixture"
            if "action" in row:
                assert row["action"] in {"steer", "explicit_retry"}
            elif "raw" in row:
                with pytest.raises(json.JSONDecodeError):
                    json.loads(wire(row))
            elif "oversized_text_chars" in row:
                assert len(wire(row)) > FRAME_LIMIT
            else:
                assert len(wire(row)) <= FRAME_LIMIT


@pytest.mark.parametrize("path", FILES, ids=lambda path: path.stem)
def test_fixture_secret_mask(path):
    from app.secret_mask import mask_secrets

    for rows in cases(path).values():
        for row in rows:
            # Scan actual wire, not just the outer JSON wrapper (which could
            # escape credential assignments inside the malformed-frame record).
            if "action" not in row and "oversized_text_chars" not in row:
                text = wire(row).decode()
                assert mask_secrets(text) == text, "secret-shaped wire payload"
                for value in decoded_strings(row):
                    assert mask_secrets(value) == value, "secret-shaped decoded value"


class ReplayProcess:
    """In-memory subprocess pipes, retaining the real StreamReader frame limit."""

    pid = -123456789  # never passed to a real OS signal operation

    def __init__(self):
        self.returncode = None
        self.stdout = asyncio.StreamReader(limit=FRAME_LIMIT)
        self.stdin = self
        self.writes = []
        self.outgoing = asyncio.Queue()

    def write(self, payload):
        message = json.loads(payload)
        self.writes.append(message)
        self.outgoing.put_nowait(message)

    async def drain(self):
        pass

    async def wait(self):
        self.returncode = -15
        return self.returncode

    async def expect(self, method):
        message = await self.outgoing.get()
        assert message["jsonrpc"] == "2.0"
        assert message["method"] == method
        return message

    def feed(self, row):
        self.stdout.feed_data(wire(row))


async def collect_turn(backend):
    events = [event async for event in backend.events()]
    await backend._task
    assert events[-1].type == "turn_end"
    assert sum(event.type == "turn_end" for event in events) == 1
    return events


def assert_end(events, *, ok, reason, text, model_error=None):
    meta = events[-1].metadata
    assert meta["ok"] is ok
    assert meta["stop_reason"] == reason
    assert meta["assistant_text"] == text
    assert meta.get("model_error") == model_error
    assert meta.get("errors", []) == ([] if model_error is None else [model_error])
    assert "".join(e.content for e in events if e.type == "text") == text


def assert_protocol(events, detail, *, text=""):
    assert_end(events, ok=False, reason="error", text=text, model_error="protocol")
    assert [e.content for e in events if e.type == "error"] == [
        "Antigravity ACP failure: " + detail,
    ]


async def replay_case(case, rows, tmp_path, monkeypatch):
    from app import antigravity_acp as acp, backend_antigravity as agy, db
    from app import models, provider_safety
    from app.events import InjectedMessage, MessageProvenance
    from unittest.mock import AsyncMock

    # Only external environment/transport seams are replaced. The real backend
    # send/_run/_update/_end, ToolReducer, quota parser/cooldown and ACP
    # request/_read/close paths execute unchanged.
    db.init_db()
    home = tmp_path / case
    home.mkdir()
    monkeypatch.setattr(agy, "ANTIGRAVITY_AUTH_HOME", home)
    monkeypatch.setattr(provider_safety, "verify_provider_egress", AsyncMock())
    monkeypatch.setattr(provider_safety, "record_provider_activity", lambda _: None)
    monkeypatch.setattr(models, "is_provider_disabled", lambda _: False)
    monkeypatch.setenv("ANTIGRAVITY_MAX_CONCURRENT_TURNS", "2")
    monkeypatch.setenv("ANTIGRAVITY_PROMPT_START_INTERVAL", "0")
    monkeypatch.setenv("ANTIGRAVITY_PROMPT_IDLE_TIMEOUT", "10")
    monkeypatch.setenv("ANTIGRAVITY_PROMPT_MAX_TIMEOUT", "10")
    monkeypatch.setenv("ORCHESTRA_ACP_STEER_CANCEL_TIMEOUT_S", "0.05")

    def deny_network(*args, **kwargs):
        pytest.fail("replay must never attempt a network connection or DNS lookup")

    async def no_spawn(*args, **kwargs):
        pytest.fail("replay must never launch a subprocess")

    monkeypatch.setattr(socket.socket, "connect", deny_network)
    monkeypatch.setattr(socket.socket, "connect_ex", deny_network)
    monkeypatch.setattr(socket, "getaddrinfo", deny_network)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", no_spawn)
    monkeypatch.setattr(asyncio, "create_subprocess_shell", no_spawn)

    class ObservedProfile(acp.AcpProfile):
        """Observe typed RPC outcomes without modifying request/reader behavior."""

        def __init__(self, path):
            super().__init__(path)
            self.rpc_errors = []
            self.terminals = []

        async def request(self, method, params, **kwargs):
            try:
                result = await super().request(method, params, **kwargs)
            except acp.AcpError as exc:
                self.rpc_errors.append((method, exc))
                raise
            if method == "session/prompt":
                self.terminals.append(result["stopReason"])
            return result

    owner = ObservedProfile(home)
    process = ReplayProcess()

    def fake_killpg(pid, sig):
        assert pid == process.pid, "unexpected attempt to signal a process"

    monkeypatch.setattr(acp.os, "killpg", fake_killpg)
    owner.process = process
    owner._reader = asyncio.create_task(owner._read())
    backend = agy.AntigravityBackend(SimpleNamespace(
        model="antigravity/" + MODEL, cwd=str(home), system_prompt="",
        mcp_servers={}, context_limit=1000, resume_session_id=None, profile="",
    ))
    backend._owner = owner  # attach to the already initialized synthetic transport

    def message(text):
        return InjectedMessage(text, MessageProvenance("user", ("owner",)), "replay-event")

    turns = []
    started = time.time()
    try:
        async with asyncio.timeout(3):
            await backend.send(message("Replay sample."))
            setup = await process.expect("session/new")
            assert setup["id"] == 1
            process.feed({"frame": {"jsonrpc": "2.0", "id": 1, "result": {
                "sessionId": SID,
                "models": {"currentModelId": MODEL, "availableModels": [{"modelId": MODEL}]},
            }}})
            prompt = await process.expect("session/prompt")
            assert prompt["id"] == 2 and prompt["params"]["sessionId"] == SID
            await backend.wait_for_submission()

            for row in rows:
                action = row.get("action")
                if action == "steer":
                    await backend.send(message("Steer sample."))
                    cancel = await process.expect("session/cancel")
                    assert "id" not in cancel and cancel["params"] == {"sessionId": SID}
                    # Unanswered past its budget: the turn is still observed, not failed.
                    await asyncio.sleep(.2)
                    assert not backend._task.done() and not owner.uncertain_sessions
                    process.feed({"frame": {"jsonrpc": "2.0", "id": 2, "result": {"stopReason": "end_turn"}}})
                    follow_up = await process.expect("session/prompt")
                    assert follow_up["params"]["prompt"] == [{"type": "text", "text": "Steer sample."}]
                    process.feed({"frame": {"jsonrpc": "2.0", "id": 3, "result": {"stopReason": "end_turn"}}})
                elif action == "explicit_retry":
                    turns.append(await collect_turn(backend))
                    assert [m["method"] for m in process.writes] == ["session/new", "session/prompt"]
                    # Retrying is a new explicit owner input, never automatic
                    # replay of a terminal/ambiguous prior prompt by the adapter.
                    await backend.send(message("Explicit retry."))
                    retry = await process.expect("session/prompt")
                    assert retry["id"] == 3 and retry["params"]["sessionId"] == SID
                    assert retry["params"]["prompt"] == [{"type": "text", "text": "Explicit retry."}]
                    await backend.wait_for_submission()
                else:
                    process.feed(row)
            turns.append(await collect_turn(backend))

        events = turns[-1]
        methods = [m["method"] for m in process.writes]
        assert methods == ["session/new", "session/prompt"] + (
            ["session/prompt"] if case == "empty" else ["session/cancel", "session/prompt"] if case == "steer" else []
        )
        assert owner.active_turn_count == 0
        assert not owner.listeners and not owner.permission_handlers
        assert not owner._pending and not owner._pending_sessions and not owner._prompt_deadlines
        assert not owner.session_lock(SID).locked()
        assert not backend._accepting_steer

        if case == "normal":
            assert_end(events, ok=True, reason="end_turn", text="Sample checked.")
            assert owner.terminals == ["end_turn"] and not owner.rpc_errors
            assert [e.content for e in events if e.type == "thinking"] == ["Check the sample."]
            results = [e for e in events if e.type == "tool_result"]
            assert len(results) == 1
            assert results[0].metadata["status"] == "completed"
            assert results[0].metadata["native_tool_call_id"] == "replay-tool"
            assert "sample result" in results[0].content
            text_event = next(e for e in events if e.type == "text")
            thought_event = next(e for e in events if e.type == "thinking")
            assert events.index(thought_event) < events.index(results[0]) < events.index(text_event)
            assert [e.content for e in events if e.type == "stream"] == ["Sample ", "checked."]
            assert events[-1].usage.current.tokens == 200
            for key, value in {
                "input_tokens": 120, "output_tokens": 20, "cached_input_tokens": 10,
                "reasoning_tokens": 4, "turn_duration_ms": 2000,
            }.items():
                assert events[-1].metadata[key] == value
        elif case == "empty":
            assert len(turns) == 2
            assert_end(turns[0], ok=False, reason="max_tokens", text="", model_error="max_tokens")
            assert_end(events, ok=True, reason="end_turn", text="Recovered.")
            assert owner.terminals == ["max_tokens", "end_turn"] and not owner.rpc_errors
        elif case == "empty_success":
            # The adapter trusts the terminal, even without assistant chunks.
            # Any user-facing empty-output retry policy belongs above this layer.
            assert_end(events, ok=True, reason="end_turn", text="")
            assert owner.terminals == ["end_turn"] and not owner.rpc_errors
        elif case == "steer":
            assert_end(events, ok=True, reason="end_turn", text="Partial reply.")
            await backend.wait_for_submission()
            assert not owner._late_prompts
            assert owner.terminals == ["end_turn", "end_turn"] and not owner.rpc_errors
        elif case == "quota":
            assert_end(events, ok=False, reason="antigravity_cooldown", text="",
                       model_error="antigravity_cooldown")
            assert len(owner.rpc_errors) == 1
            method, exc = owner.rpc_errors[0]
            assert method == "session/prompt" and type(exc) is acp.AcpQuotaCooldownError
            assert exc.code == -32000 and exc.reset_seconds == 4500
            assert json.loads(exc.raw_error)["message"] == QUOTA_DETAIL
            errors = [e for e in events if e.type == "error"]
            assert len(errors) == 1
            meta = errors[0].metadata
            assert meta["antigravity_quota_cooldown"] is True
            assert meta["reset_seconds"] == 4500
            assert meta["cooldown_until"] == exc.until_ts
            assert meta["raw_error"] == exc.raw_error
            # The existing cooldown includes a safety buffer after reset.
            assert started + 4590 - 1 <= exc.until_ts <= time.time() + 4590 + 1
            cooldown = provider_safety.get_antigravity_cooldown()
            assert cooldown["until"] == exc.until_ts
            assert errors[0].content == str(exc)[:280]
            with pytest.raises(acp.AcpSessionError) as blocked:
                await backend.send(message("Retry during cooldown."))
            assert str(blocked.value) == cooldown["message"]
            assert [m["method"] for m in process.writes] == methods
            assert not owner.terminals
        elif case == "late_revision":
            assert_protocol(events, "ACP RPC rejected; operator recovery required", text="Checking.")
            assert len(owner.rpc_errors) == 1
            method, exc = owner.rpc_errors[0]
            assert method == "session/prompt" and type(exc) is acp.AcpRPCRejected
            assert exc.code == -32603
            results = [e for e in events if e.type == "tool_result"]
            assert len(results) == 1
            result = results[0]
            assert result.metadata["native_tool_call_id"] == "replay-tool"
            assert result.metadata["status"] == "failed" and result.metadata["is_error"]
            assert "file does not exist" in result.content
            if "acp_error_text" in result.metadata:
                assert "file does not exist" in result.metadata["acp_error_text"]
            earlier = [
                e for e in events[:events.index(result)]
                if (e.metadata or {}).get("native_tool_call_id") == "replay-tool"
            ]
            assert earlier
            assert result.metadata["acp_revision"] > earlier[0].metadata["acp_revision"]
            assert not owner.terminals
        elif case == "unknown_update":
            assert_end(events, ok=True, reason="end_turn", text="Still works.")
            assert owner.terminals == ["end_turn"] and not owner.rpc_errors
        elif case in {"malformed_json", "invalid_notification", "oversized"}:
            assert_protocol(events, STREAM_FAILURE)
            assert owner.failure == STREAM_FAILURE and not owner.terminals
            assert len(owner.rpc_errors) == 1
            method, exc = owner.rpc_errors[0]
            assert method == "session/prompt" and type(exc) is acp.AcpError
            assert str(exc) == STREAM_FAILURE
            assert owner.uncertain_sessions == {SID}
        else:
            pytest.fail("no outcome assertions for replay case " + case)

        if case not in {"malformed_json", "invalid_notification", "oversized"}:
            assert not owner.failure and backend.is_alive
        if case not in {"malformed_json", "invalid_notification", "oversized"}:
            assert not owner.uncertain_sessions and not owner._quarantined_slots
    finally:
        if backend._task is not None and not backend._task.done():
            backend._task.cancel()
            await asyncio.gather(backend._task, return_exceptions=True)
        await owner.close("replay finished")
        assert not list(home.rglob("*token*"))


@pytest.mark.asyncio
@pytest.mark.parametrize("case,rows", REPLAYS)
async def test_replay(case, rows, tmp_path, monkeypatch):
    # Independent pytest items keep a fatal frame from suppressing later cases
    # in the same fixture and give every replay its own isolated DB/profile.
    await replay_case(case, rows, tmp_path, monkeypatch)
