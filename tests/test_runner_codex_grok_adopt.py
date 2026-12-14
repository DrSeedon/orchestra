"""PR-3C1 chaos & contract tests: Codex & Grok TurnAdopter on orchestra-runner.service.

Runs 100% offline with a real `RunnerDaemon` in `tmp_path` and fake Codex/Grok JSON-RPC
child scripts (zero real API calls). Covers:
- Feature flag `ORCHESTRA_RUNNER_RUNTIMES` (default off)
- Chaos 6a (mandatory sign-off): Codex turn on RunnerDaemon -> abrupt web crash/detach ->
  mid-downtime events -> `auto_resume_all()` reattach -> mid-turn steer -> complete ->
  exact 1 copy of every log & `turn_usage` row, post-commit `turn/ack`, and recycle on next turn
- Codex crash-before-ACK recovery without double-writing `turn/start`
- Grok detach -> mid-downtime chunks + permission request -> reattach -> permission response
  via `proc/write` -> complete -> exact 1 copy of logs & `turn_usage`, post-commit `turn/ack`, recycle
- Double-detach during replay (0 duplicates, 0 lost events)
- `backend_survives` & `DrainController.detach_surviving_sessions` integration
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import stat
import sys
import textwrap
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app import backend_codex, backend_grok, db
from app.events import MessageProvenance
from app.manager import SessionManager
from app.restart_drain import DrainController, backend_survives
from app.runner.daemon import RunnerDaemon
from app.runner_client import (
    RunnerClient,
    close_shared_runner_client,
    runner_runtime_enabled,
)
from app.session import AgentSession
from app.session_state import AgentStatus

USER_PROV = MessageProvenance("user", ("owner",), "dashboard", "owner")


_FAKE_CODEX_SCRIPT = textwrap.dedent(
    """\
    #!/usr/bin/env python3
    import json
    import os
    from pathlib import Path
    import sys
    import threading
    import time

    gate_dir = Path(os.environ["FAKE_CODEX_GATE_DIR"])
    scenario = os.environ.get("FAKE_CODEX_SCENARIO", "simple")
    write_lock = threading.Lock()
    state = {
        "turn_count": 0,
        "resumed": False,
        "steers": [],
        "turn_starts": 0,
    }

    def emit(obj):
        with write_lock:
            sys.stdout.write(json.dumps(obj, separators=(",", ":")) + "\\n")
            sys.stdout.flush()

    def mark(name, text="ok"):
        (gate_dir / name).write_text(text, encoding="utf-8")

    def wait_gate(name, timeout=15.0):
        deadline = time.monotonic() + timeout
        p = gate_dir / name
        while time.monotonic() < deadline:
            if p.exists():
                return True
            time.sleep(0.02)
        return False

    def run_chaos_6a(req_id, thread_id, turn_id):
        emit({"id": req_id, "result": {"turn": {"id": turn_id}}})
        emit({"method": "turn/started", "params": {"threadId": thread_id, "turn": {"id": turn_id}}})
        emit({
            "method": "item/started",
            "params": {
                "threadId": thread_id,
                "turnId": turn_id,
                "item": {
                    "id": "item-mcp-1",
                    "type": "mcpToolCall",
                    "server": "orchestra",
                    "tool": "list_agents",
                    "arguments": {},
                },
            },
        })
        emit({
            "method": "item/completed",
            "params": {
                "threadId": thread_id,
                "turnId": turn_id,
                "item": {
                    "id": "item-r1",
                    "type": "reasoning",
                    "summary": ["Initial plan before crash"],
                },
            },
        })
        mark("phase1_emitted", f"{os.getpid()}")

        wait_gate("web_crashed")
        emit({
            "method": "item/completed",
            "params": {
                "threadId": thread_id,
                "turnId": turn_id,
                "item": {
                    "id": "item-mcp-1",
                    "type": "mcpToolCall",
                    "server": "orchestra",
                    "tool": "list_agents",
                    "arguments": {},
                    "result": {"content": [{"type": "text", "text": "agents: ok"}]},
                },
            },
        })
        emit({
            "method": "item/completed",
            "params": {
                "threadId": thread_id,
                "turnId": turn_id,
                "item": {
                    "id": "item-m-down",
                    "type": "agentMessage",
                    "text": "Mid-downtime progress",
                },
            },
        })
        mark("mid_downtime_emitted")

        wait_gate("steer_handled")
        emit({
            "method": "thread/tokenUsage/updated",
            "params": {
                "threadId": thread_id,
                "turnId": turn_id,
                "tokenUsage": {
                    "total": {"inputTokens": 300, "cachedInputTokens": 50, "outputTokens": 120},
                    "last": {"inputTokens": 300, "cachedInputTokens": 50, "outputTokens": 120},
                    "modelContextWindow": 258400,
                },
            },
        })
        emit({
            "method": "turn/completed",
            "params": {
                "threadId": thread_id,
                "turn": {"id": turn_id, "status": "completed"},
            },
        })

    def run_crash_before_ack(req_id, thread_id, turn_id):
        mark("start_received", str(state["turn_starts"]))
        wait_gate("release_ack")
        emit({"id": req_id, "result": {"turn": {"id": turn_id}}})
        emit({"method": "turn/started", "params": {"threadId": thread_id, "turn": {"id": turn_id}}})
        emit({
            "method": "item/completed",
            "params": {
                "threadId": thread_id,
                "turnId": turn_id,
                "item": {
                    "id": "item-pre-ack",
                    "type": "agentMessage",
                    "text": "Recovered from pre-ACK crash",
                },
            },
        })
        emit({
            "method": "thread/tokenUsage/updated",
            "params": {
                "threadId": thread_id,
                "turnId": turn_id,
                "tokenUsage": {
                    "total": {"inputTokens": 100, "cachedInputTokens": 0, "outputTokens": 40},
                    "last": {"inputTokens": 100, "cachedInputTokens": 0, "outputTokens": 40},
                    "modelContextWindow": 258400,
                },
            },
        })
        emit({
            "method": "turn/completed",
            "params": {"threadId": thread_id, "turn": {"id": turn_id, "status": "completed"}},
        })

    def run_double_detach(req_id, thread_id, turn_id):
        emit({"id": req_id, "result": {"turn": {"id": turn_id}}})
        emit({"method": "turn/started", "params": {"threadId": thread_id, "turn": {"id": turn_id}}})
        for idx in (1, 2):
            emit({
                "method": "item/completed",
                "params": {
                    "threadId": thread_id,
                    "turnId": turn_id,
                    "item": {"id": f"item-dd-{idx}", "type": "agentMessage", "text": f"DD Event {idx}"},
                },
            })
        mark("batch1_done")
        wait_gate("release_batch2")
        for idx in (3, 4):
            emit({
                "method": "item/completed",
                "params": {
                    "threadId": thread_id,
                    "turnId": turn_id,
                    "item": {"id": f"item-dd-{idx}", "type": "agentMessage", "text": f"DD Event {idx}"},
                },
            })
        mark("batch2_done")
        wait_gate("release_finish")
        emit({
            "method": "item/completed",
            "params": {
                "threadId": thread_id,
                "turnId": turn_id,
                "item": {"id": "item-dd-5", "type": "agentMessage", "text": "DD Event 5"},
            },
        })
        emit({
            "method": "thread/tokenUsage/updated",
            "params": {
                "threadId": thread_id,
                "turnId": turn_id,
                "tokenUsage": {
                    "total": {"inputTokens": 200, "cachedInputTokens": 20, "outputTokens": 80},
                    "last": {"inputTokens": 200, "cachedInputTokens": 20, "outputTokens": 80},
                    "modelContextWindow": 258400,
                },
            },
        })
        emit({
            "method": "turn/completed",
            "params": {"threadId": thread_id, "turn": {"id": turn_id, "status": "completed"}},
        })

    def run_simple(req_id, thread_id, turn_id, recycled=False):
        emit({"id": req_id, "result": {"turn": {"id": turn_id}}})
        emit({"method": "turn/started", "params": {"threadId": thread_id, "turn": {"id": turn_id}}})
        if not recycled:
            mark("turn_active", str(os.getpid()))
            wait_gate("release_finish")
        emit({
            "method": "item/completed",
            "params": {
                "threadId": thread_id,
                "turnId": turn_id,
                "item": {
                    "id": f"item-simple-{turn_id}",
                    "type": "agentMessage",
                    "text": "Turn 2 on recycled proc" if recycled else "Simple turn done",
                },
            },
        })
        emit({
            "method": "thread/tokenUsage/updated",
            "params": {
                "threadId": thread_id,
                "turnId": turn_id,
                "tokenUsage": {
                    "total": {"inputTokens": 150, "cachedInputTokens": 10, "outputTokens": 50},
                    "last": {"inputTokens": 150, "cachedInputTokens": 10, "outputTokens": 50},
                    "modelContextWindow": 258400,
                },
            },
        })
        emit({
            "method": "turn/completed",
            "params": {"threadId": thread_id, "turn": {"id": turn_id, "status": "completed"}},
        })

    active_thread = "codex-thread-1"
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        msg = json.loads(raw)
        method = msg.get("method", "")
        req_id = msg.get("id")
        params = msg.get("params") or {}
        if method == "initialize":
            emit({"id": req_id, "result": {"serverInfo": {"name": "fake-codex"}}})
        elif method == "initialized":
            continue
        elif method == "thread/start":
            active_thread = "codex-thread-1"
            emit({"id": req_id, "result": {"thread": {"id": active_thread}}})
        elif method == "thread/resume":
            active_thread = params.get("threadId") or "codex-thread-1"
            state["resumed"] = True
            emit({"id": req_id, "result": {"thread": {"id": active_thread}}})
        elif method == "config/mcpServer/reload":
            emit({"id": req_id, "result": {}})
        elif method == "turn/start":
            state["turn_count"] += 1
            state["turn_starts"] += 1
            turn_id = f"codex-turn-{os.getpid()}-{state['turn_count']}"
            if state["resumed"]:
                target = run_simple
                args = (req_id, active_thread, turn_id, True)
            elif scenario == "chaos_6a":
                target = run_chaos_6a
                args = (req_id, active_thread, turn_id)
            elif scenario == "crash_before_ack":
                target = run_crash_before_ack
                args = (req_id, active_thread, "turn-late-ack")
            elif scenario == "double_detach":
                target = run_double_detach
                args = (req_id, active_thread, turn_id)
            else:
                target = run_simple
                args = (req_id, active_thread, turn_id, False)
            threading.Thread(target=target, args=args, daemon=True).start()
        elif method == "turn/steer":
            steer_text = "".join(
                str(part.get("text") or "") for part in (params.get("input") or []) if isinstance(part, dict)
            )
            state["steers"].append(steer_text)
            mark("steer_received", steer_text)
            emit({"id": req_id, "result": {"accepted": True}})
            emit({
                "method": "item/completed",
                "params": {
                    "threadId": active_thread,
                    "turnId": params.get("expectedTurnId") or "",
                    "item": {
                        "id": "item-m-steer",
                        "type": "agentMessage",
                        "text": f"Ack steer: {steer_text}",
                    },
                },
            })
            mark("steer_handled", steer_text)
        elif method == "turn/interrupt":
            emit({"id": req_id, "result": {}})
            emit({
                "method": "turn/completed",
                "params": {
                    "threadId": active_thread,
                    "turn": {"id": params.get("turnId") or "", "status": "interrupted"},
                },
            })
    """
)


_FAKE_GROK_SCRIPT = textwrap.dedent(
    """\
    #!/usr/bin/env python3
    import json
    import os
    from pathlib import Path
    import sys
    import tempfile
    import threading
    import time

    gate_dir = Path(os.environ["FAKE_GROK_GATE_DIR"])
    scenario = os.environ.get("FAKE_GROK_SCENARIO", "adopt_permission")
    write_lock = threading.Lock()
    perm_event = threading.Event()
    perm_response = {}
    state = {"resumed": False, "prompt_count": 0}

    def emit(obj):
        with write_lock:
            sys.stdout.write(json.dumps(obj, separators=(",", ":")) + "\\n")
            sys.stdout.flush()

    def mark(name, text="ok"):
        (gate_dir / name).write_text(text, encoding="utf-8")

    def wait_gate(name, timeout=15.0):
        deadline = time.monotonic() + timeout
        p = gate_dir / name
        while time.monotonic() < deadline:
            if p.exists():
                return True
            time.sleep(0.02)
        return False

    def emit_mcp_ready(mcp_servers):
        servers = list(mcp_servers or [])
        emit({"jsonrpc": "2.0", "method": "_x.ai/mcp/servers_updated", "params": {"mcpServers": servers}})
        emit({"jsonrpc": "2.0", "method": "_x.ai/mcp/init_progress", "params": {"total": len(servers)}})
        for srv in servers:
            name = srv.get("name")
            for item in srv.get("env") or []:
                if isinstance(item, dict) and item.get("name") == "ORCHESTRA_MCP_CANARY":
                    nonce = str(item.get("value") or "")
                    if nonce:
                        (Path(tempfile.gettempdir()) / f"orchestra-mcp-canary-{nonce}").write_text(
                            nonce, encoding="utf-8"
                        )
            emit({"jsonrpc": "2.0", "method": "_x.ai/mcp/server_status", "params": {"name": name, "status": "ready"}})
        emit({"jsonrpc": "2.0", "method": "_x.ai/mcp_initialized", "params": {"mcpToolCount": len(servers)}})

    def run_adopt_permission(req_id, sid):
        emit({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": sid,
                "update": {
                    "sessionUpdate": "tool_call",
                    "toolCallId": "tc-1",
                    "title": "ReadFile",
                    "rawInput": {"path": "README.md"},
                },
            },
        })
        emit({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": sid,
                "update": {
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": "tc-1",
                    "status": "completed",
                    "content": {"type": "text", "text": "readme body"},
                },
            },
        })
        emit({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": sid,
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "Part 1 "},
                },
            },
        })
        mark("grok_phase1", str(os.getpid()))

        wait_gate("grok_detached")
        emit({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": sid,
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "Part 2 "},
                },
            },
        })
        emit({
            "jsonrpc": "2.0",
            "id": 9001,
            "method": "session/request_permission",
            "params": {
                "sessionId": sid,
                "toolCall": {"toolCallId": "tc-perm", "title": "ReadTool", "rawInput": {}},
                "options": [{"optionId": "allow-once", "kind": "allow_once"}],
            },
        })
        mark("grok_perm_sent")

        perm_event.wait(timeout=15.0)
        mark("grok_perm_acked", json.dumps(perm_response))
        emit({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": sid,
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "after permission!"},
                },
            },
        })
        emit({
            "jsonrpc": "2.0",
            "method": "_x.ai/session_notification",
            "params": {
                "sessionId": sid,
                "update": {
                    "sessionUpdate": "turn_completed",
                    "usage": {
                        "inputTokens": 120,
                        "cachedReadTokens": 20,
                        "outputTokens": 45,
                        "costUsdTicks": 500000,
                    },
                },
            },
        })
        emit({
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {"stopReason": "end_turn", "_meta": {"promptId": f"gp-{req_id}"}},
        })

    def run_simple_grok(req_id, sid, recycled=False):
        if not recycled:
            mark("grok_active", str(os.getpid()))
            wait_gate("grok_release")
        emit({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": sid,
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {
                        "type": "text",
                        "text": "Grok Turn 2 recycled" if recycled else "Grok simple done",
                    },
                },
            },
        })
        emit({
            "jsonrpc": "2.0",
            "method": "_x.ai/session_notification",
            "params": {
                "sessionId": sid,
                "update": {
                    "sessionUpdate": "turn_completed",
                    "usage": {"inputTokens": 80, "cachedReadTokens": 0, "outputTokens": 30},
                },
            },
        })
        emit({
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {"stopReason": "end_turn", "_meta": {"promptId": f"gp-{req_id}"}},
        })

    active_sid = "grok-sess-1"
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        msg = json.loads(raw)
        if "method" not in msg and msg.get("id") == 9001:
            perm_response.update(msg.get("result") or {})
            perm_event.set()
            continue
        method = msg.get("method", "")
        req_id = msg.get("id")
        params = msg.get("params") or {}
        if method == "initialize":
            emit({"jsonrpc": "2.0", "id": req_id, "result": {"protocolVersion": 1}})
        elif method == "session/new":
            active_sid = "grok-sess-1"
            emit({"jsonrpc": "2.0", "id": req_id, "result": {"sessionId": active_sid}})
            emit_mcp_ready(params.get("mcpServers"))
        elif method == "session/load":
            active_sid = params.get("sessionId") or "grok-sess-1"
            state["resumed"] = True
            emit({"jsonrpc": "2.0", "id": req_id, "result": {"sessionId": active_sid}})
            emit_mcp_ready(params.get("mcpServers"))
        elif method == "session/prompt":
            state["prompt_count"] += 1
            if state["resumed"]:
                threading.Thread(target=run_simple_grok, args=(req_id, active_sid, True), daemon=True).start()
            elif scenario == "adopt_permission":
                threading.Thread(target=run_adopt_permission, args=(req_id, active_sid), daemon=True).start()
            else:
                threading.Thread(target=run_simple_grok, args=(req_id, active_sid, False), daemon=True).start()
        elif method == "session/cancel":
            emit({
                "jsonrpc": "2.0",
                "method": "_x.ai/session/prompt_complete",
                "params": {"sessionId": active_sid, "promptId": "cancel", "stopReason": "cancelled"},
            })
    """
)


def _write_executable(path: Path, source: str) -> Path:
    path.write_text(source, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def _init_isolated_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    db_path = tmp_path / "orchestra.db"
    monkeypatch.setattr(db, "DB_PATH", db_path)
    monkeypatch.setenv("ORCHESTRA_DB_PATH", str(db_path))
    db.init_db(db_path)
    return db_path


def _create_db_session(
    *,
    sid: str,
    name: str,
    scope: str,
    cwd: str,
    model: str,
    backend_type: str,
    status: str = "idle",
) -> dict:
    row = {
        "id": sid,
        "name": name,
        "role": "worker",
        "scope": scope,
        "cwd": cwd,
        "model": model,
        "system_prompt": "",
        "backend_type": backend_type,
        "status": status,
        "session_id": None,
        "cost_usd": 0.0,
        "worktree_path": None,
        "branch": "",
        "is_orchestrator": False,
        "color": "",
        "profile": "",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "finished_at": None,
    }
    db.save_session(row)
    return row


async def _wait_for_file(path: Path, *, timeout: float = 10.0) -> str:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if path.exists():
            return path.read_text(encoding="utf-8")
        await asyncio.sleep(0.02)
    raise AssertionError(f"timed out waiting for gate file {path}")


async def _wait_for_condition(predicate, *, timeout: float = 10.0, desc: str = "condition") -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f"timed out waiting for {desc}")


async def _flush_session(session: AgentSession) -> None:
    """Wait for the active listener (including post-commit turn/ack) and all DB log writes."""
    task = getattr(session, "_listen_task", None)
    if task is not None and not task.done():
        await asyncio.wait_for(asyncio.shield(task), timeout=5.0)
    futs = list(getattr(session, "_log_futures", ()))
    if futs:
        await asyncio.gather(*futs, return_exceptions=True)


def _patch_provider_safety_offline(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from app import provider_safety

    async def _noop_verify(*args, **kwargs):
        return None

    monkeypatch.setattr(provider_safety, "verify_provider_egress", _noop_verify)
    monkeypatch.setattr(provider_safety, "record_provider_activity", lambda *a, **k: None)
    monkeypatch.setattr(
        provider_safety,
        "build_provider_env",
        lambda provider, extra_env=None, **kw: {**os.environ, **(extra_env or {})},
    )
    codex_home_root = tmp_path / "codex-homes"
    codex_home_root.mkdir(exist_ok=True)
    monkeypatch.setattr(backend_codex, "_CODEX_HOME_ROOT", codex_home_root)
    base_codex = tmp_path / "base-codex"
    base_codex.mkdir(exist_ok=True)
    monkeypatch.setenv("CODEX_HOME", str(base_codex))

    grok_user_home = tmp_path / "user-grok"
    grok_user_home.mkdir(exist_ok=True)
    (grok_user_home / "auth.json").write_text("{}", encoding="utf-8")
    grok_home_dir = tmp_path / "orch-grok-home"
    monkeypatch.setattr(backend_grok, "GROK_USER_HOME", grok_user_home)
    monkeypatch.setattr(backend_grok, "GROK_HOME_DIR", grok_home_dir)


def _setup_fake_codex(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    scenario: str,
) -> Path:
    gate_dir = tmp_path / f"codex-gates-{scenario}"
    gate_dir.mkdir(exist_ok=True)
    script = _write_executable(tmp_path / f"fake-codex-{scenario}.py", _FAKE_CODEX_SCRIPT)
    monkeypatch.setattr(backend_codex, "CODEX_BIN", str(script))
    monkeypatch.setenv("FAKE_CODEX_GATE_DIR", str(gate_dir))
    monkeypatch.setenv("FAKE_CODEX_SCENARIO", scenario)
    monkeypatch.setattr(backend_codex, "_orchestra_full_mcp_tools", lambda: ("list_agents",))
    return gate_dir


def _setup_fake_grok(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    scenario: str,
) -> Path:
    gate_dir = tmp_path / f"grok-gates-{scenario}"
    gate_dir.mkdir(exist_ok=True)
    script = _write_executable(tmp_path / f"fake-grok-{scenario}.py", _FAKE_GROK_SCRIPT)
    monkeypatch.setattr(backend_grok, "GROK_BIN", str(script))
    monkeypatch.setenv("FAKE_GROK_GATE_DIR", str(gate_dir))
    monkeypatch.setenv("FAKE_GROK_SCENARIO", scenario)
    return gate_dir


# ── 1. Feature Flag Contract ──


def test_feature_flag_runner_runtime_enabled_defaults_off_and_parses_csv(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ORCHESTRA_RUNNER_RUNTIMES", raising=False)
    assert runner_runtime_enabled("codex") is False
    assert runner_runtime_enabled("grok") is False
    assert runner_runtime_enabled("claude") is False

    monkeypatch.setenv("ORCHESTRA_RUNNER_RUNTIMES", "")
    assert runner_runtime_enabled("codex") is False
    assert runner_runtime_enabled("grok") is False

    monkeypatch.setenv("ORCHESTRA_RUNNER_RUNTIMES", "Codex, grok ")
    assert runner_runtime_enabled("codex") is True
    assert runner_runtime_enabled("grok") is True
    assert runner_runtime_enabled("claude") is False


# ── 2. Chaos 6a (Mandatory Sign-Off): Codex Abrupt Web Crash -> Reattach -> Steer -> Ack -> Recycle ──


@pytest.mark.asyncio
async def test_chaos_6a_codex_abrupt_crash_reattach_steer_ack_and_recycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _run_codex_crash_and_adopt(tmp_path, monkeypatch, reader_first=False)


@pytest.mark.asyncio
async def test_codex_reader_cancelled_before_listener_preserves_adoption(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _run_codex_crash_and_adopt(tmp_path, monkeypatch, reader_first=True)


async def _run_codex_crash_and_adopt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, reader_first: bool
) -> None:
    db_path = _init_isolated_db(tmp_path, monkeypatch)
    _patch_provider_safety_offline(monkeypatch, tmp_path)
    gate_dir = _setup_fake_codex(tmp_path, monkeypatch, scenario="chaos_6a")

    sock = tmp_path / "runner.sock"
    state_dir = tmp_path / "runner-state"
    monkeypatch.setenv("ORCHESTRA_RUNNER_SOCKET", str(sock))
    monkeypatch.setenv("ORCHESTRA_RUNNER_RUNTIMES", "codex")

    work = tmp_path / "work"
    work.mkdir()
    sid = "sess-codex-6a"
    _create_db_session(
        sid=sid,
        name="codex-6a",
        scope=str(work),
        cwd=str(work),
        model="gpt-5.6-sol",
        backend_type="codex",
    )

    daemon = RunnerDaemon(socket_path=sock, state_dir=state_dir, gc_interval_s=0)
    await daemon.start()
    try:
        # Web generation A starts a runner-hosted Codex turn.
        session_a = AgentSession(
            id=sid,
            name="codex-6a",
            role="worker",
            scope=str(work),
            cwd=str(work),
            model="gpt-5.6-sol",
            backend_type="codex",
            status=AgentStatus.IDLE,
        )
        await session_a.send("start chaos 6a", provenance=USER_PROV)

        # Wait until initial events (MCP tool_use + reasoning) are emitted & committed.
        await _wait_for_file(gate_dir / "phase1_emitted")
        await _wait_for_condition(
            lambda: len(db.get_logs(sid, limit=100)) >= 3,
            desc="phase 1 logs committed before web crash",
        )
        att_before = db.runtime_attachment_get(sid)
        assert att_before is not None
        assert att_before["runtime_kind"] == "runner_jsonrpc"
        old_proc_id = att_before["payload"]["proc_id"]
        runner_turn_id = att_before["payload"]["turn_id"]
        assert old_proc_id
        assert runner_turn_id
        assert session_a._backend is not None
        assert session_a._backend.survives_restart(target="web") is True

        # Simulate abrupt web A crash: cancel local tasks & close shared RunnerClient WITHOUT killing RunnerDaemon!
        backend = session_a._backend
        remote = backend._remote_proc
        monkeypatch.setattr(backend, "disconnect", AsyncMock(wraps=backend.disconnect))
        monkeypatch.setattr(backend, "interrupt", AsyncMock(wraps=backend.interrupt))
        monkeypatch.setattr(remote, "kill", AsyncMock(wraps=remote.kill))
        if reader_first:
            # Finish local reader cleanup while events() is still consuming the queue.
            # Cancellation must not publish EOF or a synthetic process exit.
            await _wait_for_condition(
                lambda: any(row["content"] == "Initial plan before crash"
                            for row in db.get_logs(sid, limit=100)),
                desc="Codex listener waiting for downtime events",
            )
            enqueue = MagicMock(wraps=backend._notifications.put_nowait)
            monkeypatch.setattr(backend._notifications, "put_nowait", enqueue)
            backend._reader_task.cancel()
            await asyncio.wait_for(backend._reader_task, timeout=2)
            enqueue.assert_not_called()
            assert not backend._stdout_closed
            assert not session_a._listen_task.done()
        if session_a._listen_task is not None:
            session_a._listen_task.cancel()
        if session_a._backend._reader_task is not None:
            session_a._backend._reader_task.cancel()
        if session_a._backend._stderr_task is not None:
            session_a._backend._stderr_task.cancel()
        await asyncio.gather(
            *(t for t in (session_a._listen_task, session_a._backend._reader_task, session_a._backend._stderr_task) if t),
            return_exceptions=True,
        )
        await close_shared_runner_client()
        backend.disconnect.assert_not_called()
        backend.interrupt.assert_not_called()
        remote.kill.assert_not_called()
        assert session_a.status == AgentStatus.RUNNING
        assert session_a._backend is backend
        assert daemon.procs._procs[old_proc_id].state == "running"
        att_after = db.runtime_attachment_get(sid)
        assert att_after is not None
        assert att_after["turn_ref"] == att_before["turn_ref"]
        assert att_after["payload"]["proc_id"] == old_proc_id
        # Keep DB status='running' just like a SIGKILL web crash.
        with db._conn(db_path) as c:
            c.execute("UPDATE sessions SET status='running' WHERE id=?", (sid,))

        # Mid-downtime: child completes MCP call and emits progress while web is absent.
        (gate_dir / "web_crashed").write_text("1", encoding="utf-8")
        await _wait_for_file(gate_dir / "mid_downtime_emitted")

        # Boot fresh Web B SessionManager + auto_resume_all().
        mgr_b = SessionManager()
        await mgr_b.auto_resume_all()

        assert mgr_b._last_reattach_outcomes.get(sid, {}).get("reattached") is True
        session_b = mgr_b.sessions[sid]
        assert session_b.status == AgentStatus.RUNNING
        assert session_b._restart_cut_pending is False

        # Wait for mid-downtime replayed events to land in SQLite.
        await _wait_for_condition(
            lambda: any(
                row["content"] == "Mid-downtime progress"
                for row in db.get_logs(sid, limit=100)
            ),
            desc="mid-downtime replayed log committed",
        )

        # Send a mid-turn steer over live `proc/write` while adopted!
        await session_b.send("focus on tests", provenance=USER_PROV)
        steer_seen = await _wait_for_file(gate_dir / "steer_received")
        assert "focus on tests" in steer_seen

        # Wait for turn completion + post-commit ack + IDLE transition.
        await _wait_for_condition(
            lambda: session_b.status == AgentStatus.IDLE,
            desc="adopted Codex turn finishes to IDLE",
        )
        await _flush_session(session_b)

        # Verify exact 1 copy of every log row & 0 restart notices.
        logs = db.get_logs(sid, limit=200)
        texts = [row["content"] for row in logs if row["type"] == "text"]
        thinkings = [row["content"] for row in logs if row["type"] == "thinking"]
        tool_uses = [row for row in logs if row["type"] == "tool"]
        tool_results = [row for row in logs if row["type"] == "tool_result"]
        assert texts.count("Mid-downtime progress") == 1
        assert texts.count("Ack steer: focus on tests") == 1
        assert thinkings.count("Initial plan before crash") == 1
        assert len(tool_uses) == 1
        assert len(tool_results) == 1
        assert tool_results[0]["content"] == "agents: ok"
        assert not any("перезапущ" in (row["content"] or "").lower() for row in logs)

        # Verify exact 1 turn_usage row keyed by runtime_turn_ref.
        with db._conn(db_path) as c:
            usage_rows = c.execute(
                "SELECT event_id, runtime_turn_ref, input_tokens, output_tokens "
                "FROM turn_usage WHERE session_id=?",
                (sid,),
            ).fetchall()
        assert len(usage_rows) == 1
        assert usage_rows[0]["runtime_turn_ref"] == f"rt:runner:{runner_turn_id}"
        assert usage_rows[0]["input_tokens"] == 300
        assert usage_rows[0]["output_tokens"] == 120

        # Verify runtime_attachments cleared and post-commit turn/ack advanced on RunnerDaemon.
        assert db.runtime_attachment_get(sid) is None
        turn_obj = daemon.procs._turns[runner_turn_id]
        assert turn_obj.spool.acked_seq == turn_obj.spool.last_seq
        assert turn_obj.spool.acked_seq > 0

        # Next turn MUST recycle cleanly to a fresh proc_id!
        await session_b.send("turn two after adoption", provenance=USER_PROV)
        await _wait_for_condition(
            lambda: session_b.status == AgentStatus.IDLE,
            desc="recycled second turn completes",
        )
        await _flush_session(session_b)

        new_proc_id = session_b._backend.runner_proc_id
        assert new_proc_id is not None
        assert new_proc_id != old_proc_id
        assert daemon.procs._procs[old_proc_id].state == "exited"
        assert any(
            row["content"] == "Turn 2 on recycled proc"
            for row in db.get_logs(sid, limit=200)
        )
        await session_b._backend.disconnect()
    finally:
        await close_shared_runner_client()
        await daemon.stop()


# ── 3. Codex Crash Before `turn/start` ACK (Astra Counterexample) ──


@pytest.mark.asyncio
async def test_codex_crash_before_turn_start_ack_recovers_without_double_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = _init_isolated_db(tmp_path, monkeypatch)
    _patch_provider_safety_offline(monkeypatch, tmp_path)
    gate_dir = _setup_fake_codex(tmp_path, monkeypatch, scenario="crash_before_ack")

    sock = tmp_path / "runner.sock"
    state_dir = tmp_path / "runner-state"
    monkeypatch.setenv("ORCHESTRA_RUNNER_SOCKET", str(sock))
    monkeypatch.setenv("ORCHESTRA_RUNNER_RUNTIMES", "codex")

    work = tmp_path / "work"
    work.mkdir()
    sid = "sess-codex-preack"
    _create_db_session(
        sid=sid,
        name="codex-preack",
        scope=str(work),
        cwd=str(work),
        model="gpt-5.6-sol",
        backend_type="codex",
    )

    daemon = RunnerDaemon(socket_path=sock, state_dir=state_dir, gc_interval_s=0)
    await daemon.start()
    try:
        session_a = AgentSession(
            id=sid,
            name="codex-preack",
            role="worker",
            scope=str(work),
            cwd=str(work),
            model="gpt-5.6-sol",
            backend_type="codex",
            status=AgentStatus.IDLE,
        )
        send_task = asyncio.create_task(session_a.send("hello before ack", provenance=USER_PROV))
        # Wait until child received `turn/start` (BEFORE child sends the ACK!).
        starts_raw = await _wait_for_file(gate_dir / "start_received")
        assert starts_raw == "1"

        att = db.runtime_attachment_get(sid)
        assert att is not None
        assert att["phase"] == "starting"
        assert att["payload"]["provider_rpc_id"] is not None
        assert att["payload"]["provider_turn_id"] == ""

        # Simulate abrupt crash while awaiting `turn/start` ACK.
        send_task.cancel()
        if session_a._backend is not None:
            for t in (session_a._backend._reader_task, session_a._backend._stderr_task):
                if t is not None:
                    t.cancel()
        await asyncio.gather(send_task, return_exceptions=True)
        await close_shared_runner_client()
        with db._conn(db_path) as c:
            c.execute("UPDATE sessions SET status='running' WHERE id=?", (sid,))

        # Now child releases the delayed `turn/start` ACK + events during/after boot.
        (gate_dir / "release_ack").write_text("1", encoding="utf-8")

        mgr_b = SessionManager()
        await mgr_b.auto_resume_all()
        assert mgr_b._last_reattach_outcomes.get(sid, {}).get("reattached") is True
        session_b = mgr_b.sessions[sid]

        await _wait_for_condition(
            lambda: session_b.status == AgentStatus.IDLE,
            desc="pre-ACK adopted turn finishes",
        )
        await _flush_session(session_b)

        # Verify child received turn/start EXACTLY ONCE and output + usage persisted once.
        assert (gate_dir / "start_received").read_text(encoding="utf-8") == "1"
        texts = [row["content"] for row in db.get_logs(sid, limit=100) if row["type"] == "text"]
        assert texts == ["Recovered from pre-ACK crash"]
        with db._conn(db_path) as c:
            usage_count = c.execute(
                "SELECT COUNT(*) FROM turn_usage WHERE session_id=?", (sid,)
            ).fetchone()[0]
        assert usage_count == 1
        await session_b._backend.disconnect()
    finally:
        await close_shared_runner_client()
        await daemon.stop()


# ── 4. Grok Adoption: Detach -> Mid-Downtime Chunks & Permission -> Reattach -> Recycle ──


@pytest.mark.asyncio
async def test_grok_detach_reattach_permission_write_ack_and_recycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = _init_isolated_db(tmp_path, monkeypatch)
    _patch_provider_safety_offline(monkeypatch, tmp_path)
    gate_dir = _setup_fake_grok(tmp_path, monkeypatch, scenario="adopt_permission")

    sock = tmp_path / "runner.sock"
    state_dir = tmp_path / "runner-state"
    monkeypatch.setenv("ORCHESTRA_RUNNER_SOCKET", str(sock))
    monkeypatch.setenv("ORCHESTRA_RUNNER_RUNTIMES", "grok")

    work = tmp_path / "work"
    work.mkdir()
    sid = "sess-grok-adopt"
    _create_db_session(
        sid=sid,
        name="grok-adopt",
        scope=str(work),
        cwd=str(work),
        model="grok-4.6",
        backend_type="grok",
    )

    daemon = RunnerDaemon(socket_path=sock, state_dir=state_dir, gc_interval_s=0)
    await daemon.start()
    try:
        session_a = AgentSession(
            id=sid,
            name="grok-adopt",
            role="worker",
            scope=str(work),
            cwd=str(work),
            model="grok-4.6",
            backend_type="grok",
            status=AgentStatus.IDLE,
        )
        await session_a.send("grok adopt test", provenance=USER_PROV)

        await _wait_for_file(gate_dir / "grok_phase1")
        await _wait_for_condition(
            lambda: any(row["type"] == "tool_result" for row in db.get_logs(sid, limit=100)),
            desc="grok tool_result committed before detach",
        )
        assert session_a._backend is not None
        assert session_a._backend.survives_restart(target="web") is True

        att = db.runtime_attachment_get(sid)
        assert att is not None
        old_proc_id = att["payload"]["proc_id"]
        runner_turn_id = att["payload"]["turn_id"]

        # Graceful detach (like web restart COMMITTING).
        detached = await session_a._backend.detach()
        assert detached is True
        if session_a._listen_task is not None:
            await asyncio.wait_for(session_a._listen_task, timeout=5.0)
        await close_shared_runner_client()

        # Remote child stays alive and emits chunk 2 + permission request during downtime!
        assert daemon.procs._procs[old_proc_id].state == "running"
        (gate_dir / "grok_detached").write_text("1", encoding="utf-8")
        await _wait_for_file(gate_dir / "grok_perm_sent")

        # Web B boots and reattaches via auto_resume_all().
        mgr_b = SessionManager()
        await mgr_b.auto_resume_all()
        assert mgr_b._last_reattach_outcomes.get(sid, {}).get("reattached") is True
        session_b = mgr_b.sessions[sid]

        # Permission response is automatically answered via keyed `proc/write`!
        perm_ack = json.loads(await _wait_for_file(gate_dir / "grok_perm_acked"))
        assert perm_ack["outcome"]["optionId"] == "allow-once"

        await _wait_for_condition(
            lambda: session_b.status == AgentStatus.IDLE,
            desc="adopted Grok turn completes to IDLE",
        )
        await _flush_session(session_b)

        # Verify full reconstructed text (Part 1 + Part 2 + after permission) with 0 duplicates!
        logs = db.get_logs(sid, limit=200)
        texts = [row["content"] for row in logs if row["type"] == "text"]
        tool_uses = [row for row in logs if row["type"] == "tool"]
        tool_results = [row for row in logs if row["type"] == "tool_result"]
        assert texts == ["Part 1 Part 2 after permission!"]
        assert len(tool_uses) == 1
        assert len(tool_results) == 1
        assert tool_results[0]["content"] == "readme body"

        # Verify exact 1 turn_usage row with runtime_turn_ref.
        with db._conn(db_path) as c:
            usage_rows = c.execute(
                "SELECT runtime_turn_ref, input_tokens, output_tokens FROM turn_usage WHERE session_id=?",
                (sid,),
            ).fetchall()
        assert len(usage_rows) == 1
        assert usage_rows[0]["runtime_turn_ref"] == f"rt:runner:{runner_turn_id}"
        assert usage_rows[0]["input_tokens"] == 120
        assert usage_rows[0]["output_tokens"] == 45

        # Verify post-commit turn/ack & cleared attachment.
        assert db.runtime_attachment_get(sid) is None
        turn_obj = daemon.procs._turns[runner_turn_id]
        assert turn_obj.spool.acked_seq == turn_obj.spool.last_seq

        # Next turn MUST recycle cleanly to a fresh proc_id!
        await session_b.send("grok turn two", provenance=USER_PROV)
        await _wait_for_condition(
            lambda: session_b.status == AgentStatus.IDLE,
            desc="recycled Grok turn 2 completes",
        )
        await _flush_session(session_b)
        new_proc_id = session_b._backend.runner_proc_id
        assert new_proc_id is not None
        assert new_proc_id != old_proc_id
        assert daemon.procs._procs[old_proc_id].state == "exited"
        assert any(
            row["content"] == "Grok Turn 2 recycled"
            for row in db.get_logs(sid, limit=200)
        )
        await session_b._backend.disconnect()
    finally:
        await close_shared_runner_client()
        await daemon.stop()


# ── 5. Double-Detach During Replay: 0 Duplicate Logs, 0 Lost Events ──


@pytest.mark.asyncio
async def test_codex_double_detach_during_replay_zero_dups_zero_loss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = _init_isolated_db(tmp_path, monkeypatch)
    _patch_provider_safety_offline(monkeypatch, tmp_path)
    gate_dir = _setup_fake_codex(tmp_path, monkeypatch, scenario="double_detach")

    sock = tmp_path / "runner.sock"
    state_dir = tmp_path / "runner-state"
    monkeypatch.setenv("ORCHESTRA_RUNNER_SOCKET", str(sock))
    monkeypatch.setenv("ORCHESTRA_RUNNER_RUNTIMES", "codex")

    work = tmp_path / "work"
    work.mkdir()
    sid = "sess-codex-dd"
    _create_db_session(
        sid=sid,
        name="codex-dd",
        scope=str(work),
        cwd=str(work),
        model="gpt-5.6-sol",
        backend_type="codex",
    )

    daemon = RunnerDaemon(socket_path=sock, state_dir=state_dir, gc_interval_s=0)
    await daemon.start()
    try:
        # Generation A: commits DD Event 1 and DD Event 2, then detaches.
        session_a = AgentSession(
            id=sid,
            name="codex-dd",
            role="worker",
            scope=str(work),
            cwd=str(work),
            model="gpt-5.6-sol",
            backend_type="codex",
            status=AgentStatus.IDLE,
        )
        await session_a.send("start double detach", provenance=USER_PROV)
        await _wait_for_file(gate_dir / "batch1_done")
        await _wait_for_condition(
            lambda: sum(1 for r in db.get_logs(sid, limit=100) if r["type"] == "text") == 2,
            desc="batch 1 committed",
        )
        assert await session_a._backend.detach() is True
        if session_a._listen_task is not None:
            await asyncio.wait_for(session_a._listen_task, timeout=5.0)
        await close_shared_runner_client()

        # Deliberately rewind persisted `after_seq` to 0 to force overlapping replay of batch 1!
        att1 = db.runtime_attachment_get(sid)
        assert att1 is not None
        stale_payload = {**att1["payload"], "after_seq": 0}
        db.runtime_attachment_upsert(sid, "runner_jsonrpc", att1["turn_ref"], "detached", stale_payload)

        # Release batch 2 while web is down.
        (gate_dir / "release_batch2").write_text("1", encoding="utf-8")
        await _wait_for_file(gate_dir / "batch2_done")

        # Generation B: replays 1..4 (1..2 are duplicates, 3..4 are new), then detaches AGAIN!
        mgr_b = SessionManager()
        await mgr_b.auto_resume_all()
        assert mgr_b._last_reattach_outcomes.get(sid, {}).get("reattached") is True
        session_b = mgr_b.sessions[sid]
        await _wait_for_condition(
            lambda: sum(1 for r in db.get_logs(sid, limit=100) if r["type"] == "text") == 4,
            desc="batch 2 committed on generation B",
        )
        assert await session_b._backend.detach() is True
        if session_b._listen_task is not None:
            await asyncio.wait_for(session_b._listen_task, timeout=5.0)
        await close_shared_runner_client()

        # Rewind `after_seq` to 0 AGAIN before Generation C to stress full overlapping replay!
        att2 = db.runtime_attachment_get(sid)
        assert att2 is not None
        db.runtime_attachment_upsert(
            sid, "runner_jsonrpc", att2["turn_ref"], "detached", {**att2["payload"], "after_seq": 0}
        )
        (gate_dir / "release_finish").write_text("1", encoding="utf-8")

        # Generation C: finishes turn cleanly.
        mgr_c = SessionManager()
        await mgr_c.auto_resume_all()
        assert mgr_c._last_reattach_outcomes.get(sid, {}).get("reattached") is True
        session_c = mgr_c.sessions[sid]
        await _wait_for_condition(
            lambda: session_c.status == AgentStatus.IDLE,
            desc="generation C finishes turn",
        )
        await _flush_session(session_c)

        texts = [row["content"] for row in db.get_logs(sid, limit=200) if row["type"] == "text"]
        assert texts == [
            "DD Event 1",
            "DD Event 2",
            "DD Event 3",
            "DD Event 4",
            "DD Event 5",
        ]
        with db._conn(db_path) as c:
            usage_count = c.execute(
                "SELECT COUNT(*) FROM turn_usage WHERE session_id=?", (sid,)
            ).fetchone()[0]
        assert usage_count == 1
        await session_c._backend.disconnect()
    finally:
        await close_shared_runner_client()
        await daemon.stop()


# ── 6. `backend_survives` & `DrainController` Integration ──


@pytest.mark.asyncio
async def test_backend_survives_integration_codex_grok_and_drain_controller(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _init_isolated_db(tmp_path, monkeypatch)
    _patch_provider_safety_offline(monkeypatch, tmp_path)
    codex_gates = _setup_fake_codex(tmp_path, monkeypatch, scenario="simple")
    grok_gates = _setup_fake_grok(tmp_path, monkeypatch, scenario="simple")

    sock = tmp_path / "runner.sock"
    state_dir = tmp_path / "runner-state"
    monkeypatch.setenv("ORCHESTRA_RUNNER_SOCKET", str(sock))
    monkeypatch.setenv("ORCHESTRA_RUNNER_RUNTIMES", "codex,grok")

    work = tmp_path / "work"
    work.mkdir()
    _create_db_session(
        sid="s-surv-codex",
        name="surv-codex",
        scope=str(work),
        cwd=str(work),
        model="gpt-5.6-sol",
        backend_type="codex",
    )
    _create_db_session(
        sid="s-surv-grok",
        name="surv-grok",
        scope=str(work),
        cwd=str(work),
        model="grok-4.6",
        backend_type="grok",
    )

    daemon = RunnerDaemon(socket_path=sock, state_dir=state_dir, gc_interval_s=0)
    await daemon.start()
    try:
        s_codex = AgentSession(
            id="s-surv-codex",
            name="surv-codex",
            role="worker",
            scope=str(work),
            cwd=str(work),
            model="gpt-5.6-sol",
            backend_type="codex",
            status=AgentStatus.IDLE,
        )
        s_grok = AgentSession(
            id="s-surv-grok",
            name="surv-grok",
            role="worker",
            scope=str(work),
            cwd=str(work),
            model="grok-4.6",
            backend_type="grok",
            status=AgentStatus.IDLE,
        )

        await s_codex.send("stay alive codex", provenance=USER_PROV)
        await _wait_for_file(codex_gates / "turn_active")
        await s_grok.send("stay alive grok", provenance=USER_PROV)
        await _wait_for_file(grok_gates / "grok_active")

        assert s_codex._backend.survives_restart(target="web") is True
        assert s_codex._backend.survives_restart(target="all") is False
        assert backend_survives(s_codex, target="web") is True
        assert backend_survives(s_codex, target="all") is False

        assert s_grok._backend.survives_restart(target="web") is True
        assert s_grok._backend.survives_restart(target="all") is False
        assert backend_survives(s_grok, target="web") is True
        assert backend_survives(s_grok, target="all") is False

        # When ORCHESTRA_RUNNER_RUNTIMES="" -> survives_restart is False.
        monkeypatch.setenv("ORCHESTRA_RUNNER_RUNTIMES", "")
        assert s_codex._backend.survives_restart(target="web") is False
        assert backend_survives(s_codex, target="web") is False
        assert s_grok._backend.survives_restart(target="web") is False
        assert backend_survives(s_grok, target="web") is False

        # Re-enable flag and test DrainController.detach_surviving_sessions().
        monkeypatch.setenv("ORCHESTRA_RUNNER_RUNTIMES", "codex,grok")
        codex_proc_id = s_codex._backend.runner_proc_id
        grok_proc_id = s_grok._backend.runner_proc_id
        mgr = SessionManager()
        mgr.sessions[s_codex.id] = s_codex
        mgr.sessions[s_grok.id] = s_grok
        drain = DrainController(mgr)
        detached_names = await drain.detach_surviving_sessions()
        assert detached_names == ["surv-codex", "surv-grok"]

        # Both remote CLI processes stay alive on RunnerDaemon after detach!
        assert daemon.procs._procs[codex_proc_id].state == "running"
        assert daemon.procs._procs[grok_proc_id].state == "running"

        # Release both so daemon cleanup is immediate.
        (codex_gates / "release_finish").write_text("1", encoding="utf-8")
        (grok_gates / "grok_release").write_text("1", encoding="utf-8")
        for s in (s_codex, s_grok):
            if s._listen_task is not None:
                await asyncio.wait_for(s._listen_task, timeout=5.0)
    finally:
        await close_shared_runner_client()
        await daemon.stop()


@pytest.mark.asyncio
async def test_legacy_local_path_untouched_when_flag_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _init_isolated_db(tmp_path, monkeypatch)
    _patch_provider_safety_offline(monkeypatch, tmp_path)
    codex_gates = _setup_fake_codex(tmp_path, monkeypatch, scenario="simple")
    (codex_gates / "release_finish").write_text("1", encoding="utf-8")

    # Runner socket intentionally points to a non-existent path; legacy mode must never connect!
    monkeypatch.setenv("ORCHESTRA_RUNNER_SOCKET", str(tmp_path / "must-not-touch.sock"))
    monkeypatch.setenv("ORCHESTRA_RUNNER_RUNTIMES", "")

    work = tmp_path / "work"
    work.mkdir()
    sid = "sess-legacy-codex"
    _create_db_session(
        sid=sid,
        name="legacy-codex",
        scope=str(work),
        cwd=str(work),
        model="gpt-5.6-sol",
        backend_type="codex",
    )
    session = AgentSession(
        id=sid,
        name="legacy-codex",
        role="worker",
        scope=str(work),
        cwd=str(work),
        model="gpt-5.6-sol",
        backend_type="codex",
        status=AgentStatus.IDLE,
    )
    await session.send("legacy local run", provenance=USER_PROV)
    await _wait_for_condition(
        lambda: session.status == AgentStatus.IDLE,
        desc="legacy local Codex turn completes",
    )
    await _flush_session(session)
    assert session._backend is not None
    assert session._backend._remote_proc is None
    assert session._backend.survives_restart(target="web") is False
    assert db.runtime_attachment_get(sid) is None
    assert any(row["content"] == "Simple turn done" for row in db.get_logs(sid, limit=100))
    await session._backend.disconnect()
