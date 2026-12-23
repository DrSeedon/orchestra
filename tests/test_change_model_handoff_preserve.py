"""V-1496: a failed turn is never consent to discard the conversation."""

import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app import claude_profiles, db, models
from app.events import MessageProvenance
from app.session import AgentSession

NEON = "demo-agy/gemini-4-neon-medium"
HYDROGEN = "demo-agy/gemini-4-hydrogen-medium"
OPUS = "demo-claude/claude-opus-5-6[1m]"
NOT_ADVERTISED = "Requested model/effort variant is not advertised; no nearest fallback"
DIALOGUE = [
    ("user_message", "Compare the two proposals for the migration."),
    ("text", "Gemini found that option B needs a second maintenance window."),
    ("user_message", "Use option A and keep the original deadline."),
    ("text", "Gemini updated the plan to use one window on Friday."),
]


@pytest.fixture
def conversation(tmp_path, monkeypatch):
    """Use real account boundaries and the per-test SQLite database, with no CLIs."""
    db.init_db()
    accounts = {}
    for provider, ids in (("antigravity", [NEON, HYDROGEN]), ("claude", [OPUS])):
        name = ids[0].split("/")[0]
        accounts[name] = {
            "provider": provider,
            "display_name": name,
            "auth_home": str(tmp_path / name),
            "proxy_url": "http://127.0.0.1:18080",
            "models": [{"underlying": model.split("/")[1]} for model in ids],
        }
    config = tmp_path / "accounts.json"
    config.write_text(json.dumps({"accounts": accounts}))

    def reload_accounts():
        claude_profiles.reset_claude_profiles_cache_for_tests()
        models.reload_claude_profile_models()
        models.reload_provider_account_models()

    try:
        with monkeypatch.context() as env:
            env.setenv("ORCHESTRA_PROVIDER_ACCOUNTS_FILE", str(config))
            reload_accounts()
            assert {NEON, HYDROGEN, OPUS} <= models.MODELS.keys()
            session = AgentSession(
                id="dialogue", name="demo-orchestrator", scope=str(tmp_path), cwd=str(tmp_path),
                model=NEON, backend_type="antigravity", session_id="native-gemini",
            )
            db.save_session(session._to_db_dict())
            owner = MessageProvenance(origin="user", senders=("user",))
            for kind, content in DIALOGUE:
                db.add_log(session.id, datetime.now(timezone.utc), kind, content,
                           provenance=owner if kind == "user_message" else None)
            yield session
    finally:
        reload_accounts()


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["orchestrator", "sub-orchestrator", "worker"])
@pytest.mark.parametrize(("stop", "error"), [
    ("quota_stop", ""), ("quota_stop", NOT_ADVERTISED), ("", NOT_ADVERTISED),
    ("auth", "auth failed"), ("connection", "connection refused"),
    ("rate_limit", ""), ("provider_disabled", ""), ("egress", ""), ("", ""),
])
async def test_failed_gemini_to_opus_preserves_dialogue(conversation, role, stop, error):
    session = conversation
    session.role = role
    session._last_turn_ok = False
    session._last_stop_reason = stop
    session._runtime_error = error

    result = await session.change_model(OPUS)
    await session._drain_handoff_log_writes()

    assert result["ok"] and result["runtime_changed"]
    assert session.backend_type == "claude"
    assert result["history_transfer"]["mode"] == "chat_history_v1"
    assert result["history_transfer"]["chars"] == len(session.runtime_handoff)
    assert session.session_id_history[-1]["handoff_mode"] == "chat_history_v1"
    assert session._runtime_error == ""
    saved = db.get_session(session.id)
    assert saved["runtime_handoff"] == session.runtime_handoff
    records = json.loads(saved["runtime_handoff"].splitlines()[-1])
    assert [(row["type"], row["content"]) for row in records] == DIALOGUE


@pytest.mark.asyncio
async def test_opus_receives_dialogue_on_retry_after_rejected_send(conversation):
    session = conversation
    session.role = "orchestrator"
    session._last_turn_ok = False
    session._last_stop_reason = "quota_stop"
    session._runtime_error = NOT_ADVERTISED
    assert (await session.change_model(OPUS))["ok"]
    handoff = session.runtime_handoff
    send = AsyncMock(side_effect=[RuntimeError("submission rejected"), None])
    session._backend = SimpleNamespace(send=send)
    owner = MessageProvenance(origin="user", senders=("user",))

    with pytest.raises(RuntimeError, match="submission rejected"):
        await session.send("Continue the plan.", provenance=owner)
    await session._drain_handoff_log_writes()
    assert session.runtime_handoff == db.get_session(session.id)["runtime_handoff"] == handoff
    await session.send("Try again.", provenance=owner)
    await session._drain_handoff_log_writes()
    outbound = send.await_args.args[0]
    assert f"<prior-conversation>\n{handoff}\n</prior-conversation>" in outbound
    assert all(content in outbound for _, content in DIALOGUE)
    assert "Try again." in outbound
    assert not session.runtime_handoff and not db.get_session(session.id)["runtime_handoff"]


@pytest.mark.asyncio
@pytest.mark.parametrize("caller", ["session", "route", "mcp"])
@pytest.mark.parametrize("clean", [False, True])
async def test_only_explicit_clean_handoff_omits_speech(conversation, monkeypatch, caller, clean):
    from app import mcp_stdio, quota_queue
    from app.routes import sessions

    session = conversation
    session._runtime_error = NOT_ADVERTISED  # Independent of the last completed turn.
    db.add_log(session.id, datetime.now(timezone.utc), "text", "failed model speculation")
    monkeypatch.setattr(sessions.manager, "ensure_loaded", AsyncMock(return_value=session))
    monkeypatch.setattr(quota_queue, "release_waiting", AsyncMock())
    expected = "clean_handoff_v1" if clean else "chat_history_v1"
    if caller == "session":
        result = await session.change_model(OPUS, clean_handoff=clean)
    elif caller == "route":
        result = await sessions.change_model(session.name, {
            "scope": session.scope, "model": OPUS, "clean_handoff": clean,
        })
    else:
        from tests.mcp_request import verified_mcp_request

        request = verified_mcp_request(monkeypatch, session.scope)

        async def local_api(method, path, *, json):
            assert (method, path) == ("POST", f"/api/sessions/{session.name}/change-model")
            assert json["via"] == "mcp"
            return await sessions.change_model(session.name, json, request)

        monkeypatch.setattr(mcp_stdio, "_api", local_api)
        reply = await mcp_stdio.change_worker_model(
            session.name, OPUS, scope=session.scope, clean_handoff=clean,
        )
        assert f"history transfer={expected}" in reply
    await session._drain_handoff_log_writes()
    if caller != "mcp":
        assert result["history_transfer"]["mode"] == expected
    assert session._runtime_error == ""
    assert session.session_id_history[-1]["handoff_mode"] == expected
    if clean:
        brief = json.loads(session.runtime_handoff)
        assert brief["schema"] == expected
        assert brief["original_task"] == DIALOGUE[0][1]
        assert brief["last_failure"] == NOT_ADVERTISED
        assert "failed model speculation" not in session.runtime_handoff
        assert DIALOGUE[1][1] not in session.runtime_handoff
    else:
        assert DIALOGUE[1][1] in session.runtime_handoff
        assert "failed model speculation" in session.runtime_handoff


@pytest.mark.asyncio
async def test_route_rejects_string_false_before_switching(conversation):
    from app.routes import sessions

    response = await sessions.change_model(conversation.name, {
        "scope": conversation.scope, "model": OPUS, "clean_handoff": "false",
    })
    assert response.status_code == 400
    assert "clean_handoff" in response.body.decode()


@pytest.mark.asyncio
@pytest.mark.parametrize("attached", [False, True])
async def test_same_account_switch_clears_error_and_keeps_native_history(conversation, attached):
    session = conversation
    session._runtime_error = NOT_ADVERTISED
    session._last_turn_ok = False
    session.runtime_handoff = "pending history from an earlier switch"
    if attached:
        backend = SimpleNamespace(session_id=session.session_id, retarget_model=AsyncMock())
        session._backend = backend

    result = await session.change_model(HYDROGEN)
    await session._drain_handoff_log_writes()

    assert result["history_transfer"]["mode"] == "native_in_place"
    assert session._runtime_error == ""
    assert session.session_id == db.get_session(session.id)["session_id"] == "native-gemini"
    assert session.runtime_handoff == "pending history from an earlier switch"
    assert session.session_id_history == []
    if attached:
        backend.retarget_model.assert_awaited_once_with(HYDROGEN)
        assert await session._ensure_backend() is backend


@pytest.mark.asyncio
async def test_retarget_error_survives_refusal_until_successful_retry(conversation):
    session = conversation
    session._runtime_error = NOT_ADVERTISED
    session._backend = SimpleNamespace(
        session_id=session.session_id, retarget_model=AsyncMock(side_effect=[RuntimeError("busy"), None]),
    )
    refused = await session.change_model(HYDROGEN)
    assert refused["error_code"] == "antigravity_in_place_switch_failed"
    assert session.model == NEON and session._runtime_error == NOT_ADVERTISED
    assert (await session.change_model(HYDROGEN))["ok"]
    await session._drain_handoff_log_writes()
    assert session._runtime_error == ""
    assert session.session_id == "native-gemini"


@pytest.mark.asyncio
async def test_failed_connection_is_released_before_native_reconnect(conversation):
    session = conversation
    session.model = "gpt-6.2-sol"
    session.backend_type = "codex"
    session.session_id = "native-codex"
    session._runtime_error = "connection failed"
    backend = SimpleNamespace(
        has_owned_processes=True, disconnect=AsyncMock(side_effect=[RuntimeError("busy"), None]),
        retarget_model=AsyncMock(),
    )
    session._backend = backend
    refused = await session.change_model("gpt-6.3-astra")
    assert not refused["ok"]
    assert session._runtime_error == "connection failed"
    assert session._backend is backend
    assert (await session.change_model("gpt-6.3-astra"))["ok"]
    await session._drain_handoff_log_writes()
    backend.retarget_model.assert_not_awaited()
    assert session._backend is None and session._runtime_error == ""
    assert db.get_session(session.id)["session_id"] == "native-codex"
