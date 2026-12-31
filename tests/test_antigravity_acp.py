"""Persistent ACP behavior over real stdio, with credential-free fake and no egress.

Run via scripts/run_antigravity_offline.sh: a kernel namespace cuts all external
routes; the runner also forbids real provider binaries and production file reads.
"""
import asyncio
import ast
from collections import Counter
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import socket
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio

from app import antigravity_acp as acp
from app import backend_antigravity as agy
from app.events import InjectedMessage, MessageProvenance
from app.runtime_registry import RuntimeReadinessContext

ROOT = Path(__file__).resolve().parents[1]
FAKE = ROOT / "tests/acp_mock/fake_agy_acp.py"
USER = MessageProvenance("user", ("owner",))


def owner_message(text):
    return InjectedMessage(text, USER, "synthetic-event")


@pytest.fixture
def offline_audit():
    """Run real audited calls under the launcher's policy in direct pytest."""
    import pwd
    import sys

    script = ROOT / "scripts/run_antigravity_offline.py"
    module = ast.parse(script.read_text(), filename=str(script))
    audit = next(node for node in module.body if isinstance(node, ast.FunctionDef) and node.name == "audit")
    scope = {"os": os, "pwd": pwd, "Path": Path, "ROOT": ROOT, "FAKE": FAKE,
             "SANDBOX": ROOT, "LOCAL_CONTRACTS": False}
    exec(compile(ast.Module(body=[audit], type_ignores=[]), str(script), "exec"), scope)
    callback = scope["audit"]
    events = {"socket.getaddrinfo", "subprocess.Popen", "sqlite3.connect"}

    def deny_probe(event, args):
        if callback is not None and event in events:
            callback(event, args)
            # Keep CI isolated if the policy ever stops denying a probe.
            raise AssertionError(f"offline harness admitted {event}")

    sys.addaudithook(deny_probe)
    yield
    callback = None  # Python audit hooks are process-wide and cannot be removed.


@pytest_asyncio.fixture
async def stand(tmp_path, monkeypatch, request):
    assert os.environ.get("ORCHESTRA_ACP_OFFLINE") == "1", "use the isolated runner"
    home = tmp_path / "profile"
    for path, content in {
        ".gemini/antigravity-cli/settings.json": {"useG1Credits": False},
        ".gemini/antigravity-acp/settings.json": {"useG1Credits": False},
        ".gemini/config/config.json": {"userSettings": {"useAiCredits": False}},
    }.items():
        f = home / path
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps(content))
    trace_file = tmp_path / "trace.jsonl"
    monkeypatch.setattr(agy, "ANTIGRAVITY_BIN", str(FAKE))
    monkeypatch.setattr(agy, "ANTIGRAVITY_AUTH_HOME", home)
    monkeypatch.setattr(agy, "_has_cached_credentials", lambda path: path == home.resolve())
    # Exact synthetic CLI environment: no real account, .env, proxies or MCP token.
    monkeypatch.setattr(agy, "cli_environment", lambda path: {
        "HOME": str(path), "PATH": "/usr/bin:/bin", "AGY_MOCK_TRACE": str(trace_file),
        "AGY_MOCK_MODE": os.environ.get("AGY_MOCK_MODE", "normal"),
        "AGY_MOCK_MAX_ACTIVE": os.environ.get("ANTIGRAVITY_MAX_CONCURRENT_TURNS", "0"),
    })
    from app import provider_safety, models
    egress = AsyncMock()
    monkeypatch.setattr(provider_safety, "verify_provider_egress", egress)
    monkeypatch.setattr(provider_safety, "record_provider_activity", lambda _: None)
    monkeypatch.setattr(models, "is_provider_disabled", lambda _: False)

    def backend(*, model="gemini-4-carbon-medium", resume=None, role="synthetic role"):
        return agy.AntigravityBackend(SimpleNamespace(
            model="antigravity/" + model, cwd=str(tmp_path), system_prompt=role,
            mcp_servers={"orchestra": {"command": "/bin/false", "args": [], "env": {}}},
            context_limit=1000, resume_session_id=resume, profile=""))

    def trace():
        return [json.loads(row) for row in trace_file.read_text().splitlines()] if trace_file.exists() else []

    evidence_dir = (
        Path(os.environ["ORCHESTRA_ACP_EVIDENCE_DIR"])
        if os.environ.get("ORCHESTRA_ACP_EVIDENCE_DIR")
        else tmp_path / "evidence"
    )
    evidence_dir.mkdir(parents=True, exist_ok=True)
    yield SimpleNamespace(home=home, trace=trace, backend=backend, egress=egress, evidence=evidence_dir)
    await acp.shutdown_profiles()
    assert not list(home.rglob("*token*")), "no token copies may be created"
    with (evidence_dir / "mock-counters.jsonl").open("a") as f:
        f.write(json.dumps({"test": request.node.name, "methods": dict(Counter(r["method"] for r in trace())),
                           "pids": sorted({r["pid"] for r in trace()}), "token_files": 0}) + "\n")


async def turn(backend, text):
    await backend.send(owner_message(text))
    events = [event async for event in backend.events()]
    await backend._task
    assert sum(e.type == "turn_end" for e in events) == 1
    return events


def end(events):
    return next(e for e in events if e.type == "turn_end")


async def wait_prompt(stand, number=1):
    async with asyncio.timeout(3):
        while sum(r["method"] == "prompt_start" for r in stand.trace()) < number:
            await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_one_daemon_multiple_turns_and_instances(stand):
    a, b = stand.backend(role="role-a"), stand.backend(role="role-b")
    await a.connect()
    await b.connect()
    assert not stand.trace()  # lazy connect is passive
    assert not a.is_alive
    first = await turn(a, "one")
    second = await turn(a, "two")
    third = await turn(b, "three")
    assert all(end(e).metadata["ok"] for e in (first, second, third))
    assert a.session_id != b.session_id
    methods = Counter(r["method"] for r in stand.trace())
    assert methods["spawn"] == methods["initialize"] == methods["authenticate"] == 1
    assert methods["session/new"] == 2 and methods["session/prompt"] == 3
    assert first[-1].usage.current.tokens == 200
    assert first[-1].metadata["cost_unaccounted"] is True
    assert all("WRONG" not in e.content for events in (first, second, third) for e in events)
    prompts = [r for r in stand.trace() if r["method"] == "prompt_start"]
    assert [r["role"] for r in prompts] == ["[Orchestra role instructions]\nrole-a", "", "[Orchestra role instructions]\nrole-b"]
    await a.disconnect()
    assert b.is_alive  # disconnecting a session does not kill the app-owned daemon
    assert end(await turn(b, "four")).metadata["ok"]


@pytest.mark.asyncio
async def test_profile_concurrency_and_event_isolation(stand, monkeypatch, tmp_path):
    # Explicit profile cap: up to 3 run while the 4th waits.
    monkeypatch.setenv("ANTIGRAVITY_MAX_CONCURRENT_TURNS", "3")
    sessions = []
    for idx, model in enumerate(("gemini-4-carbon-medium", "gemini-4-argon-medium", "gemini-4-carbon-medium", "gemini-4-argon-medium")):
        cwd_i = tmp_path / f"proj-{idx}"; cwd_i.mkdir()
        inst = agy.AntigravityBackend(SimpleNamespace(
            model="antigravity/" + model, cwd=str(cwd_i), system_prompt=f"role-{idx}",
            mcp_servers={"orchestra": {"command": "/bin/false", "args": [], "env": {"ORCHESTRA_SESSION_ID": f"sess-{idx}"}}},
            context_limit=1000, resume_session_id=None, profile=""))
        sessions.append(inst)
    results = await asyncio.gather(*(turn(s, f"msg-{i}") for i, s in enumerate(sessions)))
    for i, (s, evs) in enumerate(zip(sessions, results)):
        assert [e.content for e in evs if e.type == "text"] == [f"{s.session_id}:msg-{i}"]
        assert all("WRONG" not in e.content for e in evs)
    starts = [r for r in stand.trace() if r["method"] == "prompt_start"]
    assert max(r["active_count"] for r in starts) >= 2
    assert max(r["active_count"] for r in starts) <= 3
    new_calls = [r["params"] for r in stand.trace() if r["method"] == "session/new"]
    assert len({c["cwd"] for c in new_calls}) == 4
    assert len({c["mcpServers"][0]["env"][0]["value"] for c in new_calls}) == 4
    # Same native session resumed concurrently is strictly serialized by session_lock:
    same_a = stand.backend(resume=sessions[0].session_id)
    same_b = stand.backend(resume=sessions[0].session_id)
    ra, rb = await asyncio.gather(turn(same_a, "seq-1"), turn(same_b, "seq-2"))
    assert end(ra).metadata["ok"] and end(rb).metadata["ok"]
    # Explicit ANTIGRAVITY_MAX_CONCURRENT_TURNS=1 still enforces strict 1-at-a-time order:
    await acp.shutdown_profiles()
    monkeypatch.setenv("ANTIGRAVITY_MAX_CONCURRENT_TURNS", "1")
    x, y = stand.backend(), stand.backend(model="gemini-4-argon-medium")
    before_idx = len(stand.trace())
    await asyncio.gather(turn(x, "x"), turn(y, "y"))
    order = [r["method"] for r in stand.trace()[before_idx:] if r["method"] in {"prompt_start", "prompt_end"}]
    assert order == ["prompt_start", "prompt_end"] * 2


@pytest.mark.asyncio
async def test_resume_capability_no_history_replay(stand):
    b = stand.backend(resume="existing-session")
    assert end(await turn(b, "resume")).metadata["ok"]
    methods = Counter(r["method"] for r in stand.trace())
    assert methods["session/resume"] == 1 and methods["session/new"] == 0


@pytest.mark.asyncio
async def test_managed_acp_resume_explains_how_to_call_its_lazy_mcp_tools(stand):
    from app import db
    from app.native_requests import bind_session

    db.init_db()
    backend = stand.backend(resume="existing-session", role="")
    backend.app_session_id = "managed-app"
    await backend.connect()
    bind_session(backend._owner, backend.session_id, backend.app_session_id)
    assert end(await turn(backend, "first")).metadata["ok"]
    assert end(await turn(backend, "next")).metadata["ok"]
    registration = next(row for row in stand.trace() if row["method"] == "session/resume")
    server = registration["params"]["mcpServers"][0]["name"]
    prompts = [row for row in stand.trace() if row["method"] == "prompt_start"]
    assert f"ServerName={server}" in prompts[0]["role"]
    assert "call_mcp_tool" in prompts[0]["role"] and "merge_worker" in prompts[0]["role"]
    assert prompts[1]["role"] == ""


@pytest.mark.asyncio
async def test_unsupported_resume_never_silently_creates_new(stand, monkeypatch):
    monkeypatch.setenv("AGY_MOCK_MODE", "no-resume")
    assert not end(await turn(stand.backend(resume="retained-session"), "no")).metadata["ok"]
    assert not any(r["method"] in {"session/new", "session/prompt", "session/resume"} for r in stand.trace())


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["init-death", "auth-error"])
async def test_start_failure_allows_one_cached_attempt_per_explicit_turn(stand, monkeypatch, mode):
    monkeypatch.setenv("AGY_MOCK_MODE", mode)
    for attempt in range(1, 4):
        backend = stand.backend()
        assert not end(await turn(backend, "no replay")).metadata["ok"]
        assert backend._owner.failure and backend._owner.process.returncode is not None
        trace = stand.trace()
        methods = Counter(row["method"] for row in trace)
        assert methods["spawn"] == methods["initialize"] == attempt
        assert methods["authenticate"] == (attempt if mode == "auth-error" else 0)
        assert methods["session/prompt"] == methods["session/new"] == 0
        assert all(row["argv"][0] == "acp" for row in trace if row["method"] == "spawn")
        assert all(row["params"] == {"methodId": "oauth-personal"}
                   for row in trace if row["method"] == "authenticate")


@pytest.mark.asyncio
@pytest.mark.parametrize("message", ["DIE", "MALFORMED", "ERROR"])
async def test_turn_failure_no_automatic_prompt_replay_or_restart(stand, message):
    b = stand.backend()
    events = await turn(b, message)
    assert not end(events).metadata["ok"]
    assert "synthetic-secret" not in str(events)
    owner = b._owner
    first_child = owner.process
    assert bool(owner.failure) is (message != "ERROR")
    assert Counter(r["method"] for r in stand.trace())["spawn"] == 1
    assert [r["text"] for r in stand.trace() if r["method"] == "prompt_start"] == [message]

    # Only a later explicit input may reopen a dead child. A terminal RPC
    # rejection is session-local and must leave the existing child intact.
    followups = [f"later user action {i}" for i in range(3)]
    for text in followups:
        assert end(await turn(stand.backend(), text)).metadata["ok"]
    assert (owner.process is first_child) is (message == "ERROR")
    trace = stand.trace()
    methods = Counter(r["method"] for r in trace)
    assert methods["spawn"] == methods["authenticate"] == (1 if message == "ERROR" else 2)
    assert methods["session/prompt"] == 4
    assert [r["text"] for r in trace if r["method"] == "prompt_start"] == [message, *followups]


@pytest.mark.asyncio
async def test_cancellation_is_session_scoped_and_daemon_reused(stand):
    a, b = stand.backend(), stand.backend()
    await a.send(owner_message("BLOCK"))
    await wait_prompt(stand)
    queued = asyncio.create_task(turn(b, "next"))
    assert await a.interrupt() is True
    assert not end([e async for e in a.events()]).metadata["ok"]
    assert end(await queued).metadata["ok"]
    assert sum(r["method"] == "spawn" for r in stand.trace()) == 1
    assert sum(r["method"] == "session/cancel" for r in stand.trace()) == 1


@pytest.mark.asyncio
async def test_cancel_queued_turn_does_not_cancel_other_session(stand, monkeypatch):
    monkeypatch.setenv("ANTIGRAVITY_MAX_CONCURRENT_TURNS", "1")
    a, b = stand.backend(), stand.backend()
    await a.send(owner_message("BLOCK"))
    await wait_prompt(stand)
    await b.send(owner_message("queued"))
    await asyncio.sleep(0.01)
    await b.interrupt()
    assert not end([e async for e in b.events()]).metadata["ok"]
    assert a.is_alive and not any(r["method"] == "session/cancel" for r in stand.trace())
    await a.interrupt()
    assert sum(r["method"] == "session/prompt" for r in stand.trace()) == 1


@pytest.mark.asyncio
async def test_timeout_with_cancel_ack_keeps_profile_and_releases_slot(stand):
    b = stand.backend()
    await b.connect()
    b._owner.prompt_idle_timeout = 0.12
    assert not end(await turn(b, "BLOCK")).metadata["ok"]
    assert not b._owner.uncertain_sessions
    assert end(await turn(b, "new prompt")).metadata["ok"]
    methods = Counter(row["method"] for row in stand.trace())
    assert methods["spawn"] == 1 and methods["session/cancel"] == 1 and methods["session/prompt"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("hard_limit, ok", [(1.2, True), (.33, False)])
async def test_watchdog_renews_from_session_activity_but_respects_absolute_cap(stand, hard_limit, ok):
    b = stand.backend()
    await b.connect()
    b._owner.prompt_idle_timeout = .22
    b._owner.prompt_max_timeout = hard_limit
    result = end(await turn(b, "WATCHDOG_ACTIVE"))
    assert result.metadata["ok"] is ok
    assert sum(row["method"] == "session/cancel" for row in stand.trace()) == (0 if ok else 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("refused", [False, True])
async def test_explicit_turn_recovers_uncertain_session_without_replay(stand, monkeypatch, refused):
    if refused:
        monkeypatch.setenv("AGY_MOCK_MODE", "resume-refusal")
    monkeypatch.setenv("ANTIGRAVITY_MAX_CONCURRENT_TURNS", "1")
    b = stand.backend()
    await b.connect()
    b._owner.prompt_idle_timeout = .12
    b._owner.prompt_cancel_timeout = .1
    assert not end(await turn(b, "IGNORE_CANCEL")).metadata["ok"]
    old_id, old_pid = b.session_id, b._owner.process.pid
    assert old_id in b._owner.uncertain_sessions
    assert end(await turn(b, "new explicit follow-up")).metadata["ok"]
    methods = Counter(row["method"] for row in stand.trace())
    assert old_pid != b._owner.process.pid
    assert (b.session_id != old_id) is refused
    assert methods["session/prompt"] == 2 and methods["session/resume"] == 1
    assert methods["session/new"] == (2 if refused else 1)
    assert not b._owner._quarantined_slots


@pytest.mark.asyncio
async def test_uncertain_session_uses_new_id_while_sibling_is_active(stand):
    recovering, sibling = stand.backend(), stand.backend()
    await recovering.connect()
    recovering._owner.prompt_idle_timeout = .13
    recovering._owner.prompt_cancel_timeout = .10
    assert not end(await turn(recovering, "IGNORE_CANCEL")).metadata["ok"]
    old_id = recovering.session_id
    recovering._owner.prompt_idle_timeout = 2
    await sibling.send(owner_message("BLOCK"))
    await wait_prompt(stand, 2)
    assert end(await turn(recovering, "new explicit follow-up")).metadata["ok"]
    assert recovering.session_id != old_id
    assert sibling.is_alive and sibling.session_id in recovering._owner.listeners
    assert sum(row["method"] == "spawn" for row in stand.trace()) == 1
    await sibling.interrupt()


@pytest.mark.asyncio
async def test_unacknowledged_cancel_quarantines_only_affected_session(stand, monkeypatch):
    monkeypatch.setenv("ANTIGRAVITY_MAX_CONCURRENT_TURNS", "2")
    b = stand.backend()
    await b.send(owner_message("IGNORE_CANCEL"))
    await wait_prompt(stand)
    assert await b.interrupt()
    events = [event async for event in b.events()]
    assert not end(events).metadata["ok"] and end(events).metadata["stop_reason"] == "interrupt"
    owner = b._owner
    assert b.session_id in owner.uncertain_sessions
    assert b.session_id in owner._quarantined_slots
    assert b.session_id not in owner.listeners
    assert b.is_alive
    assert end(await turn(stand.backend(), "healthy sibling")).metadata["ok"]
    assert b.session_id in owner.uncertain_sessions
    methods = Counter(r["method"] for r in stand.trace())
    assert methods["spawn"] == methods["authenticate"] == methods["session/cancel"] == 1
    assert [r["text"] for r in stand.trace() if r["method"] == "prompt_start"] == [
        "IGNORE_CANCEL", "healthy sibling",
    ]


@pytest.mark.asyncio
async def test_passive_status_and_quota_never_probe_or_verify_egress(stand, monkeypatch):
    from app.routes import system
    monkeypatch.setattr(system, "_antigravity_usage_cache", {"data": None, "ts": 0.0})
    for _ in range(20):
        r = await agy.antigravity_readiness(RuntimeReadinessContext("antigravity/gemini-4-carbon-medium"))
        assert not r.catalog_ready
        assert await agy.fetch_antigravity_usage() == dict.fromkeys(agy.QUOTA_KEYS)
        await system._refresh_antigravity_usage(force_refresh=True)
        await system.current_quota_observation(required_provider="antigravity_gemini", max_age=0)
    assert not stand.trace()
    stand.egress.assert_not_awaited()
    assert system._antigravity_usage_cache["ts"] == 0.0


@pytest.mark.asyncio
async def test_cached_observation_does_not_become_fresh_by_polling(stand, monkeypatch):
    from app.routes import system
    cache = {"data": {"gemini-weekly": {"utilization": 42}}, "ts": 12.0}
    monkeypatch.setattr(system, "_antigravity_usage_cache", cache)
    for _ in range(4):
        observation = await system.current_quota_observation(required_provider="antigravity_gemini", max_age=0)
        assert observation["observed_at_by_provider"]["antigravity_gemini"] == 12.0
        assert await agy.fetch_antigravity_usage() == cache["data"]
    assert cache["ts"] == 12.0 and not stand.trace()
    stand.egress.assert_not_awaited()


@pytest.mark.asyncio
async def test_readiness_uses_only_catalog_from_explicit_session(stand):
    b = stand.backend()
    await turn(b, "catalog")
    before = len(stand.trace())
    stand.egress.reset_mock()
    for _ in range(10):
        r = await agy.antigravity_readiness(RuntimeReadinessContext("antigravity/gemini-4-carbon-medium"))
        assert r.credentials_ready and r.catalog_ready
    assert len(stand.trace()) == before
    stand.egress.assert_not_awaited()


@pytest.mark.asyncio
async def test_disabled_and_egress_guards_preserved(stand, monkeypatch):
    from app import models
    monkeypatch.setattr(models, "is_provider_disabled", lambda _: True)
    r = await agy.antigravity_readiness(RuntimeReadinessContext("antigravity/gemini-4-carbon-medium"))
    assert not r.credentials_ready
    stand.egress.side_effect = RuntimeError("synthetic guard refusal")
    assert not end(await turn(stand.backend(), "blocked")).metadata["ok"]
    assert not stand.trace()


@pytest.mark.asyncio
async def test_credit_settings_fail_closed_without_rewriting(stand):
    settings = stand.home / ".gemini/config/config.json"
    settings.write_text('{"userSettings":{"useAiCredits":true}}')
    before = settings.read_bytes()
    assert not end(await turn(stand.backend(), "blocked")).metadata["ok"]
    assert settings.read_bytes() == before and not stand.trace()


@pytest.mark.asyncio
async def test_cross_process_profile_lock_refuses_second_owner(stand):
    # Distinct owner simulates a second app; flock applies across FDs/processes.
    first = stand.backend()
    await turn(first, "first")
    other = acp.AcpProfile(stand.home.resolve())
    with pytest.raises(acp.AcpError):
        await other.start()
    assert sum(r["method"] == "spawn" for r in stand.trace()) == 1
    assert first.is_alive


@pytest.mark.asyncio
@pytest.mark.parametrize("origin,subtype", [("background_task", "cron"), ("background_task", "timer"),
    ("system", "dreaming"), ("system", "turn_limit_continue"), ("agent", "direct_message"), ("unknown", "")])
async def test_automated_inputs_denied_at_session_and_backend(stand, origin, subtype):
    from app.session import AgentSession
    provenance = MessageProvenance(origin, ("automation",), subtype)
    s = AgentSession(id="synthetic", name="offline", scope=str(stand.home), cwd=str(stand.home),
                     model="antigravity/gemini-4-carbon-medium")
    with pytest.raises(ValueError, match="interactive_only"):
        await s.send("automated", provenance=provenance)
    with pytest.raises(ValueError, match="interactive_only"):
        await stand.backend().send(InjectedMessage("automated", provenance, "fake-event"))
    assert not stand.trace()


@pytest.mark.asyncio
async def test_plain_backend_calls_cannot_bypass_user_provenance(stand):
    with pytest.raises(ValueError, match="interactive_only"):
        await stand.backend().send("unattributed automatic compact/retry")
    acp.ensure_interactive_input("hub-gpt-6.1-sol", MessageProvenance("agent", ("native",)))
    assert not stand.trace()


@pytest.mark.asyncio
async def test_recurring_timer_keeps_mailbox_durable_without_loading_consumer(stand):
    from app import db, mailbox, timers
    from app.session_state import AgentStatus
    db.init_db()
    session = SimpleNamespace(id="offline", model="antigravity/gemini-4-carbon-medium", status=AgentStatus.IDLE)
    manager = SimpleNamespace(get_by_name=lambda *args: session, ensure_loaded_by_id=AsyncMock())
    # An existing schedule from before the Luna-only creation policy.
    with db._conn() as c:
        c.execute("""INSERT INTO timers (id,recipient,scope,body,kind,interval_seconds,
                     next_due_at,created_at,updated_at)
                     VALUES ('legacy','offline','/scope','alarm','schedule',60,1,0,0)""")
    assert await timers.tick_timers(manager, now=2) == 1
    assert len(mailbox.pending("offline", "/scope")) == 1
    manager.ensure_loaded_by_id.assert_not_awaited()
    assert not stand.trace()


def test_harness_enforces_external_network_and_real_executable_denial():
    import subprocess
    import sys

    if socket.if_nameindex() != [(1, "lo")]:
        # A normal merge-gate host cannot run the network probes. Prove that
        # the real offline launcher rejects this environment before pytest.
        result = subprocess.run(
            [sys.executable, "-I", str(ROOT / "scripts/run_antigravity_offline.py"), "--collect-only"],
            env={"ORCHESTRA_ACP_OFFLINE": "1", "HOME": str(ROOT)},
            capture_output=True, text=True, timeout=5,
        )
        assert result.returncode == 1
        assert "AssertionError: namespace must contain only loopback" in result.stderr
        assert not result.stdout
        return

    assert socket.if_nameindex() == [(1, "lo")]
    with socket.socket() as s, pytest.raises(PermissionError, match="external network denied"):
        s.connect(("192.0.2.1", 9))
    with pytest.raises(PermissionError, match="external DNS denied"):
        socket.getaddrinfo("example.invalid", 443)
    with pytest.raises(PermissionError, match="only fake_agy"):
        subprocess.run(["/bin/true"], check=True)
    import pwd
    with pytest.raises(PermissionError, match="production repository"):
        (Path(pwd.getpwuid(os.getuid()).pw_dir) / "orchestra/data/never-read").read_text()


@pytest.mark.asyncio
async def test_loopback_http_and_real_orchestra_sse_smoke(stand, monkeypatch):
    """Production usage and chat SSE routers, separate SQLite, no main lifespan."""
    from fastapi import FastAPI
    import uvicorn
    from app import db
    from app.routes import sessions, system
    from app.session import AgentSession
    from app.session_state import AgentStatus
    db.init_db()
    s = AgentSession(id="offline-http", name="offline-http", scope=str(stand.home), cwd=str(stand.home),
                     model="antigravity/gemini-4-carbon-medium", backend_type="antigravity", is_orchestrator=True)
    s._persist()
    async def send_owner(session_id, message, *, provenance, **kwargs):
        assert session_id == s.id
        await s.send(message, provenance=provenance)
        await s._listen_task
    monkeypatch.setattr(sessions, "manager", SimpleNamespace(
        get_session_id=lambda *a: s.id, get=lambda _: s,
        ensure_loaded=AsyncMock(return_value=s), send=send_owner))
    monkeypatch.setattr("app.auth.validate_session", lambda cookie: cookie == "offline-operator")
    monkeypatch.setattr(system, "is_provider_disabled", lambda p: p != "antigravity")
    monkeypatch.setattr(system, "_antigravity_usage_cache", {"data": None, "ts": 0.0})
    backend = stand.backend()
    async def ensure_stand_backend(**kwargs):
        s._backend = backend
        return backend
    monkeypatch.setattr(s, "_ensure_backend", ensure_stand_backend)
    monkeypatch.setattr(s, "_start_checklist_reminder", lambda: None)
    @asynccontextmanager
    async def lifespan(app):
        yield
        await backend.disconnect()
        await acp.shutdown_profiles()
    app = FastAPI(lifespan=lifespan)
    app.include_router(system.router)
    app.include_router(sessions.router)
    # The actual operator send route and AgentSession dispatch are exercised below;
    # only production bootstrap/lifespan and auth credentials are replaced.
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=18889, log_level="critical"))
    running = asyncio.create_task(server.serve())
    try:
        async with asyncio.timeout(3):
            while not server.started:
                if running.done():
                    await running
                await asyncio.sleep(0.01)
        frames = []
        async with httpx.AsyncClient(base_url="http://127.0.0.1:18889", timeout=5, trust_env=False,
                cookies={"session":"offline-operator"}) as client:
            for _ in range(5):
                assert (await client.get("/api/usage")).status_code == 200
                assert (await client.get("/api/usage/readiness", params={"model": s.model})).status_code == 200
            assert not stand.trace()
            stand.egress.assert_not_awaited()
            client.cookies.clear()
            denied = await client.post("/api/sessions/offline-http/send",
                json={"message":"unattributed automation", "scope":s.scope})
            assert denied.status_code == 403 and not stand.trace()
            client.cookies.set("session", "offline-operator")
            async with client.stream("GET", "/api/sessions/offline-http/stream", params={"scope": s.scope}) as response:
                assert response.status_code == 200
                submitted = asyncio.create_task(client.post("/api/sessions/offline-http/send",
                    json={"message":"http-sse", "scope":s.scope}))
                async for line in response.aiter_lines():
                    if line.startswith("data: "):
                        frame = json.loads(line[6:])
                        frames.append(frame)
                        # AgentSession publishes chat text/status, not raw backend turn_end.
                        if "http-sse" in frame.get("content", ""):
                            break
                assert (await submitted).status_code == 200
            assert (await client.post("/api/sessions/offline-http/send",
                json={"message":"second-http-turn", "scope":s.scope})).status_code == 200
            assert s.status == AgentStatus.IDLE
            before = len(stand.trace())
            for _ in range(5):
                assert (await client.get("/api/usage")).status_code == 200
            assert len(stand.trace()) == before
        assert any("http-sse" in f.get("content", "") for f in frames)
        assert Counter(r["method"] for r in stand.trace())["spawn"] == 1
        (stand.evidence / "http-sse-smoke.json").write_text(json.dumps({
            "url": "http://127.0.0.1:18889", "database": str(db.DB_PATH),
            "imported_app": str(__import__("app").__path__[0]),
            "passive_http_polls": 15, "spawn_before_prompt": 0,
            "methods": dict(Counter(r["method"] for r in stand.trace())),
            "sse_frames": frames, "telegram": "not started", "cron": "not started",
            "main_lifespan": "deliberately replaced by mock-only stand lifespan",
        }, indent=2))
    finally:
        server.should_exit = True
        await asyncio.wait_for(running, 3)
    assert backend._owner.process.returncode is not None


@pytest.mark.asyncio
async def test_config_options_catalog_and_same_session_model_switch(stand, monkeypatch):
    monkeypatch.setenv("AGY_MOCK_MODE", "config-options")
    a = stand.backend(model="gemini-4-argon-medium")
    assert end(await turn(a, "argon")).metadata["ok"]
    b = stand.backend(resume=a.session_id)
    assert end(await turn(b, "carbon")).metadata["ok"]
    methods = Counter(r["method"] for r in stand.trace())
    assert methods["session/set_config_option"] == 2
    assert methods["session/set_model"] == 0
    assert methods["session/new"] == methods["spawn"] == 1


@pytest.mark.asyncio
async def test_absent_model_fails_without_substitution(stand):
    assert not end(await turn(stand.backend(model="gemini-not-advertised"), "no fallback")).metadata["ok"]
    assert not any(r["method"] == "session/prompt" for r in stand.trace())


@pytest.mark.asyncio
async def test_shutdown_during_prompt_settles_events_and_releases_profile(stand):
    b = stand.backend()
    await b.send(owner_message("BLOCK"))
    await wait_prompt(stand)
    pid = b._owner.process.pid
    await acp.shutdown_profiles()
    events = [e async for e in b.events()]
    assert not end(events).metadata["ok"]
    assert b._owner._lock_fd is None
    assert not acp.cached_profile(stand.home)
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


@pytest.mark.asyncio
async def test_settings_and_credential_status_do_not_read_oauth_snapshot(stand, monkeypatch):
    from app import antigravity_auth
    monkeypatch.setattr(antigravity_auth, "read_auth_snapshot", lambda *a: pytest.fail("token snapshot read"))
    monkeypatch.setattr(antigravity_auth, "sync_antigravity_home", lambda *a: pytest.fail("token copy attempted"))
    b = stand.backend()
    assert end(await turn(b, "no application credential reads")).metadata["ok"]
    assert not list(stand.home.rglob("*token*"))


@pytest.mark.asyncio
async def test_canonical_profile_aliases_share_owner(stand, monkeypatch, tmp_path):
    from app import db
    alias = tmp_path / "same-profile"
    alias.symlink_to(stand.home, target_is_directory=True)
    monkeypatch.setattr(db, "get_profile", lambda name: {"config_dir": str(alias)})
    assert agy.canonical_profile("alias") == stand.home.resolve()
    assert acp.get_profile(alias) is acp.get_profile(stand.home)


@pytest.mark.asyncio
@pytest.mark.parametrize("message,ok", [("RECOVERED", True), ("PARTIAL_ERROR", False), ("PARTIAL_CANCEL", False)])
async def test_terminal_result_controls_success_after_partial_output(stand, message, ok):
    events = await turn(stand.backend(), message)
    assert any(e.type == "text" and e.content.startswith("partial-output") for e in events)
    assert end(events).metadata["ok"] is ok
    if message == "RECOVERED":
        assert any(e.type == "tool_result" and e.metadata["status"] == "failed" for e in events)
    assert sum(e.type == "turn_end" for e in events) == 1
    assert sum(r["method"] == "session/prompt" for r in stand.trace()) == 1


@pytest.mark.asyncio
async def test_cumulative_cost_delta_survives_backend_recreation(stand):
    b = stand.backend()
    first = end(await turn(b, "COST"))
    assert first.metadata["cost_usd"] == pytest.approx(0.01)
    assert first.metadata["cost_unaccounted"] is False
    resumed = stand.backend(resume=b.session_id)
    second = end(await turn(resumed, "COST"))
    assert second.metadata["cost_usd"] == pytest.approx(0.01)
    assert resumed._owner.cost_totals[b.session_id] == pytest.approx(0.02)
    # ACP's context usage is NOT billed aggregate input/output token counts.
    assert second.usage.aggregate.accuracy == "unknown"
    assert second.usage.aggregate.derived()["prompt_total"] is None


@pytest.mark.asyncio
async def test_failed_turn_cost_is_recorded_without_success_or_replay(stand):
    b = stand.backend()
    event = end(await turn(b, "COST_ERROR"))
    assert event.metadata["ok"] is False
    assert event.metadata["cost_usd"] == pytest.approx(0.01)
    assert b._owner.cost_totals[b.session_id] == pytest.approx(0.01)
    assert b.is_alive and not b._owner.failure
    assert sum(r["method"] == "session/prompt" for r in stand.trace()) == 1
    # The next explicit turn must account only for its own increment.
    followup = end(await turn(b, "COST"))
    assert followup.metadata["ok"] and followup.metadata["cost_usd"] == pytest.approx(0.01)
    assert b._owner.cost_totals[b.session_id] == pytest.approx(0.02)
    assert [r["text"] for r in stand.trace() if r["method"] == "prompt_start"] == ["COST_ERROR", "COST"]


@pytest.mark.asyncio
async def test_resumed_unknown_cost_baseline_never_double_counts_history(stand):
    b = stand.backend(resume="existing-cost-history")
    first = end(await turn(b, "COST"))
    assert first.metadata["cost_unaccounted"] is True
    second = end(await turn(b, "COST"))
    assert second.metadata["cost_usd"] == pytest.approx(0.01)


@pytest.mark.asyncio
async def test_credits_are_never_converted_to_usd(stand):
    event = end(await turn(stand.backend(), "COST_CREDITS"))
    assert event.metadata["cost_unaccounted"] is True
    assert event.metadata["cost_usd"] == 0


@pytest.mark.asyncio
async def test_invalid_context_is_unknown_without_breaking_terminal_success(stand):
    from app.usage_contract import UnknownContext
    event = end(await turn(stand.backend(), "INVALID_CONTEXT"))
    assert event.metadata["ok"] is True
    assert isinstance(event.usage.current, UnknownContext)


@pytest.mark.asyncio
@pytest.mark.parametrize("refusal", ["RPC_AUTH", "BAN_ROOT"])
async def test_auth_refusal_never_reauthenticates_and_only_ban_latches(stand, monkeypatch, tmp_path, refusal):
    from app import db, provider_safety

    db.init_db()
    monkeypatch.setattr(provider_safety, "_tripped_incidents_mem", set())
    state = tmp_path / "disabled.json"
    monkeypatch.setenv("ORCHESTRA_DISABLED_PROVIDERS_FILE", str(state))
    monkeypatch.setenv("ORCHESTRA_DISABLED_PROVIDERS", "")
    b = stand.backend()
    assert end(await turn(b, "before auth loss")).metadata["ok"]
    assert not end(await turn(b, refusal)).metadata["ok"]
    banned = refusal == "BAN_ROOT"
    assert b._owner._permanent_failure is banned
    assert state.exists() is banned
    if banned:
        assert "antigravity" in json.loads(state.read_text())["disabled_providers"]
    assert end(await turn(b, "new explicit input")).metadata["ok"] is not banned
    readiness = await agy.antigravity_readiness(RuntimeReadinessContext("antigravity/gemini-4-carbon-medium"))
    assert readiness.credentials_ready is not banned
    assert readiness.catalog_ready is not banned
    trace = stand.trace()
    methods = Counter(r["method"] for r in trace)
    assert methods["spawn"] == methods["authenticate"] == 1
    expected = ["before auth loss", refusal] + ([] if banned else ["new explicit input"])
    assert methods["session/prompt"] == len(expected)
    assert [r["text"] for r in trace if r["method"] == "prompt_start"] == expected


@pytest.mark.asyncio
async def test_owner_session_submission_delivers_trusted_backend_provenance(stand, monkeypatch):
    from app.session import AgentSession
    from app.session_state import AgentStatus
    b = stand.backend()
    s = AgentSession(id="owner-path", name="owner-path", scope=str(stand.home), cwd=str(stand.home),
        model="antigravity/gemini-4-carbon-medium", backend_type="antigravity", is_orchestrator=True)
    monkeypatch.setattr(s, "_ensure_backend", AsyncMock(return_value=b))
    monkeypatch.setattr(s, "_persist", lambda: None)
    monkeypatch.setattr(s, "_log", lambda *a, **kw: None)
    monkeypatch.setattr(s, "_start_checklist_reminder", lambda: None)
    events = []
    async def listen():
        events.extend([e async for e in b.events()])
        s.status = AgentStatus.IDLE
    monkeypatch.setattr(s, "_turn_event_loop", listen)
    await s.send("owner through AgentSession", provenance=USER)
    await s._listen_task
    assert end(events).metadata["ok"]
    assert sum(r["method"] == "session/prompt" for r in stand.trace()) == 1


@pytest.mark.asyncio
async def test_other_session_updates_cannot_extend_idle_watchdog(stand):
    b = stand.backend()
    await b.connect()
    b._owner.prompt_idle_timeout = .18
    b._owner.prompt_max_timeout = 1.5
    assert not end(await turn(b, "WATCHDOG_OTHER_SESSION")).metadata["ok"]
    assert sum(row["method"] == "session/cancel" for row in stand.trace()) == 1
    assert not b._owner.uncertain_sessions

def active_mcp_grant(backend):
    registration = backend._owner.orchestra_mcp_registrations.get(backend.session_id)
    return bool(registration and acp.orchestra_mcp_turn_active(*registration))


@pytest.mark.asyncio
@pytest.mark.parametrize("configured,count", [(None, 4), ("5", 5), ("1", 1)])
async def test_managed_profile_capacity_and_active_mcp_grants(stand, monkeypatch, configured, count):
    from app import db

    db.init_db()
    if configured is None:
        monkeypatch.delenv("ANTIGRAVITY_MAX_CONCURRENT_TURNS", raising=False)
    else:
        monkeypatch.setenv("ANTIGRAVITY_MAX_CONCURRENT_TURNS", configured)
    managed = [stand.backend() for _ in range(max(count, 2))]
    for i, backend in enumerate(managed):
        backend.app_session_id = f"managed-{i}"
        await backend.send(owner_message("BLOCK"))
    await wait_prompt(stand, count)
    assert max(r["active_count"] for r in stand.trace() if r["method"] == "prompt_start") == count
    assert all(active_mcp_grant(b) for b in managed[:count])
    assert not acp.orchestra_mcp_turn_active("inactive", "unknown")
    assert all(not active_mcp_grant(b) for b in managed[count:])

    if configured == "1":
        await managed[0].interrupt()
        await wait_prompt(stand, 2)
        assert not active_mcp_grant(managed[0])
        assert active_mcp_grant(managed[1])
    for backend in managed:
        await backend.interrupt()
        assert not active_mcp_grant(backend)
    if configured == "1":
        order = [r["method"] for r in stand.trace() if r["method"] in {"prompt_start", "prompt_end"}]
        assert order == ["prompt_start", "prompt_end"] * 2
    assert sum(r["method"] == "spawn" for r in stand.trace()) == 1


@pytest.mark.asyncio
async def test_managed_timeout_revokes_only_its_mcp_grant(stand, monkeypatch):
    from fastapi import FastAPI

    from app import db
    from app.main import AuthMiddleware
    from app.mcp_proof import ACP_MCP_TOKEN_ENV, ACP_MCP_TOKEN_HEADER, issue_mcp_proof
    from app.routes.system import antigravity_mcp_turn

    db.init_db()
    monkeypatch.setattr(db, "get_session", lambda _: {"model": "antigravity/test"})
    app = FastAPI()
    app.add_middleware(AuthMiddleware)
    app.add_api_route("/api/antigravity/mcp-turn", antigravity_mcp_turn)

    @app.get("/api/test-guarded")
    async def guarded():
        return {"ok": True}

    def registrations():
        return [r["params"]["mcpServers"][0] for r in stand.trace() if r["method"] == "session/new"]

    def instance_token(server):
        return next(e["value"] for e in server["env"] if e["name"] == ACP_MCP_TOKEN_ENV)

    async def check(client, backend, instance, status):
        headers = {
            "Authorization": "Bearer " + os.environ["INTERNAL_TOKEN"],
            "x-orchestra-session-id": backend.app_session_id,
            "x-orchestra-mcp-proof": issue_mcp_proof(backend.app_session_id),
            ACP_MCP_TOKEN_HEADER: instance,
        }
        for path in ("/api/antigravity/mcp-turn", "/api/test-guarded"):
            response = await client.get(path, headers=headers)
            assert response.status_code == status, (path, response.text)

    first, sibling = stand.backend(), stand.backend()
    first.app_session_id, sibling.app_session_id = "timed-out-app", "healthy-app"
    await first.connect()
    owner = first._owner
    owner.prompt_idle_timeout, owner.prompt_cancel_timeout = .3, .04
    await first.send(owner_message("IGNORE_CANCEL"))
    await wait_prompt(stand)
    owner.prompt_idle_timeout = 4
    await sibling.send(owner_message("BLOCK"))
    await wait_prompt(stand, 2)
    pid = owner.process.pid
    assert not end([event async for event in first.events()]).metadata["ok"]
    assert first.session_id in owner.uncertain_sessions
    assert not active_mcp_grant(first)
    assert active_mcp_grant(sibling)
    assert not owner.failure and owner.process.pid == pid and not sibling._task.done()

    old_native = first.session_id
    original_server, sibling_server = registrations()
    old_token = instance_token(original_server)
    await first.send(owner_message("BLOCK"))
    await wait_prompt(stand, 3)
    new_server = registrations()[-1]
    new_token = instance_token(new_server)
    assert first.session_id != old_native and owner.process.pid == pid
    assert old_native in owner.uncertain_sessions
    assert new_server["name"] != original_server["name"] and new_token != old_token
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        await check(client, first, new_token, 200)
        await check(client, sibling, instance_token(sibling_server), 200)
        await check(client, first, old_token, 403)
        await check(client, first, "", 403)

    await first.interrupt()
    assert owner.process.pid == pid and active_mcp_grant(sibling)
    await sibling.interrupt()
    assert end(await turn(sibling, "sibling still healthy")).metadata["ok"]


@pytest.mark.asyncio
async def test_prompt_pacing_is_per_profile_and_cancel_bypasses_it(stand, monkeypatch):
    monkeypatch.setenv("ANTIGRAVITY_PROMPT_START_INTERVAL", "0.12")
    first, second = stand.backend(), stand.backend()
    starts = []
    original = acp.AcpProfile._write

    async def stamp(owner, frame, **kwargs):
        if frame.get("method") == "session/prompt":
            on_started = kwargs["on_started"]

            def started():
                starts.append(owner.loop.time())
                on_started()

            kwargs["on_started"] = started
        return await original(owner, frame, **kwargs)

    monkeypatch.setattr(acp.AcpProfile, "_write", stamp)
    await first.send(owner_message("BLOCK"))
    await wait_prompt(stand)
    await second.send(owner_message("second"))
    await first.interrupt()
    assert end([event async for event in second.events()]).metadata["ok"]
    assert len(starts) == 2 and starts[1] - starts[0] >= .12
    order = [r["method"] for r in stand.trace() if r["method"] in {"session/prompt", "session/cancel"}]
    assert order == ["session/prompt", "session/cancel", "session/prompt"]


@pytest.mark.asyncio
async def test_cooldown_during_prompt_pacing_refuses_before_write(stand, monkeypatch):
    from app import provider_safety

    first, queued = stand.backend(), stand.backend()
    monkeypatch.setenv("ANTIGRAVITY_PROMPT_START_INTERVAL", "0.30")
    await first.send(owner_message("BLOCK"))
    await wait_prompt(stand)
    owner = first._owner
    async with owner._prompt_start_lock:
        await queued.send(owner_message("no provider write in cooldown"))
        async with asyncio.timeout(3):
            while queued.session_id not in owner.listeners:
                await asyncio.sleep(.01)
        monkeypatch.setattr(provider_safety, "get_antigravity_cooldown", lambda: {
            "message": "Antigravity synthetic cooldown", "until": 123.0,
        })
    events = [event async for event in queued.events()]
    assert end(events).metadata["stop_reason"] == "antigravity_cooldown"
    assert sum(r["method"] == "session/prompt" for r in stand.trace()) == 1
    assert not owner.failure
    await first.interrupt()


@pytest.mark.asyncio
async def test_acp_reasoning_delta_and_wall_duration_without_provider_timing(stand):
    backend = stand.backend()
    for total, reasoning in [(19, 19), (21, 2), (21, 0), (3, 3), (-1, 6)]:
        meta = end(await turn(backend, f"WAVE38_USAGE_{total}")).metadata
        assert meta["ok"] is True
        assert meta["reasoning_tokens"] == reasoning
        assert meta["turn_duration_ms"] > 0
        assert meta["duration_basis"] == "turn"
        assert meta.get("api_duration_ms") is None


@pytest.mark.asyncio
async def test_acp_interrupt_before_prompt_writes_positive_wall_duration(stand):
    backend = stand.backend()
    await backend.send(owner_message("cancel before scheduling the prompt"))
    backend._task.cancel()
    await asyncio.gather(backend._task, return_exceptions=True)
    meta = end([event async for event in backend.events()]).metadata
    assert meta["ok"] is False
    assert meta["stop_reason"] == "interrupt"
    assert meta["turn_duration_ms"] > 0
    assert meta["duration_basis"] == "turn"


@pytest.mark.asyncio
async def test_acp_acknowledged_cancel_accounts_reported_reasoning_once(stand):
    backend = stand.backend()
    await backend.send(owner_message("WAVE38_CANCEL"))
    await wait_prompt(stand)
    assert await backend.interrupt()
    interrupted = end([event async for event in backend.events()]).metadata
    assert interrupted["stop_reason"] == "interrupt"
    assert interrupted["reasoning_tokens"] == 11
    assert interrupted["turn_duration_ms"] > 0
    assert interrupted["duration_basis"] == "turn"

    next_turn = end(await turn(backend, "WAVE38_USAGE_19")).metadata
    assert next_turn["reasoning_tokens"] == 8


@pytest.mark.asyncio
async def test_acp_reasoning_reset_does_not_repeat_primary_tokens_or_cost(stand):
    backend = stand.backend()
    first = end(await turn(backend, "WAVE38_USAGE_21")).metadata
    assert (first["input_tokens"], first["output_tokens"], first["reasoning_tokens"]) == (100, 20, 21)
    assert first["cost_usd"] > 0
    second = end(await turn(backend, "WAVE38_USAGE_3")).metadata
    assert (second["input_tokens"], second["output_tokens"], second["reasoning_tokens"]) == (0, 0, 3)
    assert second["cache_read"] == 0
    assert second["cost_usd"] == 0 and not second["cost_unaccounted"]


@pytest.mark.asyncio
async def test_direct_mcp_registration_survives_native_process_restart(stand, monkeypatch):
    from app import acp_mux, db
    from app.mcp_proof import ACP_MCP_TOKEN_ENV

    db.init_db()
    monkeypatch.setenv("ORCHESTRA_EXTERNAL_ACP_MUX", "0")
    first = stand.backend()
    first.app_session_id = "persistent-app"
    assert end(await turn(first, "first")).metadata["ok"]
    sid = first.session_id
    attached = stand.backend(resume=sid)
    attached.app_session_id = first.app_session_id
    assert end(await turn(attached, "reattach")).metadata["ok"]
    assert [row["method"] for row in stand.trace() if row["method"] in {"session/new", "session/resume"}] == ["session/new"]

    await acp.shutdown_profiles()
    restarted = stand.backend(resume=sid)
    restarted.app_session_id = first.app_session_id
    assert end(await turn(restarted, "restart")).metadata["ok"]
    created, resumed = [row for row in stand.trace() if row["method"] in {"session/new", "session/resume"}]
    assert created["pid"] != resumed["pid"]
    assert resumed["params"]["sessionId"] == sid
    assert created["params"]["mcpServers"] == resumed["params"]["mcpServers"]
    token = next(item["value"] for item in created["params"]["mcpServers"][0]["env"]
                 if item["name"] == ACP_MCP_TOKEN_ENV)
    assert len(token) == 64
    # The mux and direct paths both load the native credential from its binding.
    assert acp_mux.acp_mcp_credential(restarted._owner, sid, first.app_session_id).token == token


@pytest.mark.asyncio
@pytest.mark.parametrize("role,resume", [("worker", None), ("orchestrator", "existing-session")])
async def test_native_schedule_excluded_before_auto_approval(stand, monkeypatch, role, resume):
    monkeypatch.setenv("ANTIGRAVITY_AUTO_APPROVE", "1")
    backend = stand.backend(role=role, resume=resume)
    assert end(await turn(backend, "check tools")).metadata["ok"]
    method = "session/resume" if resume else "session/new"
    params = next(row["params"] for row in stand.trace() if row["method"] == method)
    assert params["_meta"]["antigravity"]["disabledTools"] == ["schedule"]
    assert params["mcpServers"]


async def _catalog_peer(stand, monkeypatch, publish_on, *, fresh=False):
    from app import db
    from app.native_requests import bind_session

    db.init_db()
    monkeypatch.setenv("ORCHESTRA_EXTERNAL_ACP_MUX", "0")
    backend = stand.backend(resume=None if fresh else "existing-session")
    backend.app_session_id = "managed-app"
    await backend.connect()
    owner = backend._owner
    if not fresh:
        bind_session(owner, backend.session_id, backend.app_session_id)
    await owner.start()
    owner._native_mcp_catalog = True
    owner.mcp_ready_timeout = 0
    write = owner._write
    mounts = []

    async def publish_at_resume(message, **kwargs):
        if message["method"] in {"session/new", "session/resume"}:
            server, = message["params"]["mcpServers"]
            mounts.append(server)
            if len(mounts) != publish_on:
                # The normal fake binary always publishes. ACK a missed preload here.
                kwargs["on_started"]()
                owner._pending[message["id"]].set_result({
                    "sessionId": backend.session_id or "fresh-session",
                    "models": {"currentModelId": backend.model, "availableModels": [{"modelId": backend.model}]},
                })
                return
        await write(message, **kwargs)

    monkeypatch.setattr(owner, "_write", publish_at_resume)
    return backend, mounts


@pytest.mark.asyncio
@pytest.mark.parametrize("publish_on", [3, None])
async def test_mcp_startup_registration_before_dispatch(stand, monkeypatch, publish_on, caplog):
    monkeypatch.setattr(agy, "MCP_STARTUP_BACKOFF", (0, 0, 0), raising=False)
    backend, mounts = await _catalog_peer(stand, monkeypatch, publish_on)
    before, settled = AsyncMock(), AsyncMock()
    await backend.send(owner_message("one"), before_submit=before)
    backend.on_submission_settled(settled)
    events = [event async for event in backend.events()]
    resumes = publish_on or 4
    success = bool(publish_on)
    assert len(mounts) == resumes
    assert all(server == mounts[0] for server in mounts)
    assert all(entry["name"] != "ORCHESTRA_ACP_REFRESH" for entry in mounts[0]["env"])
    assert sum(row["method"] == "session/prompt" for row in stand.trace()) == int(success)
    assert before.await_count == int(success)
    settled.assert_awaited_once_with(success)
    assert sum(event.type == "error" for event in events) == int(not success)
    assert sum(event.type == "turn_end" for event in events) == 1
    assert end(events).metadata["ok"] is success
    logs = [r.message for r in caplog.records if "had_witness=" in r.message]
    assert len(logs) == resumes - int(success)
    for count, line in enumerate(logs, 1):
        assert f"attempt={count} " in line and "wait_s=" in line and "had_witness=False" in line
        assert f"sid_hash={acp._sid_hash(backend.session_id)}" in line
        assert backend.session_id not in line and str(stand.home) not in line


@pytest.mark.asyncio
async def test_mcp_startup_fresh_session_keeps_instructions(stand, monkeypatch):
    monkeypatch.setattr(agy, "MCP_STARTUP_BACKOFF", (0, 0, 0), raising=False)
    backend, mounts = await _catalog_peer(stand, monkeypatch, 2, fresh=True)
    assert end(await turn(backend, "one")).metadata["ok"]
    assert len(mounts) == 2
    prompt, = [row for row in stand.trace() if row["method"] == "prompt_start"]
    assert "synthetic role" in prompt["role"]


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", ["interrupt", "cancel", "detach"])
async def test_mcp_startup_cancel_backoff(stand, monkeypatch, cancel):
    monkeypatch.setattr(agy, "MCP_STARTUP_BACKOFF", (30, 30, 30), raising=False)
    backend, mounts = await _catalog_peer(stand, monkeypatch, None)
    finished = asyncio.Event()
    run_attempt = backend._run_attempt

    async def observe(*args, **kwargs):
        result = await run_attempt(*args, **kwargs)
        finished.set()
        return result

    monkeypatch.setattr(backend, "_run_attempt", observe)
    before, settled = AsyncMock(), AsyncMock()
    await backend.send(owner_message("one"), before_submit=before)
    backend.on_submission_settled(settled)
    await asyncio.wait_for(finished.wait(), 3)
    owner = backend._owner
    assert not owner.session_lock(backend.session_id).locked()
    assert not owner.listeners and not owner.permission_handlers
    assert not owner.active_orchestra_mcp_sessions and not owner.active_turn_count
    assert not backend._submission.done()
    if cancel == "detach":
        assert not await backend.detach()  # No running step to reattach.
        assert backend._task.done()
    elif cancel == "cancel":
        backend._task.cancel()
    else:
        assert await backend.interrupt()
    await asyncio.wait_for(backend._task, 1)
    events = [event async for event in backend.events()]
    assert [event.type for event in events] == ["turn_end"]
    assert end(events).metadata["stop_reason"] == "interrupt"
    assert len(mounts) == 1 and not any(r["method"] == "session/prompt" for r in stand.trace())
    before.assert_not_awaited()
    settled.assert_awaited_once_with(False)
