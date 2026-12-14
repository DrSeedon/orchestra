"""Offline Antigravity runtime contract tests over the production ACP adapter."""

import asyncio
import re
import stat

import pytest

from app import antigravity_auth, backend_antigravity, db
from app.events import MessageProvenance
from app.models import backend_for_model, get_model_spec, resolve_model
from app.native_requests import bind_session
from app.runtime_registry import BackendBuildContext, build_backend, get_runtime
from app.usage_contract import KnownContext
from tests.test_antigravity_acp import end, owner_message, stand, turn, wait_prompt
from tests.test_antigravity_acp_r2 import real_session, send_and_finish


RAW_MODELS = (
    "gemini-3.6-flash-high",
    "gemini-3.6-flash-medium",
    "gemini-3.6-flash-low",
    "gemini-3.5-flash-high",
    "gemini-3.5-flash-medium",
    "gemini-3.5-flash-low",
    "gemini-3.1-pro-high",
    "gemini-3.1-pro-low",
    "claude-sonnet-4-6",
    "claude-opus-4-6-thinking",
    "gpt-oss-120b-medium",
)
TOKEN_SHAPED_SENTINEL = "ya29." + "A" * 64


def test_t1_namespaced_model_surface_and_runtime_capabilities_are_exact():
    runtime = get_runtime("antigravity")

    assert tuple(
        model_id for model_id in (f"antigravity/{raw}" for raw in RAW_MODELS)
        if backend_for_model(model_id) == "antigravity"
    ) == tuple(f"antigravity/{raw}" for raw in RAW_MODELS)
    for raw in RAW_MODELS:
        spec = get_model_spec(f"antigravity/{raw}")
        assert spec.runtime == "antigravity"
        assert spec.provider == "google-antigravity"
        expected_window = 1_000_000 if raw == "claude-opus-4-6-thinking" else 128_000
        assert spec.context_length == expected_window

    assert resolve_model("agy-flash") == "antigravity/gemini-3.8-flash-medium"
    assert resolve_model("agy-pro") == "antigravity/gemini-3.1-pro-low"
    assert resolve_model("agy-sonnet") == "antigravity/claude-sonnet-5-5-medium"
    assert resolve_model("agy-opus") == "antigravity/claude-opus-5-5-medium"
    assert resolve_model("agy-gptoss") == "antigravity/gpt-oss-120b-medium"
    # The new surface must not steal the existing Claude upgrade alias.
    assert resolve_model("claude-sonnet-4-6") == "claude-sonnet-5-5[1m]"
    assert backend_for_model(resolve_model("claude-sonnet-4-6")) == "claude"

    assert runtime.capabilities.to_dict() == {
        "event_stream": "per_turn",
        "mid_turn_inject": True,
        "reconnect": False,
        "hibernate": False,
        "process_liveness": True,
        "resume": True,
        "resume_across_models": False,
        "model_retarget": True,
        "automated_prompts": False,
        "subagents": False,
    }



@pytest.fixture
def profile_homes(stand, monkeypatch, tmp_path):
    db.init_db()
    monkeypatch.setattr(backend_antigravity, "ANTIGRAVITY_HOME_ROOT", tmp_path / "worker-homes")
    monkeypatch.setenv("ANTIGRAVITY_AUTO_APPROVE", "0")
    profiles = {}
    for name in ("profile-a", "profile-b"):
        home = tmp_path / name
        home.mkdir(mode=0o700)
        antigravity_auth.ensure_credits_disabled(home)
        antigravity_auth.atomic_private_write(
            home / ".gemini/antigravity-acp/settings.json", b'{"useG1Credits": false}',
        )
        with db._conn() as conn:
            conn.execute("INSERT INTO profiles(name,config_dir) VALUES(?,?)", (name, str(home)))
        profiles[name] = home
    monkeypatch.setattr(backend_antigravity, "_has_cached_credentials",
                        lambda home: home in profiles.values())
    return profiles


def _build(cwd, session_id, *, profile, resume=None):
    cwd.mkdir()
    context = BackendBuildContext(
        model="antigravity/gemini-4-carbon-medium",
        provider="google-antigravity",
        cwd=str(cwd),
        system_prompt=f"SYSTEM-{session_id}",
        resume_session_id=resume,
        mcp_servers={
            "orchestra": {
                "command": "/bin/false",
                "args": [],
                "env": {
                    "ORCHESTRA_SESSION_ID": session_id,
                    "INTERNAL_TOKEN": TOKEN_SHAPED_SENTINEL,
                },
            },
        },
        is_orchestrator=False,
        scope=str(cwd),
        pipeline="default",
        role="worker",
        profile=profile,
        effort="medium",
        context_limit=1000,
    )
    backend = build_backend("antigravity", context)
    backend.app_session_id = session_id
    return backend


@pytest.mark.asyncio
async def test_t1_two_workers_stream_tools_resume_and_keep_every_state_path_private(
    stand, profile_homes, tmp_path, caplog,
):
    caplog.set_level("DEBUG")
    assert re.fullmatch(r"ya29\.[A-Za-z0-9_-]{40,}", TOKEN_SHAPED_SENTINEL)
    first = _build(tmp_path / "work-a", "session-a", profile="profile-a")
    second = _build(tmp_path / "work-b", "session-b", profile="profile-b", resume="resume-b-exact")
    await second.connect()
    bind_session(second._owner, second.session_id, second.app_session_id)
    events_a, events_b = await asyncio.gather(turn(first, "payload-a"), turn(second, "payload-b"))

    assert end(events_a).metadata["ok"], events_a
    assert end(events_b).metadata["ok"], events_b
    assert first.session_id == "mock-session-1"
    assert second.session_id == "resume-b-exact"
    assert first._owner.process.pid != second._owner.process.pid
    trace = stand.trace()
    servers = []
    for backend, profile, events, payload, method in (
        (first, "profile-a", events_a, "payload-a", "session/new"),
        (second, "profile-b", events_b, "payload-b", "session/resume"),
    ):
        home = profile_homes[profile]
        assert backend.home == backend._owner.home == home
        assert stat.S_IMODE(home.stat().st_mode) == 0o700
        assert stat.S_IMODE((home / ".orchestra-acp.lock").stat().st_mode) == 0o600
        assert not list(home.rglob("*oauth-token*"))
        for path in home.rglob("*.json"):
            assert stat.S_IMODE(path.stat().st_mode) == 0o600
        spawn = next(row for row in trace if row["method"] == "spawn" and row["home"] == str(home))
        assert spawn["argv"] == [
            "acp", "--disable-telemetry", "--gemini-dir", str(home / ".gemini"),
            "--app-data-dir", "antigravity-acp",
        ]
        vendor_trace = [row for row in trace if row["pid"] == spawn["pid"]]
        request = next(row["params"] for row in vendor_trace if row["method"] == method)
        assert request["cwd"] == backend.cwd
        server, = request["mcpServers"]
        servers.append(server)
        env = {item["name"]: item["value"] for item in server["env"]}
        assert env["ORCHESTRA_SESSION_ID"] == backend.app_session_id
        assert env["INTERNAL_TOKEN"] == TOKEN_SHAPED_SENTINEL
        assert "--require-active-acp-turn" in server["args"]
        prompt = next(row for row in vendor_trace if row["method"] == "prompt_start")
        if method == "session/resume":
            assert request["sessionId"] == "resume-b-exact"
            assert "SYSTEM-session-b" not in prompt["role"]
            assert f"ServerName={server['name']}" in prompt["role"]
        else:
            assert prompt["role"] == "[Orchestra role instructions]\nSYSTEM-session-a"
        assert prompt["text"] == payload
        assert [event.content for event in events if event.type == "stream"] == [f"{backend.session_id}:{payload}"]
        use = next(event for event in events if event.type == "tool_use")
        result = next(event for event in events if event.type == "tool_result")
        assert use.metadata["tool_use_id"] == result.metadata["tool_use_id"]
        assert use.metadata["tool_name"] == result.metadata["tool_name"] == "mock-tool"
        assert not result.metadata["is_error"]
        terminal = end(events)
        assert terminal.metadata["session_id"] == backend.session_id
        assert terminal.metadata["selected_model"] == "gemini-4-carbon-medium"
        assert terminal.metadata["ok"] and terminal.metadata["cost_unaccounted"]
        assert isinstance(terminal.usage.current, KnownContext) and terminal.usage.current.tokens == 200
        assert TOKEN_SHAPED_SENTINEL not in repr(events)

    assert servers[0]["name"] != servers[1]["name"]
    assert not (tmp_path / "worker-homes").exists()
    assert TOKEN_SHAPED_SENTINEL not in caplog.text


@pytest.mark.asyncio
async def test_t1_tool_error_preserves_terminal_success_and_is_not_silent(stand):
    events = await turn(stand.backend(), "RECOVERED")
    failed_tool = next(event for event in events if event.type == "tool_result")
    assert failed_tool.metadata["is_error"] is True
    assert "synthetic failure details" in failed_tool.content
    assert not any(event.type == "error" for event in events)
    terminal = end(events)
    assert terminal.metadata["ok"] is True
    assert terminal.metadata["stop_reason"] == "end_turn"
    assert "model_error" not in terminal.metadata


@pytest.mark.asyncio
async def test_t1_interrupt_cancels_the_owned_turn_without_killing_the_other_profile(
    stand, profile_homes, tmp_path,
):
    first = _build(tmp_path / "work-a", "session-a", profile="profile-a")
    second = _build(tmp_path / "work-b", "session-b", profile="profile-b")
    await first.send(owner_message("WAVE38_CANCEL"))
    await wait_prompt(stand)
    await second.send(owner_message("BLOCK"))
    await wait_prompt(stand, 2)
    own_process = first._owner.process
    other_process = second._owner.process
    try:
        assert first.is_alive and second.is_alive
        assert await first.interrupt()
        terminal = end([event async for event in first.events()])
        assert terminal.metadata["ok"] is False
        assert terminal.metadata["stop_reason"] == "interrupt"
        assert terminal.metadata["model_error"] == "interrupted"
        assert terminal.metadata["session_id"] == first.session_id
        assert terminal.usage.aggregate.input_tokens == 40
        assert terminal.usage.aggregate.output_tokens == 16
        assert terminal.usage.aggregate.cache_read_tokens == 20
        assert second._owner.process is other_process and other_process.returncode is None
        assert not second._task.done()
        cancels = [row for row in stand.trace() if row["method"] == "session/cancel"]
        assert [(row["pid"], row["params"]["sessionId"]) for row in cancels] == [
            (own_process.pid, first.session_id),
        ]
    finally:
        await second.interrupt()

    assert end(await turn(second, "still usable")).metadata["ok"]
    assert all(not list(home.rglob("*oauth-token*")) for home in profile_homes.values())
    assert not (tmp_path / "worker-homes").exists()


@pytest.mark.asyncio
async def test_t1_antigravity_manual_compact_uses_summary_then_force_fresh(stand, real_session):
    session = real_session
    await send_and_finish(session, "INITIAL_CONTEXT")
    old_id = session.session_id
    count = len(stand.trace())
    denied = await session.compact()
    assert denied["ok"] is False and "antigravity_interactive_only" in denied["error"]
    assert len(stand.trace()) == count

    result = await session.compact(provenance=MessageProvenance("user", ("owner",), "manual_compact"))
    if session._listen_task is not None:
        await session._listen_task
    await session._drain_persist()
    assert result["ok"] is True
    assert session.session_id != old_id and session.session_id_history[-1]["session_id"] == old_id
    assert db.get_session(session.id)["session_id"] == session.session_id
    compact_prompt, fresh_prompt = [row for row in stand.trace()[count:] if row["method"] == "prompt_start"]
    assert compact_prompt["session"] == old_id
    assert "Context compaction requested" in compact_prompt["text"]
    assert fresh_prompt["session"] == session.session_id
    assert "[PREVIOUS CONTEXT SUMMARY" in fresh_prompt["text"]
    assert compact_prompt["text"] in fresh_prompt["text"]
