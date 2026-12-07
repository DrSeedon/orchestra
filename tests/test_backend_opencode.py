"""Unit tests for the built-in OpenCode CLI runtime backend (`runtime="opencode"`)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from app.backend_opencode import (
    OpenCodeBackend,
    build_opencode_mcp_config,
    is_free_opencode_model,
    opencode_readiness,
)
from app.backend_protocol import BackendLike
from app.models import backend_for_model, get_model_spec, resolve_model
from app.quota_gate import quota_bucket_for_model
from app.runtime_registry import (
    BUILTIN_RUNTIMES,
    BackendBuildContext,
    RuntimeReadinessContext,
    build_backend,
    get_runtime,
)


class _FakeStream:
    def __init__(self, lines: list[bytes]) -> None:
        self._lines = list(lines)

    async def readline(self) -> bytes:
        if not self._lines:
            return b""
        return self._lines.pop(0)

    async def read(self, _n: int = -1) -> bytes:
        data = b"".join(self._lines)
        self._lines.clear()
        return data


class _FakeProcess:
    def __init__(
        self,
        stdout_lines: list[dict | str],
        *,
        stderr: bytes = b"",
        returncode: int = 0,
        block_until_terminated: bool = False,
    ) -> None:
        encoded = [
            (json.dumps(line) + "\n").encode("utf-8") if isinstance(line, dict) else (line + "\n").encode("utf-8")
            for line in stdout_lines
        ]
        self.stdout = _FakeStream(encoded)
        self.stderr = _FakeStream([stderr] if stderr else [])
        self.returncode: int | None = None
        self._target_rc = returncode
        self._block = block_until_terminated
        self._terminated = asyncio.Event()
        self.terminated_called = False
        self.killed_called = False

    async def wait(self) -> int:
        if self._block and not self._terminated.is_set():
            await self._terminated.wait()
        self.returncode = self._target_rc
        return self.returncode

    def terminate(self) -> None:
        self.terminated_called = True
        self._target_rc = -15
        self._terminated.set()

    def kill(self) -> None:
        self.killed_called = True
        self._target_rc = -9
        self._terminated.set()


def test_build_opencode_mcp_config_stdio_and_remote():
    cfg = build_opencode_mcp_config({
        "orchestra": {
            "command": "/usr/bin/python3",
            "args": ["-m", "app.mcp_stdio"],
            "env": {"ORCHESTRA_SESSION_ID": "s-1", "PORT": 8080},
            "cwd": "/tmp/work",
        },
        "remote_api": {
            "url": "https://mcp.example.com/sse",
            "headers": {"Authorization": "Bearer tok"},
        },
    })
    assert cfg == {
        "servers": {
            "orchestra": {
                "type": "local",
                "command": ["/usr/bin/python3", "-m", "app.mcp_stdio"],
                "environment": {"ORCHESTRA_SESSION_ID": "s-1", "PORT": "8080"},
                "cwd": "/tmp/work",
            },
            "remote_api": {
                "type": "remote",
                "url": "https://mcp.example.com/sse",
                "headers": {"Authorization": "Bearer tok"},
            },
        }
    }
    assert build_opencode_mcp_config({}) == {}


def test_is_free_opencode_model():
    assert is_free_opencode_model("opencode/subq-savant-1.4-free") is True
    assert is_free_opencode_model("opencode/deepseek-v4.1-flash-free") is True
    assert is_free_opencode_model("opencode/big-pickle") is True
    assert is_free_opencode_model("opencode/gpt-6.2-sol") is False
    assert is_free_opencode_model("opencode/claude-opus-5-5") is False


@pytest.mark.asyncio
async def test_opencode_readiness_binary_and_credentials(monkeypatch, tmp_path):
    monkeypatch.setattr("app.backend_opencode.find_opencode_binary", lambda explicit=None: None)
    res = await opencode_readiness(RuntimeReadinessContext(model="opencode/subq-savant-1.4-free"))
    assert res.credentials_ready is False
    assert res.catalog_ready is False

    monkeypatch.setattr("app.backend_opencode.find_opencode_binary", lambda explicit=None: "/usr/local/bin/opencode")
    monkeypatch.delenv("OPENCODE_API_KEY", raising=False)
    monkeypatch.setattr("app.backend_opencode._has_opencode_credentials", lambda: False)

    res_free = await opencode_readiness(RuntimeReadinessContext(model="opencode/subq-savant-1.4-free"))
    assert res_free.credentials_ready is True
    assert res_free.catalog_ready is True

    res_paid = await opencode_readiness(RuntimeReadinessContext(model="opencode/gpt-6.2-sol"))
    assert res_paid.credentials_ready is False
    assert res_paid.catalog_ready is True

    monkeypatch.setattr("app.backend_opencode._has_opencode_credentials", lambda: True)
    res_paid_ok = await opencode_readiness(RuntimeReadinessContext(model="opencode/gpt-6.2-sol"))
    assert res_paid_ok.credentials_ready is True
    assert res_paid_ok.catalog_ready is True


@pytest.mark.asyncio
async def test_opencode_backend_streaming_resume_and_cleanup(monkeypatch, tmp_path):
    fake_bin = tmp_path / "opencode"
    fake_bin.write_text("#!/bin/sh\nexit 0\n")
    fake_bin.chmod(0o755)

    captured_calls: list[tuple[list[str], dict[str, str]]] = []
    turn1_events = [
        {"type": "step_start", "sessionID": "ses_abc123", "part": {"type": "step-start"}},
        {"type": "reasoning", "sessionID": "ses_abc123", "part": {"type": "reasoning", "text": "checking cwd"}},
        {
            "type": "tool_use",
            "sessionID": "ses_abc123",
            "part": {
                "type": "tool",
                "tool": "bash",
                "callID": "call_1",
                "state": {
                    "status": "completed",
                    "input": {"command": "pwd"},
                    "output": "/tmp/repo\n",
                    "title": "pwd",
                },
            },
        },
        {
            "type": "step_finish",
            "sessionID": "ses_abc123",
            "part": {
                "reason": "tool-calls",
                "tokens": {"total": 2000, "input": 1800, "output": 20, "reasoning": 10, "cache": {"write": 0, "read": 170}},
                "cost": 0,
            },
        },
        {"type": "text", "sessionID": "ses_abc123", "part": {"type": "text", "text": "/tmp/repo"}},
        {
            "type": "step_finish",
            "sessionID": "ses_abc123",
            "part": {
                "reason": "stop",
                "tokens": {"total": 2110, "input": 100, "output": 10, "reasoning": 0, "cache": {"write": 0, "read": 2000}},
                "cost": 0,
            },
        },
    ]

    async def _fake_exec(*cmd, cwd=None, env=None, **kwargs):
        captured_calls.append((list(cmd), dict(env or {})))
        return _FakeProcess(turn1_events)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)

    backend = OpenCodeBackend(
        model="opencode/subq-savant-1.4-free",
        cwd=str(tmp_path),
        system_prompt="You are a careful test agent.",
        mcp_servers={"orchestra": {"command": "python3", "args": ["-m", "app.mcp_stdio"], "env": {"FOO": "1"}}},
        effort="high",
        context_limit=4_000_000,
        binary=str(fake_bin),
    )
    await backend.connect()
    assert backend.is_alive is True
    assert backend._prompt_file is not None and backend._prompt_file.is_file()
    prompt_path = backend._prompt_file

    await backend.send("-leading-dash prompt")
    events = [ev async for ev in backend.events()]

    # Verify command & OPENCODE_CONFIG_CONTENT
    cmd, env = captured_calls[0]
    assert cmd[:9] == [str(fake_bin), "run", "--pure", "--format", "json", "--auto", "--dir", str(tmp_path), "-m"]
    assert env["PWD"] == str(tmp_path)
    assert "opencode/subq-savant-1.4-free" in cmd
    assert "--variant" in cmd and "high" in cmd
    assert cmd[-2:] == ["--", "-leading-dash prompt"]
    assert "-s" not in cmd

    cfg = json.loads(env["OPENCODE_CONFIG_CONTENT"])
    assert cfg["permission"] == "allow"
    assert cfg["instructions"] == [str(prompt_path)]
    assert "orchestra" in cfg["mcp"]["servers"]

    # Verify streamed events & usage accounting
    assert backend.session_id == "ses_abc123"
    types = [ev.type for ev in events]
    assert types == ["thinking", "tool_use", "tool_result", "text", "turn_end"]
    assert events[1].content == "bash: pwd"
    assert events[2].content == "/tmp/repo\n"
    assert events[3].content == "/tmp/repo"
    turn_end = events[4]
    assert turn_end.metadata["ok"] is True
    assert turn_end.metadata["stop_reason"] == "end_turn"
    assert turn_end.metadata["session_id"] == "ses_abc123"
    assert turn_end.metadata["cost_usd"] == 0.0
    assert turn_end.metadata["billing_mode"] == "free"
    assert turn_end.usage is not None
    assert turn_end.usage.aggregate.input_tokens == 1900
    assert turn_end.usage.aggregate.output_tokens == 30
    assert turn_end.usage.aggregate.cache_read_tokens == 2170

    # Second turn resumes with -s ses_abc123 and supports retarget_model
    backend.retarget_model("opencode/deepseek-v4.1-flash-free")
    await backend.send("follow up")
    _ = [ev async for ev in backend.events()]
    cmd2, _ = captured_calls[1]
    assert "-s" in cmd2 and "ses_abc123" in cmd2
    assert "opencode/deepseek-v4.1-flash-free" in cmd2

    await backend.disconnect()
    assert backend.is_alive is False
    assert not prompt_path.exists()


@pytest.mark.asyncio
async def test_opencode_backend_error_and_nonzero_exit(monkeypatch, tmp_path):
    fake_bin = tmp_path / "opencode"
    fake_bin.write_text("#!/bin/sh\nexit 1\n")
    fake_bin.chmod(0o755)

    async def _fake_exec(*cmd, **kwargs):
        return _FakeProcess(
            [{"type": "error", "error": {"message": "rate limit exceeded"}}],
            stderr=b"fatal: provider error\n",
            returncode=1,
        )

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)

    backend = OpenCodeBackend(model="opencode/subq-savant-1.4-free", cwd=str(tmp_path), binary=str(fake_bin))
    await backend.connect()
    await backend.send("hi")
    events = [ev async for ev in backend.events()]
    error_msgs = [ev.content for ev in events if ev.type == "error"]
    assert "rate limit exceeded" in error_msgs
    assert "fatal: provider error" in error_msgs
    assert events[-1].type == "turn_end"
    assert events[-1].metadata["ok"] is False
    await backend.disconnect()


def test_opencode_registry_models_and_quota_integration(tmp_path):
    assert "opencode" in BUILTIN_RUNTIMES
    runtime_def = get_runtime("opencode")
    assert runtime_def.id == "opencode"
    assert runtime_def.capabilities.event_stream == "per_turn"
    assert runtime_def.capabilities.resume is True

    assert resolve_model("savant") == "opencode/subq-savant-1.4-free"
    spec = get_model_spec(resolve_model("savant"))
    assert spec.runtime == "opencode"
    assert spec.provider == "opencode"
    assert spec.context_length == 4_000_000
    assert spec.price_input == 0.0
    assert spec.price_output == 0.0
    assert backend_for_model("opencode/subq-savant-1.4-free") == "opencode"
    assert quota_bucket_for_model("opencode/subq-savant-1.4-free") is None

    ctx = BackendBuildContext(
        model="opencode/subq-savant-1.4-free",
        provider="opencode",
        cwd=str(tmp_path),
        system_prompt="sys",
        resume_session_id=None,
        mcp_servers={},
        is_orchestrator=False,
        scope=str(tmp_path),
        pipeline="default",
        role="worker",
        profile="",
        effort=None,
        context_limit=spec.context_length,
    )
    backend = build_backend("opencode", ctx)
    assert isinstance(backend, OpenCodeBackend)
    assert isinstance(backend, BackendLike)
