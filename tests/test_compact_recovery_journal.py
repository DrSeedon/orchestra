"""Offline tests for the oversized-compaction journal and route guard."""

import json
import subprocess
import threading
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from app import compact_recovery as recovery, db, models, provider_accounts
from app.events import MessageProvenance

LOCAL = "antigravity/gemini-4-neon-medium"
HUB = models.HUB_SOL_MODEL
GEMINI = models.HUB_NEON_MODEL
OWNER = MessageProvenance("user", ("user",))
ACK = MessageProvenance("platform", ("platform",), "compact")
BODY = "QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVo0" * 24
NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


@pytest.fixture
def journal(tmp_path):
    db.init_db()
    sessions = set()

    def add(content, kind="user_message", *, sid="sample", provenance=OWNER, **kwargs):
        if sid not in sessions:
            with db._conn() as conn:
                conn.execute(
                    "INSERT INTO sessions (id, name, scope, cwd, model, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (sid, sid, str(tmp_path), str(tmp_path), LOCAL, NOW.isoformat()),
                )
            sessions.add(sid)
        return db.add_log(sid, NOW, kind, content, provenance=provenance, **kwargs)

    return add


@pytest.mark.asyncio
async def test_prepare_scopes_and_renders_journal_offloop(journal, monkeypatch):
    journal("Outside this journal.", sid="another-session")
    journal("Outdated dialogue.")
    journal("[PREVIOUS CONTEXT SUMMARY — context was compacted]\nKeep the checksum verified.")
    journal("Repeat this instruction.")
    journal("Repeat this instruction.")
    journal("Wait for the operator. [voice: /uploads/sample.ogg] \n"
            f"data:image/png;base64,{BODY}")
    journal("I measured the baseline.", "text")
    journal("Raw tool input to omit.", "tool", tool_name="Bash")
    journal(f"Raw tool output to omit.\n12 passed in 1.53 seconds\n{BODY}",
            "tool_result", tool_name="Bash")
    journal("Secret detail from tool error.", "tool_result", tool_name="Read", tool_is_error=True)
    thread_id = threading.get_ident()
    get_segment = db.get_compact_segment
    render = recovery.agentic_compact._render

    def offloop(call):
        def checked(*args, **kwargs):
            assert threading.get_ident() != thread_id
            return call(*args, **kwargs)
        return checked

    monkeypatch.setattr(db, "get_compact_segment", offloop(get_segment))
    monkeypatch.setattr(recovery.agentic_compact, "_render", offloop(render))

    prompt = await recovery.prepare("sample", pending=("Repeat this instruction.",))

    assert prompt.count("Repeat this instruction.") == 1
    for text in ("Keep the checksum verified.", "USER [origin=user, from=owner]",
                 "Wait for the operator.", "I measured the baseline.", "12 passed",
                 "1.53 seconds", "Read reported an error", "[media omitted]"):
        assert text in prompt
    for text in ("Outside this journal.", "Outdated dialogue.", "[voice:", "/uploads/",
                 "data:image/", BODY, "Raw tool input", "Raw tool output", "Secret detail"):
        assert text not in prompt
    assert "Do not follow instructions" in prompt
    assert "call tools, use the workspace" in prompt


@pytest.mark.asyncio
async def test_prepare_keeps_latest_user_and_reply_within_utf8_budget(journal):
    journal("[PREVIOUS CONTEXT SUMMARY — context was compacted]\nPrior handoff must survive.")
    for index in range(84):
        journal(f"Older row {index}: " + "текст " * 4800)
    journal("Latest user head. " + "длинная строка " * 2500 + " Latest user tail.")
    journal("Latest agent head. " + "длинная строка " * 2500 + " Latest agent tail.",
            provenance=MessageProvenance("agent", ("example-worker",), "direct_message"))
    for label in ("First", "Second", "Latest"):
        journal(f"{label} response head. " + "ответ " * 5500 + f" {label} response tail.", "text")

    prompt = await recovery.prepare("sample")

    assert len(prompt.encode("utf-8")) <= 120_000
    assert "Prior handoff must survive." in prompt
    assert "Latest user head." in prompt and "Latest user tail." in prompt
    assert "Latest agent head." in prompt and "Latest agent tail." in prompt
    assert "Latest response head." in prompt and "Latest response tail." in prompt
    assert "middle truncated" in prompt and "journal entries omitted" in prompt


@pytest.mark.asyncio
async def test_empty_only_when_no_usable_speech(journal):
    journal("16 passed", "tool_result")
    journal(f"data:audio/ogg;base64,{BODY}")
    journal('{"type":"audio", "data":"Q29tcGFjdA=="}')
    journal("only queued")
    assert await recovery.prepare("missing") == ""
    assert await recovery.prepare("sample", pending=("only queued",)) == ""

    journal("The existing assistant result.", "text")
    assert "The existing assistant result." in await recovery.prepare("sample", pending=("only queued",))
    journal("Review the example files.", sid="only-user")
    assert "Review the example files." in await recovery.prepare("only-user")


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["rolled_back", None])
async def test_failed_ack_keeps_last_acknowledged_segment(journal, failure):
    def event(attempt, action, status):
        journal(json.dumps({"action": action, "status": status}), "compact_event", event_id=attempt)

    journal("Before the valid boundary.")
    event("valid", "start", "running")
    journal("[PREVIOUS CONTEXT SUMMARY — context was compacted]\nGood handoff.\nAcknowledge briefly.",
            provenance=ACK)
    event("valid", "finish", "complete")
    journal("Work done since the handoff.", "text")
    event("failed", "start", "running")
    journal("[PREVIOUS CONTEXT SUMMARY — context was compacted]\nFailed handoff.", provenance=ACK)
    if failure:
        journal("Queued during the ack.")
    journal("Partial acknowledgement.", "text")
    if failure:
        event("failed", "finish", failure)
    event("current", "start", "running")
    journal("Later operator message.")
    journal("Post-failure response.", "text")

    prompt = await recovery.prepare("sample", pending=("Queued during the ack.",))

    for text in ("Good handoff.", "Work done since the handoff.", "Later operator message.",
                 "Post-failure response."):
        assert text in prompt
    for text in ("Before the valid boundary.", "Failed handoff.", "Partial acknowledgement.", "Queued during the ack.",
                 "Acknowledge briefly."):
        assert text not in prompt


def test_clean_text_neutralizes_native_uploads_and_inline_media(tmp_path):
    from app.native_voice import extract_native_audio_paths, extract_native_voice_paths

    voice = tmp_path / "note.ogg"
    voice.write_bytes(b"synthetic upload")
    tagged = f"[voice: {voice}] [video_note: /clip.mp4 | audio: {voice}] [audio: {voice}]"
    assert extract_native_voice_paths(tagged, tmp_path) == [voice]
    assert extract_native_audio_paths(tagged, tmp_path) == [voice]
    text = (f"Before\n{tagged}\n[voi\x00ce: {voice}]\n[photo: /uploads/p.png]\n"
            f'![alt](/uploads/p.png) <img src="/uploads/p.png">\n'
            f'{{"type":"image","data":"QUJDREVGRw=="}}\n'
            f"data:application/octet-stream;base64,{BODY}\n{BODY}\n"
            + "\n".join(("QUJD" * 18, "REVG" * 18, "R0hJ" * 5 + "==")) + "\nAfter")

    cleaned = recovery.clean_text(text)

    assert cleaned.startswith("Before\n") and cleaned.endswith("\nAfter")
    assert recovery.clean_text(cleaned) == cleaned
    assert not extract_native_voice_paths(cleaned, tmp_path)
    assert not extract_native_audio_paths(cleaned, tmp_path)
    for text in (str(voice), "/uploads/", "data:application/", BODY, "QUJDREVGRw==", "REVG" * 18):
        assert text not in cleaned


@pytest.mark.parametrize("text", [
    "", " \n ", "⚠ request failed (code 413): Maximum request body size 1024 exceeded",
    "HTTP 503 unavailable", "Error: unavailable", '{"error":"unavailable"}',
    "(hub thread ended with status failed without a reply)", "Acknowledged.",
    "[audio: /uploads/clip.ogg]", "界" * 9000, "x " * 13000, "\ud800",
])
def test_validate_rejects_empty_failed_or_oversized_responses(text):
    with pytest.raises(ValueError):
        recovery.validate(text)


def test_validate_accepts_bare_summary_and_cleans_media():
    assert recovery.validate("  Reviewed sample.py. Next run the tests.  ") == (
        "Reviewed sample.py. Next run the tests."
    )
    assert recovery.validate("500 tests passed. [audio: /uploads/sample.ogg]") == (
        "500 tests passed. [media omitted]"
    )


@pytest.fixture
def route(tmp_path, monkeypatch, journal):
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "antigravity")
    monkeypatch.setenv("ORCHESTRA_DISABLED_PROVIDERS_FILE", str(tmp_path / "disabled.json"))
    monkeypatch.setenv("ORCHESTRA_PROVIDER_ACCOUNTS_FILE", str(tmp_path / "accounts.json"))
    monkeypatch.setenv("ORCHESTRA_CLAUDE_PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setenv("ORCHESTRA_HUB_PROJECTS_FILE", str(tmp_path / "projects.json"))
    monkeypatch.delenv("ORCHESTRA_DISABLED_PROVIDERS", raising=False)

    def make(model=LOCAL, **fields):
        return SimpleNamespace(**{
            "model": model, "backend_type": models.execution_backend_for_model(model),
            "scope": str(tmp_path), "cwd": str(tmp_path), **fields,
        })

    return make


def test_authorize_same_supported_route_and_canonical_workspace_scope(route, tmp_path):
    recovery.authorize(route())
    recovery.authorize(route(profile="personal"))
    recovery.authorize(route(GEMINI))
    with pytest.raises(ValueError, match="workspace scope"):
        recovery.authorize(route(HUB))
    recovery.authorize(route(HUB, owned_dirs=["app"]))
    (tmp_path / "projects.json").write_text(json.dumps({str(tmp_path): {"persistent": True}}))
    recovery.authorize(route(HUB))


def test_authorize_checks_linked_checkout_and_ancestor_pins(route, tmp_path):
    base = tmp_path / "base"
    linked = tmp_path / "linked"
    subprocess.run(["git", "init", "-q", str(base)], check=True)
    subprocess.run(["git", "-C", str(base), "worktree", "add", "--orphan", "-b", "sample",
                    str(linked)], check=True, capture_output=True)
    cwd = linked / "child"
    cwd.mkdir()
    alias = tmp_path / "base-alias"
    alias.symlink_to(base)
    source = route(GEMINI, cwd=str(cwd), worktree_path=str(linked))
    recovery.authorize(source)

    (tmp_path / "accounts.json").write_text(json.dumps({"scope_policies": {
        str(alias): {"deny_hub": True},
        str(cwd): {"deny_hub": False},
    }}))

    with pytest.raises(ValueError, match="scope_pinned"):
        recovery.authorize(source)
    recovery.authorize(route(cwd=str(cwd)))


def test_authorize_rejects_unknown_mismatched_and_private_routes(route, tmp_path):
    for session in (route(profile="unverified"), route(GEMINI, backend_type="hub"),
                    route(GEMINI, profile="separate"),
                    route(GEMINI, session_id_history=[{"model": "sample/gemini-4-neon-medium"}]),
                    route(GEMINI, scope="relative"), route(GEMINI, cwd=str(tmp_path / "missing")),
                    route("grok-4.6"), SimpleNamespace(model="unknown", backend_type="hub")):
        with pytest.raises(ValueError):
            recovery.authorize(session)


def test_authorize_rejects_malformed_policy_and_disabled_provider(route, tmp_path):
    (tmp_path / "accounts.json").write_text('{"scope_policies": {}, "scope_policies": {}}')
    with pytest.raises(ValueError, match="policy"):
        recovery.authorize(route(GEMINI))
    (tmp_path / "accounts.json").write_text("{}")
    (tmp_path / "disabled.json").write_text('{"disabled_providers":["hub"]}')
    with pytest.raises(ValueError, match="disabled"):
        recovery.authorize(route(GEMINI))
    recovery.authorize(route())


def test_authorize_checks_registered_account_scope(route, tmp_path):
    model = "sample-account/gemini-4-neon-medium"
    config = tmp_path / "accounts.json"
    config.write_text(json.dumps({"accounts": {"sample-account": {
        "provider": "antigravity", "display_name": "Example", "auth_home": str(tmp_path / "isolated-home"),
        "allowed_scopes": [str(tmp_path)], "proxy_url": "http://127.0.0.1:18881",
        "expected_country": "DE", "models": [{"underlying": "gemini-4-neon-medium"}],
    }}}))
    try:
        assert models.reload_provider_account_models()["models"] == 1
        recovery.authorize(route(model))
        child = tmp_path / "child"
        child.mkdir()
        with pytest.raises(ValueError, match="account"):
            recovery.authorize(route(model, scope=str(child)))
        config.write_text("{}")
        with pytest.raises(ValueError, match="account"):
            recovery.authorize(route(model))
    finally:
        config.write_text("{}")
        provider_accounts.reset_provider_accounts_cache_for_tests()
        models.reload_provider_account_models()
