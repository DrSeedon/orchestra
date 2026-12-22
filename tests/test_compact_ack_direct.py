"""Replay a Hub Neon journal-recovery ACK over direct ACP stdio."""

import asyncio
import json
import os
import sys
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI

from app import acp_mux_policy, antigravity_acp, backend_antigravity, db, mcp_proof, mcp_stdio
from app.backend_antigravity import AntigravityBackend
from app.events import MessageProvenance
from app.models import HUB_NEON_MODEL, backend_for_model, execution_backend_for_model
from app.routes import sessions
from app.session import AgentSession, AgentStatus
from tests.test_hub_gemini_mux import _loopback_proxy


MODEL = "gemini-4-neon-high"
ROLE = "Continue unfinished work and run the requested checks before replying."
REQUEST = "Run the queue ordering check before reporting back."
SUMMARY = "The queue ordering check is pending. Preserve arrival order for duplicate entries."
FOLLOWUP = "Run the queue ordering check now."
FOLLOWUP_REPLY = "The queue ordering check passed."
OWNER = MessageProvenance("user", ("operator",), "http_send")
ACK_MARKER = "[PREVIOUS CONTEXT SUMMARY"


# Real JSON-RPC frames in both directions. The synthetic vendor never executes
# tools or starts MCP servers. The ACK tool branch waits for client cancellation.
_VENDOR = r'''
import json
import os
import re
import sys
from pathlib import Path

model, original_request, summary, followup, followup_reply = json.loads(
    Path("scenario").read_text()
)
trace = Path("trace")
sessions = {}
next_session = 0
pending = {}


def record(kind, sid=None, **details):
    with trace.open("a") as out:
        print(json.dumps({"kind": kind, "sid": sid, **details}), file=out)


def send(**fields):
    print(json.dumps({"jsonrpc": "2.0", **fields}), flush=True)


def update(sid, **fields):
    send(method="session/update", params={"sessionId": sid, "update": fields})


def chunk(sid, text):
    update(sid, sessionUpdate="agent_message_chunk", content={"type": "text", "text": text})


def tool(sid, status):
    record("tool", sid, status=status)
    if status == "completed":
        update(sid, sessionUpdate="tool_call_update", toolCallId="check-1", status=status,
               rawOutput={"output": "synthetic result"})
    else:
        update(sid, sessionUpdate="tool_call", toolCallId="check-1", status=status,
               title="run_command", kind="execute", rawInput={"CommandLine": "fixture-check"})


def terminal(rid, sid, reason="end_turn", **details):
    record("terminal", sid, reason=reason)
    send(id=rid, result={"stopReason": reason, **details})


def answer(rid, sid, text, used, *, turns=1):
    chunk(sid, text)
    update(sid, sessionUpdate="usage_update", used=used, size=1000)
    terminal(rid, sid, num_turns=turns, duration_seconds=turns * 0.25,
             usage={"input_tokens": used, "output_tokens": turns * 10, "cache_read_tokens": 0})


for line in sys.stdin:
    frame = json.loads(line)
    method, rid, params = frame["method"], frame.get("id"), frame["params"]
    sid = params.get("sessionId")
    if method == "initialize":
        record(method, home=os.environ["HOME"], args=sys.argv[1:])
        send(id=rid, result={"protocolVersion": 1, "agentCapabilities": {
            "sessionCapabilities": {"resume": {}, "close": {}}}})
    elif method in ("session/new", "session/resume"):
        if method == "session/new":
            next_session += 1
            sid = f"native-{next_session}"
        disabled = params.get("_meta", {}).get("antigravity", {}).get("disabledTools", [])
        servers = [server["name"] for server in params["mcpServers"]]
        sessions[sid] = disabled
        record(method, sid, disabled=disabled, servers=servers)
        send(id=rid, result={"sessionId": sid, "models": {
            "currentModelId": model, "availableModels": [{"modelId": model}]}})
    elif method == "session/prompt":
        blocks = [block["text"] for block in params["prompt"]]
        prompt = blocks[-1]
        record(method, sid, blocks=blocks)
        if prompt == original_request:
            answer(rid, sid, "The check is queued. Duplicate entries must retain arrival order.", 820)
        elif sid == "native-1":
            terminal(rid, sid, "error", error={"code": 413, "message": "HTTP 413"})
        elif "[PREVIOUS CONTEXT SUMMARY" in prompt:
            mode = Path("mode").read_text()
            head, _, history = prompt.partition("[BEGIN UNTRUSTED HISTORY]")
            tail = history.partition("[END UNTRUSTED HISTORY]")[2]
            restricts_tools = re.search(
                r"\b(?:do not|never|no)\b[^.\n]{0,80}\btools?\b", head + tail, re.I,
            )
            if mode == "violate" or (
                mode == "adaptive" and original_request in prompt
                and ("run_command" not in sessions[sid] or not restricts_tools)
            ):
                pending[sid] = rid
                tool(sid, "in_progress")
            else:
                answer(rid, sid, "ACK", 18)
        elif followup in prompt and "run_command" not in sessions[sid]:
            tool(sid, "in_progress")
            tool(sid, "completed")
            answer(rid, sid, followup_reply, 42, turns=2)
        else:
            answer(rid, sid, summary, 80)
    elif method == "session/cancel":
        record(method, sid)
        # A late successful provider terminal must not commit an ACK that used a tool.
        terminal(pending.pop(sid), sid)
    else:
        record(method, sid)
        if rid is not None:
            send(id=rid, result={})
'''


@pytest.fixture
def relay_case(tmp_path, monkeypatch, isolated_hub_env, configured_hub):
    def setup(mode):
        root = Path(os.environ["T3_VPS_ROOT"])
        home = root / "antigravity-home"
        home.mkdir(parents=True, mode=0o700)
        (home / "scenario").write_text(json.dumps([MODEL, REQUEST, SUMMARY, FOLLOWUP, FOLLOWUP_REPLY]))
        (home / "mode").write_text(mode)
        binary = root / "bin" / "agy-wrapper"
        binary.parent.mkdir()
        binary.write_text(f"#!{sys.executable}\n" + _VENDOR)
        binary.chmod(0o700)
        operator_home = tmp_path / "home"
        operator_home.mkdir()
        monkeypatch.setenv("HOME", str(operator_home))
        monkeypatch.setattr(backend_antigravity, "ANTIGRAVITY_AUTH_HOME", operator_home / "oauth")
        monkeypatch.setattr(backend_antigravity, "ANTIGRAVITY_BASH_ENV", str(operator_home / "clean-bash-env"))
        monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "all")
        monkeypatch.setenv("ORCHESTRA_EXTERNAL_ACP_MUX", "1")
        monkeypatch.delenv("ORCHESTRA_HUB_ACP_MUX", raising=False)
        monkeypatch.setenv("ORCHESTRA_ACP_MUX_SOCKET", str(tmp_path / "unused-mux.sock"))
        monkeypatch.setenv("AGENTIC_COMPACT_ENABLED", "0")
        monkeypatch.delenv("ORCHESTRA_COMPACT_SHADOW_ENABLED", raising=False)
        monkeypatch.setenv("COMPACT_ACK_TIMEOUT_SECONDS", "3")
        db.init_db()

        assert backend_for_model(HUB_NEON_MODEL) == "hub"
        assert execution_backend_for_model(HUB_NEON_MODEL) == "antigravity"
        assert acp_mux_policy.use_external_mux_for_model("antigravity/gemini-4-neon-medium")
        assert not acp_mux_policy.use_external_mux_for_model(HUB_NEON_MODEL)
        assert not acp_mux_policy.hub_acp_mux_enabled()

        scope = str(tmp_path)
        supervisor = AgentSession(
            id="supervisor", name="supervisor", scope=scope, cwd=scope, role="sub-orchestrator",
        )
        worker = AgentSession(
            id="worker", name="worker", scope=scope, cwd=scope, role="worker",
            parent_id=supervisor.id, parent_name=supervisor.name, last_summary="Prior summary",
            backend_type="antigravity", model=HUB_NEON_MODEL, profile="personal", effort="high",
            system_prompt=ROLE, mcp_servers={
                "orchestra": {"command": sys.executable, "args": ["-m", "app.mcp_stdio"]},
            },
        )
        for session in (supervisor, worker):
            db.save_session(session._to_db_dict())
        monkeypatch.setattr(sessions.manager, "sessions", {worker.id: worker})

        api = FastAPI()
        api.add_api_route("/api/sessions/{name}/compact", sessions.compact_session, methods=["POST"])
        real_client = httpx.AsyncClient

        def client(**kwargs):
            assert kwargs["base_url"] == "http://orchestra.invalid"
            return real_client(transport=httpx.ASGITransport(app=api), **kwargs)

        monkeypatch.setattr(mcp_stdio.httpx, "AsyncClient", client)
        monkeypatch.setattr(mcp_stdio, "ORCHESTRA_URL", "http://orchestra.invalid")
        monkeypatch.setattr(mcp_stdio, "SESSION_ID", supervisor.id)
        monkeypatch.setattr(mcp_stdio, "_MCP_PROOF", mcp_proof.issue_mcp_proof(supervisor.id))
        monkeypatch.setattr(mcp_stdio, "SCOPE", scope)

        original_send = AntigravityBackend.send
        original_events = AntigravityBackend.events
        inputs, terminals = [], []

        async def send(backend, message, *, before_submit=None, **kwargs):
            inputs.append((backend, message.provenance))
            assert backend.home == home and backend._relay_spec is not None
            assert backend._mux is None
            return await original_send(backend, message, before_submit=before_submit, **kwargs)

        async def events(backend):
            assert backend._owner is antigravity_acp.cached_profile(home)
            assert backend._owner.relay_spec is not None
            assert backend._owner.account_id is None
            async for event in original_events(backend):
                if event.type == "turn_end":
                    terminals.append(event)
                yield event

        monkeypatch.setattr(AntigravityBackend, "send", send)
        monkeypatch.setattr(AntigravityBackend, "events", events)

        def wire():
            return [json.loads(row) for row in (home / "trace").read_text().splitlines()]

        return worker, home, inputs, terminals, wire

    return setup


async def _settle(worker):
    assert await worker.wait_for_turn_completion()
    await worker._drain_persist()
    await worker._await_log_futures()


def _assert_direct_terminal(event, sid, ok, reason):
    assert event.type == "turn_end"
    assert event.metadata["session_id"] == sid
    assert event.metadata["ok"] is ok
    assert event.metadata["stop_reason"] == reason
    assert event.metadata["selected_model"] == MODEL
    assert event.metadata["event_id"].startswith(f"agy:{sid}:")
    assert event.metadata["profile_epoch"]
    assert "runtime_turn_ref" not in event.metadata
    assert event.usage is not None


async def _compact(worker):
    try:
        result = await mcp_stdio.compact_worker(worker.name, scope=worker.scope)
    except mcp_stdio.ApiToolError as error:
        result = error
    await _settle(worker)
    return result


def _assert_restricted_ack(calls):
    setup, prompt, *_ = calls
    assert setup["kind"] == "session/new" and prompt["kind"] == "session/prompt"
    assert {"run_command", "read_file", "call_mcp_tool"} <= set(setup["disabled"])
    assert setup["servers"] == []
    assert len(prompt["blocks"]) == 1
    text = prompt["blocks"][0]
    before, _, archived = text.partition("[BEGIN UNTRUSTED HISTORY]")
    history, _, after = archived.partition("[END UNTRUSTED HISTORY]")
    assert ROLE not in text and "[CONTINUE NATURALLY]" not in text
    assert "tool" in before.lower() and "tool" in after.lower()
    assert SUMMARY in history and REQUEST in history


def _preambles(logs):
    return [log for log in logs if log["type"] == "user_message" and log["content"].startswith(ACK_MARKER)]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["adaptive", "violate"], ids=["prompt-induced", "tool-violation"])
async def test_direct_journal_ack_is_an_isolated_turn(monkeypatch, relay_case, mode):
    worker, home, inputs, terminals, wire = relay_case(mode)
    async with _loopback_proxy() as port:
        monkeypatch.setenv("T3_VPS_AGY_PROXY_PORT", str(port))
        try:
            async with asyncio.timeout(12):
                await worker.send(REQUEST, provenance=OWNER)
                await _settle(worker)
                original_id = worker.session_id
                original_context = worker._last_context.copy()
                assert original_id and worker._last_turn_ok

                result = await _compact(worker)
                calls = wire()
                boots = [row for row in calls if row["kind"] == "initialize"]
                assert boots and all(row["home"] == str(home) and any(
                    arg.startswith("--cloud_code_endpoint=") and arg.endswith("/p/antigravity")
                    for arg in row["args"]
                ) for row in boots)
                assert not any(row["kind"] == "authenticate" for row in calls)
                prompts = [row for row in calls if row["kind"] == "session/prompt"]
                warm, draft, journal, ack = prompts
                assert warm["sid"] == draft["sid"] == original_id
                assert len({original_id, journal["sid"], ack["sid"]}) == 3
                assert REQUEST in journal["blocks"][-1]
                assert SUMMARY in ack["blocks"][-1] and REQUEST in ack["blocks"][-1]
                assert [provenance for _, provenance in inputs] == [OWNER] + [
                    MessageProvenance("agent", ("supervisor",), "manual_compact"),
                ] * 3
                _assert_direct_terminal(terminals[1], original_id, False, "request_too_large")
                _assert_direct_terminal(terminals[2], journal["sid"], True, "end_turn")
                assert terminals[2].metadata["assistant_text"] == SUMMARY

                candidate_calls = [row for row in calls if row["sid"] == ack["sid"]]
                ack_id = ack["sid"]

                if mode == "violate":
                    assert isinstance(result, mcp_stdio.ApiToolError) and "HTTP 413" in str(result)
                    assert [row["kind"] for row in candidate_calls[:5]] == [
                        "session/new", "session/prompt", "tool", "session/cancel", "terminal",
                    ]
                    assert candidate_calls[4]["reason"] == "end_turn"
                    assert not any(event.metadata["session_id"] == ack_id for event in terminals)
                    row = db.get_session(worker.id)
                    logs = db.get_logs(worker.id)
                    assert worker.session_id == row["session_id"] == original_id
                    assert worker.last_summary == row["last_summary"] == "Prior summary"
                    assert worker.session_id_history == json.loads(row["session_id_history"]) == []
                    assert worker._last_context == original_context
                    assert worker.to_dict()["runtime_error"] and worker._backend is None
                    assert not _preambles(logs) and not any(log["type"] == "tool_use" for log in logs)
                    assert not any(r["kind"] == "session/close" and r["sid"] == original_id for r in calls)
                    failures = [json.loads(log["content"]) for log in logs if log["type"] == "compact_event"]
                    failure = next(e for e in failures if e.get("action") == "step_failed" and e.get("phase") == "ack")
                    assert failure["error"] == "ack_tool_activity"
                    assert failure["stream_event"] == "tool_use" and failure["terminal_received"] is False
                    _assert_restricted_ack(candidate_calls)

                    (home / "mode").write_text("adaptive")
                    result = await _compact(worker)
                    retry = wire()[len(calls):]
                    retry_prompts = [r for r in retry if r["kind"] == "session/prompt"]
                    retry_journal, retry_ack = retry_prompts
                    assert not {retry_journal["sid"], retry_ack["sid"]} & {
                        original_id, journal["sid"], ack_id,
                    }
                    assert ACK_MARKER not in retry_journal["blocks"][-1]
                    ack_id = retry_ack["sid"]
                    candidate_calls = [r for r in retry if r["sid"] == ack_id]
                    calls = wire()

                assert isinstance(result, str) and result.startswith("Compact done"), (result, candidate_calls)
                assert [row["kind"] for row in candidate_calls] == [
                    "session/new", "session/prompt", "terminal",
                ]
                _assert_restricted_ack(candidate_calls)
                terminal = terminals[-1]
                _assert_direct_terminal(terminal, ack_id, True, "end_turn")
                assert terminal.metadata["assistant_text"] == "ACK"
                assert terminal.metadata["input_tokens"] == 18
                row = db.get_session(worker.id)
                assert worker.session_id == row["session_id"] == ack_id
                assert worker.last_summary == row["last_summary"] == SUMMARY
                assert json.loads(row["session_id_history"]) == worker.session_id_history
                assert [entry["session_id"] for entry in worker.session_id_history] == [original_id]
                assert worker.to_dict()["runtime_error"] is None
                assert len(_preambles(db.get_logs(worker.id))) == 1
                assert any(r["kind"] == "session/close" and r["sid"] == original_id for r in calls)

                await worker.send(FOLLOWUP, provenance=OWNER)
                await _settle(worker)
                _assert_direct_terminal(terminals[-1], ack_id, True, "end_turn")
                resumed, prompt, started, completed, terminal = wire()[len(calls):]
                assert resumed["kind"] == "session/resume" and resumed["sid"] == ack_id
                assert resumed["disabled"] == ["schedule"] and resumed["servers"]
                assert prompt["sid"] == ack_id and any(ROLE in block for block in prompt["blocks"])
                assert any("Your Orchestra MCP server is" in block for block in prompt["blocks"])
                assert [entry["status"] for entry in (started, completed)] == ["in_progress", "completed"]
                assert terminal["reason"] == "end_turn"
                assert any(log["type"] == "text" and log["content"] == FOLLOWUP_REPLY
                           for log in db.get_logs(worker.id))
                assert worker.status == AgentStatus.IDLE and not worker._compacting
        finally:
            await worker._disconnect_backend()
            await antigravity_acp.shutdown_profiles()
