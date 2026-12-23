"""Keep isolated Claude admission bound to the session across lazy startup."""

import asyncio
import os
import socket
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from claude_agent_sdk import ClaudeSDKClient, ResultMessage

from app import db, provider_safety
from app.events import MessageProvenance
from app.manager import SessionManager
from app.provider_safety import ProviderDisabledError
from app.session import AgentSession
from app.session_state import AgentStatus
from tests.test_claude_isolated_profiles import OTHER, OTHER_OPUS, PROFILE, PROFILE_OPUS, iso  # noqa: F401


NATIVE_ID = "00000000-0000-4000-8000-000000000042"
PROXY_URL = "http://127.0.0.1:18082"
MESSAGE = "Synthetic session lifecycle check."
OWNER = MessageProvenance(origin="user", senders=("owner",))
REPO = Path(__file__).resolve().parents[1]


@pytest.fixture
def session_env(iso, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", iso.root / "state" / "sessions.db")
    monkeypatch.setenv("ORCHESTRA_PROVIDER_ACCOUNTS_FILE", str(iso.root / "accounts.json"))
    monkeypatch.setenv("ORCHESTRA_PROJECT_CATALOG", str(iso.root / "projects.yaml"))
    monkeypatch.setenv("ORCHESTRA_PROJECT_CATALOG_ROOT", str(iso.root))
    monkeypatch.setenv("ORCHESTRA_ENFORCE_PROVIDER_EGRESS", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    db.init_db()

    scope = str(iso.root / "project")
    cwd = iso.root / "cwd"
    subprocess.run(["git", "init", "-q", "-b", "main", str(cwd)], check=True)

    def configure(scopes=(scope,), surface="dashboard", *, second_profile=False):
        options = dict(allowed_scopes=list(scopes), proxy_url=PROXY_URL,
                       allow_agents=surface != "dashboard", allow_dashboard=surface != "agents")
        profiles = {PROFILE: iso.cfg(**options)}
        if second_profile:
            profiles[OTHER] = iso.cfg(OTHER, **{**options, "allow_agents": True, "allow_dashboard": False})
        assert not iso.write(profiles)["errors"]

    def unexpected_io(*args, **kwargs):
        pytest.fail("unexpected real network connection or async subprocess")

    monkeypatch.setattr(socket.socket, "connect", unexpected_io)
    monkeypatch.setattr(socket.socket, "connect_ex", unexpected_io)
    monkeypatch.setattr(socket, "getaddrinfo", unexpected_io)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", unexpected_io)
    tcp_probe = AsyncMock()
    proxy_probe = AsyncMock(return_value={
        "ip": "9.9.9.9", "country": "NL", "asn": 215294,
        "org": "Synthetic Broadband", "hosting": False, "source": "synthetic",
    })
    monkeypatch.setattr(provider_safety, "_probe_tcp_port", tcp_probe)
    monkeypatch.setattr(provider_safety, "_probe_proxy_egress_identity", proxy_probe)

    launches = []
    messages = []
    results = asyncio.Queue()

    async def connect(client):
        launches.append(client.options)

    async def query(client, prompt):
        messages.append(prompt)
        results.put_nowait(ResultMessage(
            subtype="success", duration_ms=1, duration_api_ms=1, is_error=False,
            num_turns=1, session_id=client.options.resume or NATIVE_ID, stop_reason="end_turn",
            uuid=f"result-{len(messages)}",
        ))

    async def receive_messages(client):
        # The SDK normally leaves the Claude message stream open between turns.
        while True:
            yield await results.get()

    monkeypatch.setattr(ClaudeSDKClient, "connect", connect)
    monkeypatch.setattr(ClaudeSDKClient, "query", query)
    monkeypatch.setattr(ClaudeSDKClient, "receive_messages", receive_messages)
    return SimpleNamespace(
        root=iso.root, cwd=cwd, scope=scope, destination=str(iso.root / "destination"),
        foreign=str(iso.root / "foreign"), configure=configure, launches=launches,
        messages=messages, tcp_probe=tcp_probe, proxy_probe=proxy_probe,
    )


@pytest.fixture
def worktree(session_env):
    repo = session_env.root / "repo"
    worktree_path = session_env.root / "wt"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    subprocess.run([
        "git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
        "commit", "-q", "--allow-empty", "-m", "Synthetic fixture",
    ], check=True)
    subprocess.run([
        "git", "-C", str(repo), "worktree", "add", "-q", "--detach", str(worktree_path),
    ], check=True)
    return str(worktree_path)


def save_idle(env, *, scope=None, surface=None, worktree_path=None, orchestrator=False):
    session = AgentSession(
        id="stored-session", name="stored", scope=scope or env.scope, cwd=str(env.cwd), model=PROFILE,
        worktree_path=worktree_path, session_id=NATIVE_ID, system_prompt="Synthetic instructions.",
        claude_profile_surface=surface, role="orchestrator" if orchestrator else "worker",
        is_orchestrator=orchestrator,
    )
    db.save_session(session._to_db_dict())
    assert db.get_session(session.id)["status"] == "idle"
    return session.id, session.name


async def send_and_finish(session):
    prior_turns = session.total_turns
    outcome = await session.send(MESSAGE, provenance=OWNER)
    assert outcome is not None and outcome[0] == "turn"
    assert await asyncio.wait_for(session.wait_for_turn_completion(), timeout=10)
    assert session.status == AgentStatus.IDLE
    assert session.total_turns == prior_turns + 1
    await session._drain_persist()


def assert_admission(session, scope, surface):
    backend = session._backend
    assert backend._profile_scope == scope
    assert backend._profile_surface == surface
    return backend


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", ["dashboard", "agents"])
async def test_fresh_session_sends_and_reconnects(session_env, surface):
    env = session_env
    env.configure(surface=surface)
    manager = SessionManager()
    session = await manager.create_session(
        "fresh", env.scope, str(env.cwd), PROFILE, pipeline="default",
        claude_profile_surface=surface if surface == "agents" else None,
    )
    try:
        assert await manager.ensure_loaded(session.name, env.scope) is session
        assert session._backend is None
        await send_and_finish(session)
        backend = assert_admission(session, env.scope, surface)
        assert db.get_session(session.id)["claude_profile_surface"] == surface
        assert env.launches[0].resume is None
        assert env.launches[0].cwd == str(env.cwd)
        assert len(env.messages) == 1 and MESSAGE in env.messages[0]

        await backend.reconnect()
        assert assert_admission(session, env.scope, surface) is backend
        assert len(env.launches) == 2 and env.launches[1].resume == NATIVE_ID
        await send_and_finish(session)
        assert len(env.messages) == 2

        env.configure(scopes=(env.foreign,), surface=surface)
        env.tcp_probe.reset_mock()
        with pytest.raises(ProviderDisabledError, match="not allowed in scope") as denial:
            await backend.reconnect()
        assert repr(env.scope) in str(denial.value)
        env.tcp_probe.assert_not_awaited()
        assert len(env.launches) == 2
    finally:
        await session.stop()
        await session._drain_persist()


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", ["dashboard", "agents", None], ids=["dashboard", "agents", "legacy"])
async def test_persisted_idle_session_resumes_with_stored_scope(session_env, worktree, surface):
    env = session_env
    env.configure(surface=surface)
    session_id, name = save_idle(env, surface=surface, worktree_path=worktree)
    if surface is None:
        with db._conn() as conn:
            conn.execute("ALTER TABLE session_model_reasons DROP COLUMN claude_profile_surface")
        db.init_db()
    manager = SessionManager()
    assert manager.sessions == {}
    session = await manager.ensure_loaded(name, env.scope)
    try:
        assert (session.scope, session.cwd, session.worktree_path) == (env.scope, str(env.cwd), worktree)
        assert session._backend is None and not env.launches
        await send_and_finish(session)
        assert_admission(session, env.scope, surface)
        assert env.launches[0].resume == NATIVE_ID
        assert env.launches[0].cwd == str(env.cwd)
        assert len(env.messages) == 1 and MESSAGE in env.messages[0]
        assert db.get_session(session_id)["claude_profile_surface"] == surface
        env.proxy_probe.assert_awaited_once_with(PROXY_URL)
    finally:
        await session.stop()
        await session._drain_persist()


@pytest.mark.asyncio
async def test_foreign_persisted_scope_is_denied_even_with_allowed_cwd_and_worktree(session_env, worktree):
    env = session_env
    env.configure(scopes=(env.scope, str(env.cwd), worktree))
    _, name = save_idle(env, scope=env.foreign, surface="dashboard", worktree_path=worktree)
    session = await SessionManager().ensure_loaded(name, env.foreign)
    try:
        with pytest.raises(ProviderDisabledError, match="not allowed in scope") as denial:
            await session.send(MESSAGE, provenance=OWNER)
        assert repr(env.foreign) in str(denial.value)
        assert session.status == AgentStatus.IDLE
        env.tcp_probe.assert_not_awaited()
        assert not env.launches and not env.messages
    finally:
        await session.stop()
        await session._drain_persist()


@pytest.mark.asyncio
async def test_legacy_restricted_surface_requires_reselection_before_send(session_env, worktree):
    env = session_env
    env.configure()
    session_id, name = save_idle(env, worktree_path=worktree)
    session = await SessionManager().ensure_loaded(name, env.scope)
    try:
        with pytest.raises(ProviderDisabledError, match="Admission surface unknown"):
            await session.send(MESSAGE, provenance=OWNER)
        env.tcp_probe.assert_not_awaited()
        assert not env.launches and not env.messages

        selected = await session.change_model(
            PROFILE_OPUS, authorized_scope=env.scope, claude_profile_surface="dashboard",
        )
        assert selected["ok"] and not selected["changed"]
        await send_and_finish(session)
        assert_admission(session, env.scope, "dashboard")
        assert db.get_session(session_id)["claude_profile_surface"] == "dashboard"
        assert env.launches[0].resume == NATIVE_ID
    finally:
        await session.stop()
        await session._drain_persist()


@pytest.mark.asyncio
async def test_scope_and_model_change_rebuild_backend_with_current_admission(session_env):
    env = session_env
    env.configure(scopes=(env.scope, env.destination), second_profile=True)
    destination_cwd = env.root / "new-cwd"
    subprocess.run(["git", "init", "-q", "-b", "main", str(destination_cwd)], check=True)
    session_id, name = save_idle(env, surface="dashboard", orchestrator=True)
    manager = SessionManager()
    session = await manager.ensure_loaded(name, env.scope)
    try:
        await send_and_finish(session)
        original = assert_admission(session, env.scope, "dashboard")

        denied = await manager.change_orchestrator_scope(name, env.scope, env.foreign, str(destination_cwd))
        assert "not allowed in scope" in denied["error"] and repr(env.foreign) in denied["error"]
        assert session._backend is original and db.get_session(session_id)["scope"] == env.scope
        assert len(env.launches) == 1

        moved = await manager.change_orchestrator_scope(name, env.scope, env.destination, str(destination_cwd))
        assert moved["ok"] and session._backend is None
        assert await manager.ensure_loaded(name, env.destination) is session
        await send_and_finish(session)
        moved_backend = assert_admission(session, env.destination, "dashboard")
        assert moved_backend is not original
        assert env.launches[1].cwd == str(destination_cwd)
        assert env.launches[1].resume == NATIVE_ID

        stale = await session.change_model(
            OTHER_OPUS, authorized_scope=env.scope, claude_profile_surface="agents",
        )
        assert not stale["ok"] and session._backend is moved_backend
        denied_model = await session.change_model(
            OTHER_OPUS, authorized_scope=env.destination, claude_profile_surface="dashboard",
        )
        assert not denied_model["ok"] and "not allowed on the dashboard" in denied_model["error"]
        assert session._backend is moved_backend
        assert len(env.launches) == 2

        changed = await session.change_model(
            OTHER_OPUS, authorized_scope=env.destination, claude_profile_surface="agents",
        )
        assert changed["ok"] and changed["changed"] and session._backend is None
        await send_and_finish(session)
        assert_admission(session, env.destination, "agents")
        row = db.get_session(session_id)
        assert (row["scope"], row["cwd"], row["model"], row["claude_profile_surface"]) == (
            env.destination, str(destination_cwd), OTHER_OPUS, "agents",
        )
        assert len(env.launches) == 3 and env.launches[2].resume is None
    finally:
        await session.stop()
        await session._drain_persist()


def test_web_import_pins_claude_backend_before_first_session(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    script = """
import os
import sys
from pathlib import Path

repo = Path(sys.argv[1])
sys.path.insert(0, str(repo))

def block_external_io(event, args):
    if event == "subprocess.Popen" and args[1][:2] == ["file", "-b"]:
        # croniter asks platform.architecture() to inspect the Python executable.
        if Path(args[1][2]).resolve() == Path(sys.executable).resolve():
            return
    if event in {"socket.connect", "socket.bind", "socket.getaddrinfo", "subprocess.Popen", "os.system"}:
        raise AssertionError(f"External I/O during web import: {event}")
    if event == "open" and isinstance(args[0], (str, bytes)) and os.path.basename(os.fsdecode(args[0])) == ".env":
        raise AssertionError("Web import read dotenv")
    if event == "sqlite3.connect" and Path(args[0]) != Path(os.environ["ORCHESTRA_DB_PATH"]):
        raise AssertionError("Web import opened a database outside the fixture")

sys.addaudithook(block_external_io)
assert "app.backend_claude" not in sys.modules
import app.main
assert Path(app.main.__file__).resolve() == repo / "app" / "main.py"
assert "app.backend_claude" in sys.modules, "web import left Claude backend lazy"
"""
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-c", script, str(REPO)],
        cwd=REPO,
        env={
            "HOME": str(home), "TMPDIR": str(tmp_path), "PATH": os.defpath,
            "ORCHESTRA_DB_PATH": str(tmp_path / "web.db"),
            "ORCHESTRA_CLAUDE_PROFILES_FILE": str(tmp_path / "profiles.json"),
            "ORCHESTRA_PROVIDER_ACCOUNTS_FILE": str(tmp_path / "accounts.json"),
            "ORCHESTRA_DISABLED_PROVIDERS_FILE": str(tmp_path / "disabled.json"),
            "T3_VPS_ROOT": str(tmp_path / "t3"),
        },
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
