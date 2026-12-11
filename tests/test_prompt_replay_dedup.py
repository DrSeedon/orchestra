"""Regression tests for Unhobbling PR #1 (V-1437):

1. Eliminate double system-prompt replay on restart/resume across Antigravity,
   Codex, and Claude while preserving 1x fresh-session delivery and genuine
   dynamic deltas (temporary-rules, worker-memory, owned_dirs / role updates).
2. Gate `providers/antigravity.md` (`<antigravity-runtime>`) to local VPS
   Antigravity sessions only — never inject it into MultiCode Hub Gemini
   relay workers (`hub-gemini-4-neon`, `hub-gemini-4-hydrogen`, etc.).
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app import db
from app import session as session_module
from app.acp_mux_client import MuxTurnEnd
from app.backend_antigravity import AntigravityBackend
from app.events import AgentEvent, InjectedMessage, MessageProvenance
from app.pipeline import provider_prompt_overlay

ROLE_V1 = "STATIC ROLE INSTRUCTIONS V1. " * 200
ROLE_V2 = "STATIC ROLE INSTRUCTIONS V2 UPDATED. " * 200
OWNER = MessageProvenance(origin="user", senders=("user",))


def _make_session(
    tmp_path: Path,
    monkeypatch,
    *,
    session_id_key: str = "dedup-sess",
    backend_type: str = "antigravity",
    model: str = "antigravity/gemini-4-neon-high",
    native_session_id: str | None = None,
    current_prompt: str = ROLE_V1,
    system_prompt: str | None = None,
    prompt_injected: bool = False,
    template_hash: str = "tpl-v1",
    current_template_hash: str = "tpl-v1",
    rules_fp: str | None = None,
    rules_now: str | None = None,
    refreshed_prompt: str | None = None,
    with_rules_block=None,
    is_orchestrator: bool = False,
):
    effective_rules_now = (
        session_module.temp_rules.block_fingerprint(current_prompt)
        if rules_now is None
        else rules_now
    )
    session = session_module.AgentSession(
        id=session_id_key,
        name="worker-dedup",
        scope=str(tmp_path),
        cwd=str(tmp_path),
        model=model,
        backend_type=backend_type,
        session_id=native_session_id,
        system_prompt=current_prompt if system_prompt is None else system_prompt,
        _current_prompt=current_prompt,
        _prompt_injected=prompt_injected,
        _template_hash=template_hash,
        _temp_rules_fp=rules_fp,
        _is_orchestrator=is_orchestrator,
    )
    for name in (
        "_apply_pending_identity_restart",
        "_apply_manifest_effort",
        "_notify_scope_running",
        "_turn_event_loop",
    ):
        monkeypatch.setattr(session, name, AsyncMock())
    for name in ("_persist", "_start_turn_state", "_ack_pending_facts"):
        monkeypatch.setattr(session, name, Mock())
    logged: list[tuple[str, str]] = []
    monkeypatch.setattr(session, "_log", lambda kind, text, **kw: logged.append((kind, text)))
    monkeypatch.setattr(session, "_attach_pending_facts", lambda msg: (msg, []))
    monkeypatch.setattr(session._turns, "claim_mailbox_held_after_stop", lambda: [])
    monkeypatch.setattr(session._turns, "complete_mailbox_held_after_stop", Mock())
    monkeypatch.setattr(session_module, "session_requires_quota", lambda *a, **kw: False)
    monkeypatch.setattr(session_module, "prompt_template_hash", lambda role: current_template_hash)
    monkeypatch.setattr(
        session_module,
        "refresh_worker_memory",
        Mock(return_value=current_prompt if refreshed_prompt is None else refreshed_prompt),
    )
    monkeypatch.setattr(session_module.temp_rules, "fingerprint", lambda **kw: effective_rules_now)
    if with_rules_block is None:
        monkeypatch.setattr(session_module.temp_rules, "with_block", lambda prompt, **kw: prompt)
    else:
        monkeypatch.setattr(session_module.temp_rules, "with_block", with_rules_block)
    return session, logged


async def _send_one(session, text: str = "Continue the task"):
    await session.send(text, provenance=OWNER)
    if session._listen_task:
        await session._listen_task


def _extract_wire_text(arg) -> str:
    if isinstance(arg, InjectedMessage):
        return arg.text
    return str(arg)


class _RecordingBackend:
    def __init__(self, *, session_id: str | None = None):
        self.session_id = session_id
        self.sent: list[str] = []
        self.send = AsyncMock(side_effect=self._record)

    async def _record(self, msg):
        self.sent.append(_extract_wire_text(msg))


# ── 1. Fresh sessions (Antigravity, Codex, Claude) → exactly 1x system prompt ──


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("backend_type", "model"),
    [
        ("claude", "claude-sonnet-5-5[1m]"),
        ("codex", "gpt-6.2-sol"),
        ("antigravity", "antigravity/gemini-4-neon-high"),
    ],
)
async def test_fresh_session_delivers_prompt_once_and_turn2_has_zero_replay(
    tmp_path, monkeypatch, backend_type, model
):
    db.init_db()
    monkeypatch.setattr("app.prompting.skillcache_hints", lambda *a, **kw: "")
    monkeypatch.setattr("app.pipeline.provider_prompt_overlay", lambda *a, **kw: "")

    session, _ = _make_session(
        tmp_path,
        monkeypatch,
        session_id_key=f"fresh-{backend_type}",
        backend_type=backend_type,
        model=model,
        native_session_id=None,
        prompt_injected=False,
    )
    built_prompts: list[str] = []
    backend = _RecordingBackend(session_id=f"native-{backend_type}-1")

    def fake_build_backend(runtime, context):
        built_prompts.append(context.system_prompt)
        return backend

    monkeypatch.setattr(session_module, "build_backend", fake_build_backend)

    async def ensure_backend(**kwargs):
        if session._backend is None:
            session._backend = session._make_backend()
        return session._backend

    monkeypatch.setattr(session, "_ensure_backend", ensure_backend)

    # Turn 1 (fresh): full system prompt handed to backend once; user turn stays clean.
    await _send_one(session, "Turn one")
    assert built_prompts == [ROLE_V1]
    assert backend.sent == ["Turn one"]
    assert session._prompt_injected is True

    # Simulate native session_id learned after Turn 1 completes.
    session.session_id = f"native-{backend_type}-1"
    session.status = session_module.AgentStatus.IDLE

    # Turn 2 (live, unchanged): zero replay into user turn.
    await _send_one(session, "Turn two")
    assert backend.sent == ["Turn one", "Turn two"]


# ── 2. Restart / Resume with UNCHANGED prompt → ZERO full prompt replay ──


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("backend_type", "model"),
    [
        ("claude", "claude-sonnet-5-5[1m]"),
        ("codex", "gpt-6.2-sol"),
        ("antigravity", "antigravity/gemini-4-neon-high"),
    ],
)
async def test_resumed_session_after_restart_unchanged_prompt_zero_replay(
    tmp_path, monkeypatch, backend_type, model
):
    db.init_db()
    monkeypatch.setattr("app.prompting.skillcache_hints", lambda *a, **kw: "")
    monkeypatch.setattr("app.pipeline.provider_prompt_overlay", lambda *a, **kw: "")

    sid_key = f"restart-unchanged-{backend_type}"
    native_id = f"native-{backend_type}-resumed"

    # Simulate prior run before restart: Turn 1 persisted delivered prompt state.
    session_module._save_persisted_prompt_state(
        sid_key,
        native_session_id=native_id,
        prompt=ROLE_V1,
        template_hash="tpl-v1",
    )

    # After server restart: fresh AgentSession hydrated from DB (_prompt_injected=False).
    resumed, _ = _make_session(
        tmp_path,
        monkeypatch,
        session_id_key=sid_key,
        backend_type=backend_type,
        model=model,
        native_session_id=native_id,
        prompt_injected=False,
        template_hash="tpl-v1",
        current_template_hash="tpl-v1",
    )
    backend = _RecordingBackend(session_id=native_id)
    monkeypatch.setattr(session_module, "build_backend", lambda runtime, ctx: backend)

    async def ensure_backend(**kwargs):
        resumed._backend = resumed._make_backend()
        return resumed._backend

    monkeypatch.setattr(resumed, "_ensure_backend", ensure_backend)

    await _send_one(resumed, "Resume work")

    assert backend.sent == ["Resume work"]
    assert ROLE_V1 not in backend.sent[0]
    assert "[Orchestra platform note:" not in backend.sent[0]
    assert resumed._prompt_injected is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("backend_type", "model"),
    [
        ("claude", "claude-sonnet-5-5[1m]"),
        ("codex", "gpt-6.2-sol"),
        ("antigravity", "antigravity/gemini-4-neon-high"),
    ],
)
async def test_legacy_pre_upgrade_resumed_session_without_kv_has_zero_replay(
    tmp_path, monkeypatch, backend_type, model
):
    """Existing resumable sessions in orchestra.db before PR #1 (no KV entry yet)
    must also skip user-turn prompt replay on the very first restart."""
    db.init_db()
    monkeypatch.setattr("app.prompting.skillcache_hints", lambda *a, **kw: "")
    monkeypatch.setattr("app.pipeline.provider_prompt_overlay", lambda *a, **kw: "")

    sid_key = f"legacy-resume-{backend_type}"
    native_id = f"legacy-native-{backend_type}"
    resumed, _ = _make_session(
        tmp_path,
        monkeypatch,
        session_id_key=sid_key,
        backend_type=backend_type,
        model=model,
        native_session_id=native_id,
        prompt_injected=False,
        template_hash="tpl-v1",
        current_template_hash="tpl-v1",
    )
    backend = _RecordingBackend(session_id=native_id)
    monkeypatch.setattr(session_module, "build_backend", lambda runtime, ctx: backend)

    async def ensure_backend(**kwargs):
        resumed._backend = resumed._make_backend()
        return resumed._backend

    monkeypatch.setattr(resumed, "_ensure_backend", ensure_backend)

    await _send_one(resumed, "Legacy resume turn")

    assert backend.sent == ["Legacy resume turn"]
    assert ROLE_V1 not in backend.sent[0]
    assert "[Orchestra platform note:" not in backend.sent[0]
    # And the first post-upgrade turn populates persisted prompt state for future restarts.
    persisted = session_module._load_persisted_prompt_state(sid_key)
    assert persisted is not None
    assert persisted["native_session_id"] == native_id


@pytest.mark.asyncio
async def test_codex_system_channel_guard_works_even_with_skillcache_hints(tmp_path, monkeypatch):
    """Runtime-only addenda (skillcache hints / project doc instruction) appended inside
    _make_backend must not break the system-channel equality check."""
    db.init_db()
    monkeypatch.setattr("app.prompting.skillcache_hints", lambda *a, **kw: "<skillcache-hints>x</skillcache-hints>")

    resumed, logged = _make_session(
        tmp_path,
        monkeypatch,
        session_id_key="codex-hints-resume",
        backend_type="codex",
        model="gpt-6.2-sol",
        native_session_id="thread-hints-1",
        prompt_injected=False,
        template_hash="tpl-old",
        current_template_hash="tpl-new",
    )
    resumed.mcp_servers = {"orchestra": {"command": "mock"}}
    resumed._codex_project_doc_instruction = "PROJECT DOC FALLBACK"
    captured_system_prompts: list[str] = []
    backend = _RecordingBackend(session_id="thread-hints-1")

    def fake_build_backend(runtime, ctx):
        captured_system_prompts.append(ctx.system_prompt)
        return backend

    monkeypatch.setattr(session_module, "build_backend", fake_build_backend)

    async def ensure_backend(**kwargs):
        resumed._backend = resumed._make_backend()
        return resumed._backend

    monkeypatch.setattr(resumed, "_ensure_backend", ensure_backend)

    await _send_one(resumed, "After restart with changed role")

    # Updated role + runtime addenda went via Codex developerInstructions (system channel),
    # NOT replayed into the user message!
    assert ROLE_V1 in captured_system_prompts[0]
    assert "<skillcache-hints>x</skillcache-hints>" in captured_system_prompts[0]
    assert "PROJECT DOC FALLBACK" in captured_system_prompts[0]
    assert backend.sent == ["After restart with changed role"]
    assert ("status", "prompt delivered via system channel; not replayed") in logged


# ── 3. Antigravity resume & anti-2x-injection (external mux + in-process ACP) ──


@pytest.mark.asyncio
@pytest.mark.parametrize("lease_status", ["resumed", "attached"])
async def test_antigravity_external_mux_resume_sets_instructions_sent_and_skips_role(
    tmp_path, monkeypatch, lease_status
):
    """On external mux resume/attach, AntigravityBackend must NOT re-prepend
    [Orchestra role instructions] into the resumed conversation."""
    db.init_db()
    monkeypatch.setattr("app.backend_antigravity.external_acp_mux_enabled", lambda: True)
    monkeypatch.setattr("app.provider_safety.get_antigravity_cooldown", lambda: None)
    ctx = SimpleNamespace(
        model="antigravity/gemini-4-neon-high",
        cwd=str(tmp_path),
        system_prompt=ROLE_V1,
        mcp_servers={},
        context_limit=1_000_000,
        resume_session_id="acp-existing-1",
        profile="",
        effort="high",
    )
    backend = AntigravityBackend(ctx)
    backend.app_session_id = "app-agy-resume"

    captured_blocks: list[list[dict]] = []

    class _FakeMux:
        connected = False
        minor = 0
        instance_id = "inst-1"
        epoch = 1
        transport_generation = 1

        async def connect(self, **kwargs):
            self.connected = True

        async def disconnect(self):
            self.connected = False

        async def prepare_session(self, **kwargs):
            return {
                "sessionId": "acp-existing-1",
                "model": "gemini-4-neon-high",
                "effort": "high",
                "epoch": 1,
                "generation": 1,
                "status": lease_status,
                "mcpGrantToken": "tok-1",
                "mcpServerName": None,
                "capabilities": {},
                "promptMaxTimeout": 60,
            }

        async def prompt_turn(self, *, blocks, before_write=None, on_submitted=None, **kwargs):
            captured_blocks.append(list(blocks))
            if before_write:
                await before_write()
            if on_submitted:
                on_submitted()
            yield MuxTurnEnd(result={"stopReason": "end_turn"})

    backend._mux = _FakeMux()
    await backend.send(InjectedMessage("Hello after restart", OWNER, ""))
    events = [e async for e in backend.events()]
    await backend._task

    assert any(e.type == "turn_end" and e.metadata.get("ok") for e in events)
    assert backend._instructions_sent is True
    assert len(captured_blocks) == 1
    combined = "\n".join(b["text"] for b in captured_blocks[0])
    assert "[Orchestra role instructions]" not in combined
    assert ROLE_V1 not in combined
    assert "Hello after restart" in combined


@pytest.mark.asyncio
async def test_antigravity_external_mux_created_session_delivers_instructions_once(
    tmp_path, monkeypatch
):
    """Fresh external mux session (status='created') MUST deliver [Orchestra role instructions]
    exactly once on Turn 1 and zero times on Turn 2."""
    db.init_db()
    monkeypatch.setattr("app.backend_antigravity.external_acp_mux_enabled", lambda: True)
    monkeypatch.setattr("app.provider_safety.get_antigravity_cooldown", lambda: None)
    ctx = SimpleNamespace(
        model="antigravity/gemini-4-neon-high",
        cwd=str(tmp_path),
        system_prompt=ROLE_V1,
        mcp_servers={},
        context_limit=1_000_000,
        resume_session_id=None,
        profile="",
        effort="high",
    )
    backend = AntigravityBackend(ctx)
    backend.app_session_id = "app-agy-fresh"

    captured_blocks: list[list[dict]] = []

    class _FakeMux:
        connected = False
        minor = 0
        instance_id = "inst-1"
        epoch = 1
        transport_generation = 1

        async def connect(self, **kwargs):
            self.connected = True

        async def disconnect(self):
            self.connected = False

        async def prepare_session(self, **kwargs):
            return {
                "sessionId": "acp-new-1",
                "model": "gemini-4-neon-high",
                "effort": "high",
                "epoch": 1,
                "generation": 1,
                "status": "created",
                "mcpGrantToken": "tok-1",
                "mcpServerName": None,
                "capabilities": {},
                "promptMaxTimeout": 60,
            }

        async def prompt_turn(self, *, blocks, before_write=None, on_submitted=None, **kwargs):
            captured_blocks.append(list(blocks))
            if before_write:
                await before_write()
            if on_submitted:
                on_submitted()
            yield MuxTurnEnd(result={"stopReason": "end_turn"})

    backend._mux = _FakeMux()

    # Turn 1: fresh session gets [Orchestra role instructions] ONCE.
    await backend.send(InjectedMessage("First message", OWNER, ""))
    _ = [e async for e in backend.events()]
    await backend._task

    # Turn 2: subsequent turn gets ZERO role instructions.
    await backend.send(InjectedMessage("Second message", OWNER, ""))
    _ = [e async for e in backend.events()]
    await backend._task

    turn1 = "\n".join(b["text"] for b in captured_blocks[0])
    turn2 = "\n".join(b["text"] for b in captured_blocks[1])
    assert turn1.count("[Orchestra role instructions]") == 1
    assert turn1.count(ROLE_V1) == 1
    assert "[Orchestra role instructions]" not in turn2
    assert ROLE_V1 not in turn2


@pytest.mark.asyncio
async def test_antigravity_resumed_with_changed_prompt_never_injects_twice(
    tmp_path, monkeypatch
):
    """End-to-end session.py + AntigravityBackend: when a resumed Antigravity session
    has a genuinely changed role prompt, the turn must contain AT MOST ONE copy of
    the role prompt — never 2x back-to-back."""
    db.init_db()
    monkeypatch.setattr("app.backend_antigravity.external_acp_mux_enabled", lambda: True)
    monkeypatch.setattr("app.provider_safety.get_antigravity_cooldown", lambda: None)
    monkeypatch.setattr("app.prompting.skillcache_hints", lambda *a, **kw: "")
    monkeypatch.setattr("app.pipeline.provider_prompt_overlay", lambda *a, **kw: "")

    sid_key = "agy-changed-role"
    native_id = "acp-changed-1"
    session_module._save_persisted_prompt_state(
        sid_key,
        native_session_id=native_id,
        prompt=ROLE_V1,
        template_hash="tpl-v1",
    )

    resumed, _ = _make_session(
        tmp_path,
        monkeypatch,
        session_id_key=sid_key,
        backend_type="antigravity",
        model="antigravity/gemini-4-neon-high",
        native_session_id=native_id,
        current_prompt=ROLE_V1,
        refreshed_prompt=ROLE_V2,
        prompt_injected=False,
        template_hash="tpl-v1",
        current_template_hash="tpl-v2",
    )

    captured_blocks: list[list[dict]] = []

    class _FakeMux:
        connected = False
        minor = 0
        instance_id = "inst-1"
        epoch = 1
        transport_generation = 1

        async def connect(self, **kwargs):
            self.connected = True

        async def disconnect(self):
            self.connected = False

        async def prepare_session(self, **kwargs):
            return {
                "sessionId": native_id,
                "model": "gemini-4-neon-high",
                "effort": "high",
                "epoch": 1,
                "generation": 1,
                "status": "resumed",
                "mcpGrantToken": "tok-1",
                "mcpServerName": None,
                "capabilities": {},
                "promptMaxTimeout": 60,
            }

        async def prompt_turn(self, *, blocks, before_write=None, on_submitted=None, **kwargs):
            captured_blocks.append(list(blocks))
            if before_write:
                await before_write()
            if on_submitted:
                on_submitted()
            yield MuxTurnEnd(result={"stopReason": "end_turn"})

    async def ensure_backend(**kwargs):
        backend = resumed._make_backend()
        backend._mux = _FakeMux()
        resumed._backend = backend
        return backend

    monkeypatch.setattr(resumed, "_ensure_backend", ensure_backend)

    await _send_one(resumed, "Apply new role")
    # Drain backend events so the background _run task finishes cleanly.
    _ = [e async for e in resumed._backend.events()]
    await resumed._backend._task

    assert len(captured_blocks) == 1
    combined = "\n".join(b["text"] for b in captured_blocks[0])
    assert combined.count(ROLE_V2) == 1, "changed prompt must be injected exactly ONCE, never 2x"
    assert "[Orchestra role instructions]" not in combined
    assert "your role instructions were updated." in combined
    assert "Apply new role" in combined


@pytest.mark.asyncio
async def test_antigravity_fallback_to_new_session_dedups_when_session_already_prepended_role(
    tmp_path, monkeypatch
):
    """Even if Antigravity falls back to a brand-new native session (status='created',
    _instructions_sent=False) on the exact same turn that session.py prepended a full
    prompt update, the full base prompt must STILL appear only ONCE (never 2x)."""
    db.init_db()
    monkeypatch.setattr("app.backend_antigravity.external_acp_mux_enabled", lambda: True)
    monkeypatch.setattr("app.provider_safety.get_antigravity_cooldown", lambda: None)
    overlay = "<antigravity-runtime>\nLOCAL RULES\n</antigravity-runtime>"
    ctx = SimpleNamespace(
        model="antigravity/gemini-4-neon-high",
        cwd=str(tmp_path),
        system_prompt=f"{ROLE_V2}\n\n{overlay}",
        mcp_servers={},
        context_limit=1_000_000,
        resume_session_id="acp-lost-1",
        profile="",
        effort="high",
    )
    backend = AntigravityBackend(ctx)
    backend.app_session_id = "app-agy-fallback"
    backend._orchestra_base_system_prompt = ROLE_V2

    captured_blocks: list[list[dict]] = []

    class _FakeMux:
        connected = False
        minor = 0
        instance_id = "inst-1"
        epoch = 1
        transport_generation = 1

        async def connect(self, **kwargs):
            self.connected = True

        async def disconnect(self):
            self.connected = False

        async def prepare_session(self, **kwargs):
            return {
                "sessionId": "acp-brand-new-2",
                "model": "gemini-4-neon-high",
                "effort": "high",
                "epoch": 1,
                "generation": 1,
                "status": "created",
                "mcpGrantToken": "tok-1",
                "mcpServerName": None,
                "capabilities": {},
                "promptMaxTimeout": 60,
            }

        async def prompt_turn(self, *, blocks, before_write=None, on_submitted=None, **kwargs):
            captured_blocks.append(list(blocks))
            if before_write:
                await before_write()
            if on_submitted:
                on_submitted()
            yield MuxTurnEnd(result={"stopReason": "end_turn"})

    backend._mux = _FakeMux()
    prefixed = (
        "[Orchestra platform note: your role instructions were updated. "
        f"This is from the server, not another agent.]\n{ROLE_V2}\n\n---\n\nContinue"
    )
    await backend.send(InjectedMessage(prefixed, OWNER, ""))
    _ = [e async for e in backend.events()]
    await backend._task

    combined = "\n".join(b["text"] for b in captured_blocks[0])
    assert combined.count(ROLE_V2) == 1, "base role must NEVER be duplicated back-to-back"
    assert "[Orchestra role instructions]" not in combined
    assert overlay in combined, "runtime overlay should still be delivered to fresh native session"


# ── 4. Dynamic delta delivery without full replay ──


@pytest.mark.asyncio
async def test_resumed_antigravity_rules_delta_delivers_only_delta_without_full_replay(
    tmp_path, monkeypatch
):
    """When temporary rules change across a restart on a resumed Antigravity session,
    only the concise <temporary-rules> delta is delivered — never the static role."""
    db.init_db()
    sid_key = "agy-delta-rules"
    native_id = "acp-delta-1"
    old_block = "<temporary-rules>\n- old rule\n</temporary-rules>"
    new_block = "<temporary-rules>\n- new rule added during restart\n</temporary-rules>"
    prompt_before = f"{ROLE_V1}\n\n{old_block}"
    prompt_after = f"{ROLE_V1}\n\n{new_block}"

    session_module._save_persisted_prompt_state(
        sid_key,
        native_session_id=native_id,
        prompt=prompt_before,
        template_hash="tpl-v1",
    )

    # Simulate _load_from_db already assembling prompt_after at startup before the first turn.
    resumed, _ = _make_session(
        tmp_path,
        monkeypatch,
        session_id_key=sid_key,
        backend_type="antigravity",
        model="antigravity/gemini-4-neon-high",
        native_session_id=native_id,
        current_prompt=prompt_after,
        refreshed_prompt=prompt_after,
        prompt_injected=False,
        template_hash="tpl-v1",
        current_template_hash="tpl-v1",
        rules_fp=None,
        rules_now=session_module.temp_rules.block_fingerprint(prompt_after),
    )
    backend = _RecordingBackend(session_id=native_id)
    monkeypatch.setattr(resumed, "_ensure_backend", AsyncMock(return_value=backend))

    await _send_one(resumed, "Check rules update")

    sent = backend.sent[0]
    assert "STATIC ROLE INSTRUCTIONS V1." not in sent
    assert new_block in sent
    assert "Only the temporary-rules blocks changed" in sent
    assert sent.endswith("Check rules update")


@pytest.mark.asyncio
async def test_resumed_antigravity_worker_memory_delta_delivers_only_memory(
    tmp_path, monkeypatch
):
    """When only <worker-memory> changes across a restart, only the memory delta is sent."""
    db.init_db()
    sid_key = "agy-delta-mem"
    native_id = "acp-mem-1"
    prompt_before = f"{ROLE_V1}\n\n<worker-memory>\nold note\n</worker-memory>"
    prompt_after = f"{ROLE_V1}\n\n<worker-memory>\nnew roster / lesson\n</worker-memory>"

    session_module._save_persisted_prompt_state(
        sid_key,
        native_session_id=native_id,
        prompt=prompt_before,
        template_hash="tpl-v1",
    )

    resumed, _ = _make_session(
        tmp_path,
        monkeypatch,
        session_id_key=sid_key,
        backend_type="antigravity",
        model="antigravity/gemini-4-neon-high",
        native_session_id=native_id,
        current_prompt=prompt_after,
        refreshed_prompt=prompt_after,
        prompt_injected=False,
        template_hash="tpl-v1",
        current_template_hash="tpl-v1",
    )
    backend = _RecordingBackend(session_id=native_id)
    monkeypatch.setattr(resumed, "_ensure_backend", AsyncMock(return_value=backend))

    await _send_one(resumed, "Check memory update")

    sent = backend.sent[0]
    assert "STATIC ROLE INSTRUCTIONS V1." not in sent
    assert "<worker-memory>\nnew roster / lesson\n</worker-memory>" in sent
    assert "Only the worker-memory blocks changed" in sent
    assert sent.endswith("Check memory update")


# ── 5. Gate providers/antigravity.md away from Hub Gemini workers ──


@pytest.mark.parametrize(
    "hub_model",
    ["hub-gemini-4-neon", "hub-gemini-4-hydrogen", "hub-gemini-4-carbon"],
)
def test_hub_gemini_workers_do_not_receive_local_antigravity_overlay(
    tmp_path, monkeypatch, hub_model
):
    """Hub Gemini workers run through AntigravityBackend via MultiCode direct relay,
    but must NOT receive local VPS OAuth rules (`providers/antigravity.md`)."""
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "all")
    monkeypatch.setenv("T3_VPS_ROOT", str(tmp_path / "relay"))
    monkeypatch.setattr("app.prompting.skillcache_hints", lambda *a, **kw: "")

    overlay_text = provider_prompt_overlay("antigravity")
    assert len(overlay_text.encode("utf-8")) >= 2000
    assert "<antigravity-runtime>" in overlay_text

    hub_worker = session_module.AgentSession(
        id="hub-worker-1",
        name="hub-worker",
        scope=str(tmp_path),
        cwd=str(tmp_path),
        worktree_path=str(tmp_path),
        model=hub_model,
        system_prompt="WORKER_BASE_PROMPT",
        role="worker",
    )
    hub_backend = hub_worker._make_backend()
    assert isinstance(hub_backend, AntigravityBackend)
    assert hub_backend.system_prompt == "WORKER_BASE_PROMPT"
    assert "<antigravity-runtime>" not in hub_backend.system_prompt
    assert overlay_text not in hub_backend.system_prompt


@pytest.mark.parametrize(
    ("local_model", "role", "is_orch"),
    [
        ("antigravity/gemini-4-neon-high", "orchestrator", True),
        ("antigravity/gemini-pro-orchestrator-neon", "orchestrator", True),
        ("antigravity/gemini-4-hydrogen-high", "worker", False),
    ],
)
def test_local_antigravity_sessions_still_receive_antigravity_overlay(
    tmp_path, monkeypatch, local_model, role, is_orch
):
    """Local VPS Antigravity sessions (orchestrators and local workers) MUST still
    receive `providers/antigravity.md` (`<antigravity-runtime>`)."""
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "all")
    monkeypatch.setattr("app.prompting.skillcache_hints", lambda *a, **kw: "")

    overlay_text = provider_prompt_overlay("antigravity")
    local_session = session_module.AgentSession(
        id="local-agy-1",
        name="local-agy",
        scope=str(tmp_path),
        cwd=str(tmp_path),
        model=local_model,
        backend_type="antigravity",
        system_prompt="LOCAL_BASE_PROMPT",
        role=role,
        _is_orchestrator=is_orch,
    )
    local_backend = local_session._make_backend()
    assert isinstance(local_backend, AntigravityBackend)
    assert "<antigravity-runtime>" in local_backend.system_prompt
    assert overlay_text in local_backend.system_prompt
    assert local_backend.system_prompt == f"LOCAL_BASE_PROMPT\n\n{overlay_text}"
