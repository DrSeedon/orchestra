"""Offline compact observer. Only synthetic sessions and in-memory relay peers."""

import asyncio
import contextvars
import json
import subprocess
import sys
import threading
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app import agentic_compact, compact_shadow as shadow, db, hub_workspace
from app.session import AgentSession
from tests.test_agentic_compact_650 import FINAL, _Backend

FLAG = "ORCHESTRA_COMPACT_SHADOW_ENABLED"
MODEL = "claude-sonnet-5-5[1m]"
FIRST = "chunk_001.md"
USERS = "USER_MESSAGES.md"
CANDIDATES = "EXTRACTED_CANDIDATES.md"
JOURNAL = ((FIRST, "journal"), (USERS, "owner"), (CANDIDATES, "facts"))
SCORE = {"prod": 81, "shadow": 74}


@pytest.fixture
def case(tmp_path, monkeypatch, isolated_hub_env, configured_hub):
    db.init_db()
    config = tmp_path / "accounts.json"
    monkeypatch.setenv("ORCHESTRA_PROVIDER_ACCOUNTS_FILE", str(config))
    monkeypatch.setenv("ORCHESTRA_CLAUDE_PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setenv(FLAG, "1")
    monkeypatch.setattr(hub_workspace, "DATA_DIR", tmp_path / "isolated")
    path = str(tmp_path)
    origin = shadow.Origin(path, path, path, None, MODEL, ())
    args = dict(origin=origin, session_id="sample", journal=JOURNAL, prod_duration_s=7, prod_summary="prod")
    relay = SimpleNamespace(summarize=AsyncMock(return_value="shadow"))
    judge = SimpleNamespace(grade=AsyncMock(return_value=SCORE))
    store = SimpleNamespace(record=Mock())
    for name, peer in [("relay", relay), ("judge", judge), ("store", store)]:
        monkeypatch.setitem(sys.modules, f"app.compact_shadow_{name}", peer)
    return SimpleNamespace(origin=origin, args=args, config=config, relay=relay, judge=judge, store=store)


def deny(config, path):
    config.write_text(json.dumps({"scope_policies": {str(path): {"deny_hub": True}}}))


@pytest.mark.parametrize("flag", [None, "", "0", "true", "yes", " 1", "1\n"])
def test_opt_in_only(case, monkeypatch, flag):
    if flag is None:
        monkeypatch.delenv(FLAG)
    else:
        monkeypatch.setenv(FLAG, flag)
    assert not case.origin.authorize()
    shadow.schedule(**case.args)
    assert shadow._active is None


def test_policy_rechecks_worktree_owner_and_denied_ancestors(case, tmp_path):
    repo = tmp_path / "project"
    linked = tmp_path / "linked"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "worktree", "add", "--orphan", "-b", "sample", str(linked)],
                   check=True)
    alias = tmp_path / "alias"
    alias.symlink_to(repo)
    nested = repo / "sub"
    nested.mkdir()
    assert case.origin.authorize()
    case.config.write_text(json.dumps({"scope_policies": {
        str(alias): {"deny_hub": True}, str(nested): {"deny_hub": False},
    }}))
    for path in (repo, alias, linked, nested):
        for field in ("scope", "repo_path", "cwd", "worktree"):
            assert not replace(case.origin, **{field: str(path)}).authorize()
    assert case.origin.authorize()


@pytest.mark.parametrize("bad", [
    "{", "[]", '{"scope_policies": null}', '{"scope_policie": {}}', '{"accounts": {}, "accounts": {}}',
    '{"scope_policies": {"/example": {"deny_hub": "no"}}}', '{"accounts": {"sample": {}}}',
])
def test_bad_registry_blocks_even_unrelated_scopes(case, bad):
    case.config.write_text(bad)
    assert not case.origin.authorize()


def test_source_and_hub_routes(case, monkeypatch):
    assert case.origin.authorize()
    for model in ("sample/claude-sonnet-5-5", "sample/gpt-6.3-astra", "unknown", ""):
        assert not replace(case.origin, model=model).authorize()
        assert not replace(case.origin, previous_models=(model,)).authorize()
    assert not replace(case.origin, scope="relative").authorize()
    assert not replace(case.origin, cwd="").authorize()
    monkeypatch.setenv("ORCHESTRA_DISABLED_PROVIDERS", "hub")
    assert not case.origin.authorize()


def snapshot(case, **overrides):
    args = dict(scope=case.origin.scope, repo_path=case.origin.repo_path, cwd=case.origin.cwd,
                worktree="", profile="", imported=None, model=MODEL, history=[])
    return shadow.Origin.snapshot(**{**args, **overrides})


def test_history_is_immutable_and_private_or_unknown_origins_are_excluded(case):
    history = [{"model": "sample/gpt-6.3-astra"}]
    original = snapshot(case, history=history)
    history.clear()
    assert not original.authorize()
    assert snapshot(case).authorize()
    for data in ({"history": [{}]}, {"history": ["unknown"]}, {"profile": "sample"},
                 {"imported": "source"}, {"history": [{"model": MODEL, "account_id": "sample"}]}):
        assert snapshot(case, **data) is None


async def run(case, **changes):
    shadow.schedule(**{**case.args, **changes})
    await asyncio.wait_for(shadow._active, 3)


@pytest.mark.asyncio
async def test_single_slot_clean_context_sanitized_egress_and_store(case, monkeypatch):
    marker = contextvars.ContextVar("session_marker", default=None)
    marker.set("inherited")
    loop_thread = threading.get_ident()
    seen = []
    secret = "abcdefghijklmno" + "1234"
    monkeypatch.setenv("SAMPLE_TOKEN", secret)
    raw = f"password={secret} and Bearer {secret}"
    files = tuple((name, value + " " + raw) for name, value in JOURNAL)

    async def summarize(sent, *, authorize):
        seen.append((marker.get(), await asyncio.to_thread(authorize), sent.copy()))
        sent.clear()
        return "reply " + raw

    async def grade(prod, candidate, *, authorize):
        seen.append((marker.get(), await asyncio.to_thread(authorize), prod, candidate))
        return SCORE

    case.relay.summarize.side_effect = summarize
    case.judge.grade.side_effect = grade
    case.store.record.side_effect = lambda **kw: seen.append((threading.get_ident(), kw))
    shadow.schedule(**{**case.args, "journal": files, "prod_summary": "production " + raw})
    task = shadow._active
    shadow.schedule(**case.args)
    assert shadow._active is task
    await asyncio.wait_for(task, 3)
    assert len(seen) == 3 and seen[0][:2] == seen[1][:2] == (None, True)
    assert secret not in repr(seen) and secret[-4:] not in repr(seen)
    assert "journal" not in repr(seen[1]) and "production" not in repr(seen[0])
    thread, stored = seen[-1]
    assert thread != loop_thread
    assert stored["files"] == seen[0][2] and set(stored["files"]) == dict(JOURNAL).keys()
    assert seen[1][2:] == (stored["prod_summary"], stored["shadow_summary"])
    assert stored["astra"] == SCORE and stored["shadow_error"] is None
    assert shadow._active is None


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["fail", "timeout", "judge_fail", "judge_timeout", "bad_score", "store"])
async def test_best_effort_failures_and_deadlines(case, monkeypatch, caplog, mode):
    message = "private detail must never be logged"
    failure = RuntimeError(message)

    async def slow(*args, **kwargs):
        await asyncio.Event().wait()

    if mode == "fail":
        case.relay.summarize.side_effect = failure
    elif mode == "timeout":
        monkeypatch.setattr(shadow, "_SUMMARY_SECONDS", 0.25)
        case.relay.summarize.side_effect = slow
    elif mode == "judge_fail":
        case.judge.grade.side_effect = failure
    elif mode == "judge_timeout":
        monkeypatch.setattr(shadow, "_JUDGE_SECONDS", 0.25)
        case.judge.grade.side_effect = slow
    elif mode == "bad_score":
        case.judge.grade.return_value = {"prod": True, "shadow": 2}
    else:
        case.store.record.side_effect = failure
    await run(case)
    record = case.store.record.call_args.kwargs
    assert message not in repr(record) + caplog.text
    if mode in {"fail", "timeout"}:
        assert record["shadow_summary"] is None and record["astra"] is None
        assert record["shadow_error"] == ("timeout" if mode == "timeout" else "failed")
        case.judge.grade.assert_not_awaited()
    else:
        assert record["shadow_summary"] == "shadow" and record["shadow_error"] is None
        assert record["astra"] == (SCORE if mode == "store" else None)


@pytest.mark.asyncio
async def test_revocation_before_egress_and_store(case):
    async def revoked(files, *, authorize):
        deny(case.config, case.origin.scope)
        assert not await asyncio.to_thread(authorize)
        raise ValueError

    case.relay.summarize.side_effect = revoked
    await run(case)
    case.relay.summarize.assert_awaited_once()
    await run(case)
    case.relay.summarize.assert_awaited_once()
    case.judge.grade.assert_not_awaited()
    case.store.record.assert_not_called()


@pytest.mark.asyncio
async def test_fail_closed_before_dispatch(case, monkeypatch):
    forbidden = Mock(side_effect=RuntimeError("unavailable"))
    monkeypatch.setattr(hub_workspace, "known_secret_values", forbidden)
    await run(case, journal=((FIRST, "ü" * (2 * 1024 * 1024 + 1)), *JOURNAL[1:]))
    forbidden.assert_not_called()
    await run(case)
    forbidden.assert_called_once()
    case.relay.summarize.assert_not_awaited()
    case.store.record.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", [
    "ok", "fail", "long", "stop", "disabled", "off", "ack_failed", "ack_stop", "ack_oversized", "hook_failed",
])
async def test_compact_only_after_ack_uses_original_journal(case, monkeypatch, tmp_path, mode):
    monkeypatch.setenv("AGENTIC_COMPACT_ENABLED", "0" if mode == "disabled" else "1")
    if mode == "off":
        monkeypatch.delenv(FLAG)
    if mode == "long":
        monkeypatch.setenv("AGENTIC_COMPACT_MAX_CHARS", "10")
    monkeypatch.setattr("app.session._claude_subscription_limit_active", lambda: False)
    monkeypatch.setattr("app.session._preserved_tail", lambda *a, **k: "")
    segment = Mock(return_value=[dict(id=1, ts="2026-01-01", type="user_message", content="original text")])
    monkeypatch.setattr(db, "get_compact_segment", segment)
    session = AgentSession("sample", "worker", str(tmp_path), str(tmp_path), model=MODEL)
    session._persist = session._log = session._wake_durable_message_deliveries = Mock()
    session._drain_persist = AsyncMock()
    schedule = Mock(wraps=shadow.schedule)
    if mode == "hook_failed":
        schedule.side_effect = RuntimeError("private hook detail")
    monkeypatch.setattr(shadow, "schedule", schedule)

    def audit():
        if mode == "stop":
            session._turn_start_cancel_gen += 1
        for path in agentic_compact.sandbox_root().glob("*/journal/*.md"):
            path.write_text("changed by audit")

    backend = _Backend(tmp_path, mode=mode, on_audit_end=audit)
    session._make_backend = Mock(return_value=backend)

    async def ensure_backend(**kwargs):
        assert not schedule.called
        assert not list(agentic_compact.sandbox_root().glob("*/journal"))
        if mode == "ack_stop":
            session._turn_start_cancel_gen += 1
        if mode in {"ack_failed", "ack_oversized"}:
            session._last_turn_ok = False
        if mode == "ack_oversized":
            session._last_stop_reason = "request_too_large"
        asyncio.get_running_loop().call_soon(session._compact_ack_event.set)
        return backend

    session._ensure_backend = ensure_backend
    result = await session.compact()
    if mode in {"ok", "hook_failed", "off"}:
        assert result["summary"] == session.last_summary == FINAL
        assert result["ok"] is True and "shadow" not in result
    if mode == "ok":
        schedule.assert_called_once()
        await asyncio.wait_for(shadow._active, 3)
        segment.assert_called_once_with(session.id)
        record = case.store.record.call_args.kwargs
        assert record["prod_summary"] == FINAL and record["session_id"] == session.id
        assert "original text" in record["files"][FIRST]
        assert "changed by audit" not in repr(record["files"])
        assert FINAL in backend.sent[-1] and "shadow" not in backend.sent[-1]
    elif mode == "hook_failed":
        schedule.assert_called_once()
    else:
        schedule.assert_not_called()


@pytest.mark.asyncio
async def test_nested_denied_content_and_denied_profile_are_never_dispatched(case, tmp_path):
    other = tmp_path / "excluded"
    other.mkdir()
    deny(case.config, other)
    assert case.origin.authorize()
    await run(case, journal=(*JOURNAL[:2], (CANDIDATES, f"found {other}/file")))
    await run(case, prod_summary=f"see {other}/file")
    await run(case, origin=replace(case.origin, previous_models=("sample/claude-sonnet-5-5",)))
    case.relay.summarize.assert_not_awaited()
    case.judge.grade.assert_not_awaited()
    case.store.record.assert_not_called()


@pytest.mark.asyncio
async def test_judge_callback_and_store_recheck_after_shadow(case):
    async def grade(prod, candidate, *, authorize):
        deny(case.config, case.origin.scope)
        assert not await asyncio.to_thread(authorize)
        return SCORE

    case.judge.grade.side_effect = grade
    await run(case)
    case.judge.grade.assert_awaited_once()
    case.store.record.assert_not_called()


@pytest.mark.asyncio
async def test_named_secrets_shapes_and_incomplete_private_material(case):
    value = "synthetic" + "1234567890"
    shaped = "ghp_" + "Z" * 36
    await run(case, journal=((FIRST, f"API_KEY={value}\n{shaped}"), *JOURNAL[1:]),
              prod_summary=f"Bearer {value}")
    for sink in (case.relay.summarize, case.judge.grade, case.store.record):
        assert sink.call_count == 1
        assert value[-4:] not in repr(sink.call_args) and shaped not in repr(sink.call_args)
    await run(case, journal=((FIRST, "-----BEGIN PRIVATE KEY-----\npartial"), *JOURNAL[1:]))
    case.relay.summarize.assert_awaited_once()
    case.store.record.assert_called_once()


@pytest.mark.asyncio
async def test_candidate_cannot_reintroduce_a_detached_secret(case):
    value = "a1b2c3d4" * 4
    await run(case, journal=((FIRST, f"password={value}"), (USERS, "owner"), (CANDIDATES, value)))
    files = case.relay.summarize.call_args.args[0]
    assert value not in repr(files)
    assert files[CANDIDATES] == "[redacted]"


@pytest.mark.asyncio
async def test_cancelled_observer_keeps_slot_until_sync_store_has_exited(case):
    entered = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()

    def hold(**kwargs):
        loop.call_soon_threadsafe(entered.set)
        release.wait(3)

    case.store.record.side_effect = hold
    shadow.schedule(**case.args)
    task = shadow._active
    try:
        await asyncio.wait_for(entered.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        shadow.schedule(**case.args)
        assert shadow._active is None
    finally:
        release.set()
    if shadow._pending is not None:
        await shadow._pending
    assert shadow._pending is None
