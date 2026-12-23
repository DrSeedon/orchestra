import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from app import claude_profiles, db, mcp_proof, models, provider_accounts
from app.manager import SessionManager
from app.routes import sessions
from app.session import AgentSession


OPUS = "claude-opus-5-6[1m]"
SONNET = "claude-sonnet-5-6[1m]"
PROFILE = "sample-profile"
OTHER = "alternate-profile"
PROFILE_OPUS = f"{PROFILE}/{OPUS}"
PROFILE_SONNET = f"{PROFILE}/{SONNET}"


@pytest.fixture
def transition_env(tmp_path, monkeypatch):
    source, destination = tmp_path / "source", tmp_path / "destination"
    source.mkdir()
    destination.mkdir()
    profile_file = tmp_path / "profiles.json"
    accounts_file = tmp_path / "accounts.json"
    catalog = tmp_path / "projects.yaml"
    catalog.write_text("projects: []\n")
    manager = SessionManager()
    api = FastAPI()
    api.include_router(sessions.router)

    def profile(profile_id, **options):
        return {
            "display_name": profile_id,
            "config_dir": str(tmp_path / profile_id),
            "models": [{"underlying": OPUS}, {"underlying": SONNET}],
            **options,
        }

    def configure(scopes=(source,), *, agents=True, dashboard=True, disabled=False, pins=None):
        profile_file.write_text(json.dumps({"profiles": {
            PROFILE: profile(
                PROFILE, allowed_scopes=list(map(str, scopes)), allow_agents=agents,
                allow_dashboard=dashboard, disabled=disabled,
            ),
            OTHER: profile(OTHER),
        }}))
        accounts_file.write_text(json.dumps({"scope_policies": pins or {}}))
        claude_profiles.reset_claude_profiles_cache_for_tests()
        provider_accounts.reset_provider_accounts_cache_for_tests()
        models.reload_claude_profile_models()
        assert PROFILE_OPUS in models.MODELS

    def add_session(model=PROFILE_OPUS, *, role="worker", name="target", scope=source):
        session = AgentSession(
            id=f"{name}-id", name=name, role=role, model=model, cwd=str(scope),
            scope=str(scope), session_id="current-thread",
        )
        session.loaded = True
        manager.sessions[session.id] = session
        db.save_session(session._to_db_dict())
        return session

    async def post(path, body, headers=None):
        transport = httpx.ASGITransport(app=api)
        async with httpx.AsyncClient(transport=transport, base_url="http://test.invalid") as client:
            return await client.post(path, json=body, headers=headers)

    with monkeypatch.context() as context:
        context.setattr(db, "DB_PATH", tmp_path / "state.db")
        context.setattr(sessions, "manager", manager)
        context.setenv("INTERNAL_TOKEN", "synthetic-mcp-test")
        context.setenv("ORCHESTRA_PROJECT_CATALOG", str(catalog))
        context.setenv("ORCHESTRA_PROJECT_CATALOG_ROOT", str(tmp_path))
        context.setenv("ORCHESTRA_CLAUDE_PROFILES_FILE", str(profile_file))
        context.setenv("ORCHESTRA_PROVIDER_ACCOUNTS_FILE", str(accounts_file))
        context.setenv("ORCHESTRA_DISABLED_PROVIDERS_FILE", str(tmp_path / "disabled.json"))
        db.init_db()
        configure()
        caller = add_session(OPUS, role="orchestrator", name="caller")
        headers = {
            "x-orchestra-session-id": caller.id,
            mcp_proof.PROOF_HEADER: mcp_proof.issue_mcp_proof(caller.id),
        }
        # The persisted caller identity is sufficient for proof verification.
        manager.sessions.pop(caller.id)
        yield SimpleNamespace(
            add_session=add_session, configure=configure, post=post, headers=headers,
            source=source, destination=destination, manager=manager,
        )
    claude_profiles.reset_claude_profiles_cache_for_tests()
    provider_accounts.reset_provider_accounts_cache_for_tests()
    models.reload_claude_profile_models()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("current", "historical", "rule", "caller", "status", "error"),
    [
        (PROFILE_OPUS, PROFILE_SONNET, None, "dashboard", 200, ""),
        (PROFILE_OPUS, PROFILE_SONNET, None, "agents", 200, ""),
        (OPUS, SONNET, None, "dashboard", 200, ""),
        (OPUS, None, None, "dashboard", 200, ""),
        (PROFILE_OPUS, OPUS, None, "dashboard", 403, "same Claude profile owner"),
        (OPUS, PROFILE_OPUS, None, "dashboard", 403, "same Claude profile owner"),
        (PROFILE_OPUS, f"{OTHER}/{SONNET}", None, "dashboard", 403, "same Claude profile owner"),
        (PROFILE_OPUS, None, None, "dashboard", 403, "same Claude profile owner"),
        (PROFILE_OPUS, PROFILE_SONNET, "disabled", "dashboard", 403, "is disabled"),
        (PROFILE_OPUS, PROFILE_SONNET, "agents", "agents", 403, "not allowed for agents"),
        (PROFILE_OPUS, PROFILE_SONNET, "scope", "dashboard", 403, "not allowed in scope"),
        (OPUS, SONNET, "pin", "dashboard", 403, "scope_pinned"),
    ],
)
async def test_rollback_admission(transition_env, monkeypatch, current, historical, rule, caller, status, error):
    env = transition_env
    env.configure(
        scopes=(env.destination,) if rule == "scope" else (env.source,),
        agents=rule != "agents", disabled=rule == "disabled",
        pins={str(env.source): {"deny_personal": True}} if rule == "pin" else None,
    )
    session = env.add_session(current)
    session.session_id_history = [{"session_id": "previous-thread"}]
    if historical is not None:
        session.session_id_history[0].update(runtime="claude", model=historical)
    disconnect = AsyncMock()
    monkeypatch.setattr(session, "_disconnect_backend", disconnect)
    response = await env.post(
        "/api/sessions/target/rollback-session", {"scope": str(env.source)},
        env.headers if caller == "agents" else None,
    )

    assert response.status_code == status
    if status == 200:
        disconnect.assert_awaited_once()
        await session._drain_persist()
        row = db.get_session(session.id)
        assert row["session_id"] == "previous-thread"
        assert row["model"] == (historical or current)
        if current == PROFILE_OPUS:
            assert session.claude_profile_surface == caller
    else:
        assert error in response.json()["error"]
        disconnect.assert_not_awaited()
        assert session.session_id == db.get_session(session.id)["session_id"] == "current-thread"
        assert session.model == db.get_session(session.id)["model"] == current


@pytest.mark.asyncio
@pytest.mark.parametrize("valid_proof", [True, False], ids=["other-scope", "unverified"])
async def test_rollback_requires_authorized_scope_before_lookup(transition_env, monkeypatch, valid_proof):
    env = transition_env
    ensure_loaded = AsyncMock()
    monkeypatch.setattr(env.manager, "ensure_loaded", ensure_loaded)
    headers = dict(env.headers)
    if not valid_proof:
        headers.pop(mcp_proof.PROOF_HEADER)

    response = await env.post(
        "/api/sessions/target/rollback-session",
        {"scope": str(env.destination if valid_proof else env.source)}, headers,
    )

    assert response.status_code == 403
    assert response.json()["code"] == "cross_scope_forbidden"
    ensure_loaded.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("caller", "via", "agents", "dashboard", "allowed"),
    [
        ("agents", "dashboard", True, False, True),
        ("agents", "dashboard", False, True, False),
        ("dashboard", "mcp", False, True, True),
        ("dashboard", "mcp", True, False, False),
    ],
)
async def test_change_model_selects_verified_surface(transition_env, caller, via, agents, dashboard, allowed):
    env = transition_env
    env.configure(agents=agents, dashboard=dashboard)
    session = env.add_session()
    backend = SimpleNamespace(_profile_surface=None)
    session._backend = backend
    response = await env.post(
        "/api/sessions/target/change-model",
        {"scope": str(env.source), "model": PROFILE_OPUS, "via": via},
        env.headers if caller == "agents" else None,
    )

    if allowed:
        assert response.status_code == 200
        assert response.json()["changed"] is False
        assert session.claude_profile_surface == backend._profile_surface == caller
        await session._drain_persist()
    else:
        assert response.status_code == 409
        assert getattr(session, "claude_profile_surface", None) is None
        assert backend._profile_surface is None


@pytest.mark.asyncio
async def test_profile_model_change_rechecks_scope_under_lifecycle_lock(transition_env, monkeypatch):
    env = transition_env
    session = env.add_session()
    loaded = asyncio.Event()

    async def ensure_loaded(*_args):
        loaded.set()
        return session

    monkeypatch.setattr(env.manager, "ensure_loaded", ensure_loaded)
    async with session._lifecycle_lock:
        request = asyncio.create_task(env.post(
            "/api/sessions/target/change-model",
            {"scope": str(env.source), "model": PROFILE_SONNET}, env.headers,
        ))
        await loaded.wait()
        session.scope = str(env.destination)
    response = await request

    assert response.status_code == 409
    assert "scope changed" in response.json()["error"]
    assert session.model == PROFILE_OPUS


@pytest.mark.asyncio
@pytest.mark.parametrize("retarget_failed", [False, True])
async def test_profile_model_change_updates_connected_backend_on_success(transition_env, retarget_failed):
    env = transition_env
    session = env.add_session()
    session.claude_profile_surface = "dashboard"
    backend = SimpleNamespace(
        _profile_surface="dashboard", session_id=session.session_id,
        retarget_model=AsyncMock(side_effect=RuntimeError("test retarget refused") if retarget_failed else None),
    )
    session._backend = backend

    response = await env.post(
        "/api/sessions/target/change-model",
        {"scope": str(env.source), "model": PROFILE_SONNET}, env.headers,
    )

    backend.retarget_model.assert_awaited_once_with(PROFILE_SONNET)
    if retarget_failed:
        assert response.status_code == 409
        assert session.claude_profile_surface == backend._profile_surface == "dashboard"
        assert session.model == db.get_session(session.id)["model"] == PROFILE_OPUS
    else:
        assert response.status_code == 200
        assert session.claude_profile_surface == backend._profile_surface == "agents"
        await session._drain_persist()
        assert session.model == db.get_session(session.id)["model"] == PROFILE_SONNET


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "pin", "dest_allowed", "surface", "agents", "allowed"),
    [
        (PROFILE_OPUS, False, False, "dashboard", True, False),
        (PROFILE_OPUS, False, True, "dashboard", False, True),
        (PROFILE_OPUS, False, True, None, False, False),
        (PROFILE_OPUS, False, True, None, True, True),
        (OPUS, True, True, None, True, False),
        (OPUS, False, True, None, True, True),
    ],
)
async def test_scope_move_checks_destination_before_changes(
    transition_env, monkeypatch, model, pin, dest_allowed, surface, agents, allowed,
):
    env = transition_env
    env.configure(
        scopes=(env.source, env.destination) if dest_allowed else (env.source,),
        agents=agents, pins={str(env.destination): {"deny_personal": True}} if pin else None,
    )
    session = env.add_session(model, role="orchestrator")
    session.claude_profile_surface = surface
    disconnect = AsyncMock()
    monkeypatch.setattr(session, "_disconnect_backend", disconnect)
    result = await env.manager.change_orchestrator_scope(
        session.name, str(env.source), str(env.destination), str(env.destination),
    )

    if allowed:
        assert result["ok"] is True
        disconnect.assert_awaited_once()
    else:
        assert "error" in result
        disconnect.assert_not_awaited()
    expected = str(env.destination if allowed else env.source)
    row = db.get_session(session.id)
    assert session.scope == session.cwd == row["scope"] == row["cwd"] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(("caller", "parent_name"), [("dashboard", "selected-parent"), ("agents", "")])
async def test_profile_creation_passes_trusted_surface(transition_env, monkeypatch, caller, parent_name):
    from app.routes import system

    env = transition_env
    monkeypatch.setattr(system, "_is_safe_path", lambda path: path == str(env.source))
    # Capture the server-derived creation fields before allocating a backend.
    create = AsyncMock(side_effect=ValueError("test allocation stopped"))
    monkeypatch.setattr(env.manager, "create_session", create)
    response = await env.post("/api/sessions", {
        "name": "new-session", "model": PROFILE_OPUS, "cwd": str(env.source),
        "scope": str(env.source), "parent_name": parent_name,
    }, env.headers if caller == "agents" else None)

    assert response.status_code == 409
    assert response.json()["error"] == "test allocation stopped"
    assert create.await_args.kwargs["claude_profile_surface"] == caller
    assert create.await_args.kwargs["scope"] == str(env.source)
