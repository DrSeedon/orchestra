"""Offline coverage of effective Claude SDK options for Hub Opus sessions."""

import pytest

from app import db
from app.backend_claude import ClaudeBackend
from app.backend_hub import HubBackend
from app.manager import SessionManager
from app.session import AgentSession


@pytest.fixture(autouse=True)
def _stable_worker_quota():
    """Use the real quota gate in idle sessions with synthetic Hub pool data."""
    db.init_db()


@pytest.fixture
def claude_relay(tmp_path, monkeypatch):
    root = tmp_path / "relay"
    monkeypatch.setenv("ORCHESTRA_STUDIO_PATH_TOKENS", tmp_path.name)
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "claude")
    monkeypatch.setenv("T3_VPS_ROOT", str(root))
    monkeypatch.setenv("ORCHESTRA_CAPTURE_THINKING", "0")
    return root


@pytest.mark.asyncio
@pytest.mark.parametrize("override, expected", [(None, "high"), ("xhigh", "xhigh"), ("max", "max")])
async def test_hub_opus56_effort_reaches_claude_options(tmp_path, claude_relay, override, expected):
    session = await SessionManager().create_session(
        name="orchestrator", scope=str(tmp_path), cwd=str(tmp_path),
        model="hubopus", role="orchestrator", pipeline="default", effort_override=override,
    )
    assert session.model == "hub-claude-opus-5-6"
    assert session.backend_type == "claude"

    restored = SessionManager().get_by_name(session.name, session.scope)
    assert restored.effort == expected
    assert restored.effort_pinned is (override is not None)
    assert not await restored._apply_manifest_effort()

    backend = restored._make_backend()
    assert isinstance(backend, ClaudeBackend)
    options = backend._make_client().options
    assert options.model == "claude-opus-5-6"
    assert options.effort == expected
    assert options.thinking == ({"type": "adaptive"} if override else None)
    assert options.env["CLAUDE_CONFIG_DIR"] == str(claude_relay / "claude-home")


def test_hub_opus56_cannot_fall_back_to_local_claude_or_t3(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "codex")
    model = "hub-claude-opus-5-6"
    with pytest.raises(ValueError, match="requires.*direct Claude relay"):
        ClaudeBackend(model, str(tmp_path))
    with pytest.raises(ValueError, match="requires.*direct Claude relay"):
        HubBackend(model, str(tmp_path))


@pytest.mark.asyncio
@pytest.mark.parametrize("studio", [False, True])
async def test_legacy_relay_opus55_retains_saved_max(tmp_path, claude_relay, studio, monkeypatch):
    if not studio:
        monkeypatch.delenv("ORCHESTRA_STUDIO_PATH_TOKENS")
    session = AgentSession(
        id="persisted", name="worker", scope=str(tmp_path), cwd=str(tmp_path),
        model="hub-claude-opus-5-5", backend_type="claude", session_id="saved-thread",
        role="worker", pipeline="default", effort="max", effort_pinned=True,
    )
    db.save_session(session._to_db_dict())
    restored = SessionManager().get_by_name(session.name, session.scope)
    assert not await restored._apply_manifest_effort()

    if studio:
        await restored.preflight_delivery_admission()
        options = restored._make_backend()._make_client().options
        assert (options.model, options.effort, options.resume) == ("claude-opus-5-5", "max", "saved-thread")
    else:
        with pytest.raises(ValueError, match="designated studio project"):
            await restored.preflight_delivery_admission()
    row = db.get_session(session.id)
    assert (row["model"], row["effort"], row["session_id"]) == (
        "hub-claude-opus-5-5", "max", "saved-thread",
    )
    assert row["effort_pinned"]


@pytest.mark.asyncio
@pytest.mark.parametrize("source, pin, target, sdk_model", [
    ("hub-claude-opus-5-5", "max", "hub-claude-opus-5-6", "claude-opus-5-6"),
    ("hub-claude-opus-5-6", "xhigh", "claude-sonnet-5-6[1m]", "claude-sonnet-5-6[1m]"),
    ("hub-claude-opus-5-6", "max", "claude-sonnet-5-6[1m]", "claude-sonnet-5-6[1m]"),
])
async def test_hub_opus_pin_stays_with_its_source_model(tmp_path, claude_relay, source, pin, target, sdk_model):
    session = AgentSession(
        id="persisted", name="orchestrator", scope=str(tmp_path), cwd=str(tmp_path),
        model=source, role="orchestrator", pipeline="default", effort=pin, effort_pinned=True,
    )
    db.save_session(session._to_db_dict())
    result = await session.change_model(target)
    assert result["ok"], result
    await session._drain_persist()
    await session._await_log_futures()

    restored = SessionManager().get_by_name(session.name, session.scope)
    assert not restored.effort_pinned
    options = restored._make_backend()._make_client().options
    assert (options.model, options.effort) == (sdk_model, "high")


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["hub-claude-opus-5-5", "hub-claude-opus-5-6"])
async def test_hub_opus_default_does_not_override_local_effort_after_switch(tmp_path, claude_relay, source):
    session = AgentSession(
        id="persisted", name="worker", scope=str(tmp_path), cwd=str(tmp_path),
        model=source, role="worker", pipeline="", effort="high",
    )
    db.save_session(session._to_db_dict())
    result = await session.change_model("claude-opus-5-6[1m]")
    assert result["ok"], result
    await session._drain_persist()
    await session._await_log_futures()

    restored = SessionManager().get_by_name(session.name, session.scope)
    assert not restored.effort_pinned
    assert not await restored._apply_manifest_effort()
    options = restored._make_backend()._make_client().options
    assert options.model == "claude-opus-5-6[1m]"
    assert options.effort is None


@pytest.mark.asyncio
@pytest.mark.parametrize("effort", ["xhigh", "max"])
async def test_hub_opus56_effort_change_preserves_native_resume(tmp_path, claude_relay, effort):
    session = AgentSession(
        id="persisted", name="orchestrator", scope=str(tmp_path), cwd=str(tmp_path),
        model="hub-claude-opus-5-6", backend_type="claude", session_id="saved-thread",
        role="orchestrator", pipeline="default", effort="high",
    )
    db.save_session(session._to_db_dict())
    result = await session.change_model("hubopus", effort=effort)
    assert result["ok"], result
    await session._await_log_futures()

    restored = SessionManager().get_by_name(session.name, session.scope)
    assert restored.effort_pinned
    assert not await restored._apply_manifest_effort()
    options = restored._make_backend()._make_client().options
    assert (options.model, options.effort, options.resume) == ("claude-opus-5-6", effort, "saved-thread")


def test_local_opus_options_are_unchanged(tmp_path, claude_relay):
    model = "claude-opus-5-6[1m]"
    local = ClaudeBackend(model, str(tmp_path), is_orchestrator=True)
    explicit = ClaudeBackend(model, str(tmp_path), is_orchestrator=True, effort="xhigh")
    default_options = local._make_client().options
    explicit_options = explicit._make_client().options

    assert default_options.model == explicit_options.model == model
    assert default_options.effort is None
    assert explicit_options.effort == "xhigh"
    assert explicit_options.thinking == {"type": "adaptive"}
    assert default_options.env["ANTHROPIC_BASE_URL"] == ""
