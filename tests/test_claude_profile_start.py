"""Isolated Claude SDK launch options and admission across reconnects."""

import json
from unittest.mock import AsyncMock

import pytest
from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport

from app import db
from app.backend_claude import ClaudeBackend
from app.manager import SessionManager
from app.provider_safety import ProviderDisabledError
from app.session import AgentSession
from tests.test_claude_isolated_profiles import ORG_ID, PERSONAL, PROFILE, PROFILE_OPUS, iso  # noqa: F401


@pytest.fixture(autouse=True)
def isolated_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "sessions.db")


@pytest.mark.asyncio
@pytest.mark.parametrize("runner", [False, True])
@pytest.mark.parametrize("inherit,validation", [(True, False), (False, False), (False, True)])
async def test_isolated_sdk_explicitly_excludes_settings(iso, monkeypatch, runner, inherit, validation):
    iso.write({PROFILE: iso.cfg()})
    monkeypatch.setattr(ClaudeBackend, "_use_runner", lambda self: runner)
    backend = ClaudeBackend(
        model=PROFILE, cwd=str(iso.root), system_prompt="test instructions",
        inherit_claude_md=inherit, validation_profile=validation,
        mcp_servers={"example": {"command": "example"}},
    )
    try:
        # Files can appear even after profile validation. Never delegate loading
        # of these settings to the CLI.
        backend._refresh_profile_spec()
        for path in (iso.config_dir() / "settings.json", iso.root / ".claude" / "settings.json",
                     iso.root / ".claude" / "settings.local.json"):
            path.parent.mkdir(exist_ok=True)
            path.write_text(json.dumps({"env": {"HTTPS_PROXY": "unused", "ANTHROPIC_API_KEY": "unused"}}))
        backend._client = backend._make_client()
        options = backend._client.options
        argv = SubprocessCLITransport(prompt=None, options=options)._build_command()
        assert [arg for arg in argv if arg.startswith("--setting-sources")] == ["--setting-sources="]
        assert options.env["HTTPS_PROXY"] == iso.cfg()["proxy_url"]
        assert not options.env.get("ANTHROPIC_API_KEY")
        assert options.permission_mode == "default"
        assert backend._append_prompt_path.read_text() == "test instructions"
        if validation:
            monkeypatch.setattr(backend, "_verify_pinned_versions", AsyncMock(return_value={}))
            assert (await backend.verify_handoff_validation_surface())["ok"]
            assert options.strict_mcp_config and not options.hooks
            assert (await options.can_use_tool("Bash", {}, None)).behavior == "deny"
        else:
            assert backend._normal_options_tool_material() == backend._expected_normal_tool_material()
            assert "PreToolUse" in options.hooks and options.skills is None
            assert options.mcp_servers and "Workflow" in options.disallowed_tools
    finally:
        backend._remove_append_prompt()
        backend._remove_mcp_config()


@pytest.mark.parametrize("inherit,expected", [(True, ["user", "project", "local"]), (False, ["local"])])
def test_nonisolated_settings_unchanged(iso, inherit, expected):
    backend = ClaudeBackend(model=PERSONAL, cwd=str(iso.root), inherit_claude_md=inherit)
    try:
        assert backend._make_client().options.setting_sources == expected
    finally:
        backend._remove_append_prompt()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["connect", "reconnect"])
@pytest.mark.parametrize("surface,revoked", [
    ("agents", {"allow_agents": False}),
    ("dashboard", {"allow_dashboard": False}),
    ("agents", {"allowed_scopes": ["different"]}),
    ("dashboard", {"disabled": True}),
    ("agents", {"expected_org_id": ORG_ID}),
])
async def test_resume_rechecks_before_egress(iso, monkeypatch, operation, surface, revoked):
    iso.write({PROFILE: iso.cfg()})
    backend = ClaudeBackend(model=PROFILE, cwd=str(iso.root), resume_session_id="saved",
                            profile_scope="project", profile_surface=surface)
    backend._refresh_profile_spec()
    iso.write({PROFILE: iso.cfg(**revoked)})
    egress = AsyncMock()
    launch = AsyncMock()
    monkeypatch.setattr(backend, "_verify_egress", egress)
    monkeypatch.setattr(backend, "_launch_client", launch)
    with pytest.raises(ProviderDisabledError):
        await getattr(backend, operation)()
    egress.assert_not_awaited()
    launch.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("change,reason", [
    ({"allow_agents": False}, "not allowed for agents"),
    ({"proxy_url": "http://127.0.0.1:18081"}, "changed during startup"),
])
async def test_recheck_while_waiting_for_startup_prevents_launch(iso, monkeypatch, change, reason):
    iso.write({PROFILE: iso.cfg()})
    backend = ClaudeBackend(model=PROFILE, cwd=str(iso.root), profile_surface="agents")

    async def revoke():
        iso.write({PROFILE: iso.cfg(**change)})

    monkeypatch.setattr(backend, "_verify_egress", revoke)
    monkeypatch.setattr(backend, "_make_client", lambda: pytest.fail("unexpected launch"))
    with pytest.raises(ProviderDisabledError, match=reason):
        await backend.connect()


@pytest.mark.parametrize("surface", [None, "invalid"])
def test_unknown_surface_needs_reauthorization_only_if_restricted(iso, surface):
    iso.write({PROFILE: iso.cfg()})
    backend = ClaudeBackend(model=PROFILE, cwd=str(iso.root), profile_surface=surface)
    backend._refresh_profile_spec()
    iso.write({PROFILE: iso.cfg(allow_agents=False)})
    with pytest.raises(ProviderDisabledError, match="reselect"):
        backend._refresh_profile_spec()


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", ["agents", "dashboard"])
async def test_admitted_surface_survives_parent_assignment_and_reload(iso, monkeypatch, surface):
    db.init_db()
    scope = str(iso.root / "project")
    iso.write({PROFILE: iso.cfg(allowed_scopes=[scope], allow_agents=surface == "agents",
                                allow_dashboard=surface == "dashboard")})
    manager = SessionManager()
    monkeypatch.setattr(AgentSession, "start", AsyncMock())
    monkeypatch.setattr(SessionManager, "assemble_prompt", lambda *a, **kw: ("test", ""))
    monkeypatch.setattr(manager, "_find_orchestrator_name", lambda scope: "assigned")
    session = await manager.create_session(
        "worker", scope, str(iso.root), PROFILE, pipeline="default", profile="personal",
        claude_profile_surface=surface if surface == "agents" else None,
    )
    assert session.parent_name == "assigned"
    row = db.get_session(session.id)
    assert row["claude_profile_surface"] == surface
    assert SessionManager._hydrate_row(row).claude_profile_surface == surface
    restored = await SessionManager()._load_from_db(row)
    backend = restored._make_backend()
    backend._refresh_profile_spec()
    assert backend._profile_scope == scope and backend._profile_surface == surface
    iso.write({PROFILE: iso.cfg(allowed_scopes=[str(iso.root)])})
    with pytest.raises(ProviderDisabledError, match="not allowed in scope"):
        backend._refresh_profile_spec()


def test_surface_migration_preserves_reason_and_binds_both_to_model(iso):
    db.init_db()
    session = AgentSession(id="saved", name="saved", scope="project", cwd=str(iso.root),
                           model=PROFILE_OPUS, model_reason="example")
    db.save_session(session._to_db_dict())
    with db._conn() as conn:
        conn.execute("ALTER TABLE session_model_reasons DROP COLUMN claude_profile_surface")
    db.init_db()
    db.init_db()
    row = db.get_session(session.id)
    assert row["model_reason"] == "example" and row["claude_profile_surface"] is None
    session.claude_profile_surface = "agents"
    db.save_session(session._to_db_dict())
    assert db.get_session_by_name(session.name, session.scope)["claude_profile_surface"] == "agents"
    with db._conn() as conn:
        conn.execute("UPDATE sessions SET model=? WHERE id=?", (PERSONAL, session.id))
    row = db.get_session(session.id)
    assert row["model_reason"] == "" and row["claude_profile_surface"] is None
