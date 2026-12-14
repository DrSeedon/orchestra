"""Offline Antigravity readiness, account isolation and retired login contracts."""

import asyncio
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
from unittest.mock import AsyncMock

import pytest

from app import antigravity_acp as acp
from app import antigravity_auth as auth
from app import backend_antigravity as agy
from app import db, models, provider_safety
from app.runtime_registry import BackendBuildContext, RuntimeReadinessContext, build_backend, get_runtime
from tests.test_antigravity_acp import stand, turn as stdio_turn
from tests.test_antigravity_turn_health import ending, offline_acp, result, turn


ROOT = Path(__file__).resolve().parents[1]
LOGIN_SCRIPT = ROOT / "scripts/antigravity-login.sh"
RUNBOOK = ROOT / "docs/antigravity-runtime.md"
ACP_TOKEN = ".gemini/antigravity-acp/antigravity-oauth-token"
MODEL = "gemini-4-carbon-medium"


def _token_file(home, relative_path, text):
    token = home / relative_path
    token.parent.mkdir(parents=True)
    token.write_text(text, encoding="utf-8")
    token.chmod(0o600)
    return token


@pytest.mark.parametrize("existing_store", ["absent", "legacy", "acp", "both"])
def test_retired_login_refuses_before_launch_or_credential_changes(tmp_path, existing_store):
    fake = tmp_path / "fake-agy"
    marker = tmp_path / "launched"
    fake.write_text(f'#!/bin/sh\ntouch "{marker}"\n', encoding="utf-8")
    fake.chmod(0o700)
    auth_home = tmp_path / "auth"
    tokens = {}
    if existing_store in {"legacy", "both"}:
        tokens["legacy"] = _token_file(auth_home, auth.TOKEN_RELATIVE_PATH, "legacy-opaque")
    if existing_store in {"acp", "both"}:
        tokens["acp"] = _token_file(auth_home, ACP_TOKEN, "acp-opaque")
    before = {token: (token.read_bytes(), token.stat().st_ino) for token in tokens.values()}

    # The shell wrapper delegates to this module using the checkout's virtualenv.
    assert "-m app.antigravity_auth" in LOGIN_SCRIPT.read_text(encoding="utf-8")
    completed = subprocess.run(
        [sys.executable, "-m", "app.antigravity_auth", "--agy-bin", str(fake), "--auth-home", str(auth_home)],
        cwd=ROOT, env={"HOME": str(tmp_path), "PATH": os.defpath, "ORCHESTRA_ACP_OFFLINE": "1"},
        text=True, capture_output=True, check=False, timeout=5,
    )

    assert completed.returncode == 1
    assert "no executable started" in completed.stderr
    assert not marker.exists()
    assert auth_home.exists() is bool(before)
    assert {path for path in auth_home.rglob("*") if path.is_file()} == set(before)
    for token, (content, inode) in before.items():
        assert token.read_bytes() == content
        assert token.stat().st_ino == inode
        assert stat.S_IMODE(token.stat().st_mode) == 0o600
    assert not list(tmp_path.glob(".antigravity-login.*"))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "state,credentials_ready,catalog_ready",
    [
        ("ready", True, True),
        ("missing-token", False, False),
        ("legacy-token-only", False, False),
        ("cold-catalog", True, False),
        ("missing-model", True, False),
        ("permanent-failure", False, False),
        ("disabled", False, False),
    ],
)
async def test_runtime_readiness_is_passive_and_uses_the_canonical_acp_store(
    tmp_path, monkeypatch, offline_acp, state, credentials_ready, catalog_ready,
):
    home = agy.ANTIGRAVITY_AUTH_HOME
    token = home / ACP_TOKEN
    if state == "legacy-token-only":
        _token_file(home, auth.TOKEN_RELATIVE_PATH, "legacy-opaque")
    elif state != "missing-token":
        _token_file(home, ACP_TOKEN, "acp-opaque")
    owner = None
    if state in {"ready", "missing-model", "permanent-failure", "disabled"}:
        owner = acp.get_profile(home)
        advertised = "gemini-4-argon-medium" if state == "missing-model" else MODEL
        owner.remember_model_state("cached", {
            "models": {"currentModelId": advertised, "availableModels": [{"modelId": advertised}]},
        })
        if state == "permanent-failure":
            owner.failure = "Confirmed account disabled"
            owner._permanent_failure = True

    monkeypatch.setattr(models, "is_provider_disabled", lambda name: name == "antigravity" and state == "disabled")
    open_path = Path.open

    def guard_token_read(path, *args, **kwargs):
        if path.name == token.name:
            pytest.fail("Readiness tried to open a credential file")
        return open_path(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guard_token_read)
    request = AsyncMock(side_effect=AssertionError("Readiness tried to query the ACP peer"))
    monkeypatch.setattr(acp.AcpProfile, "request", request)
    runtime = get_runtime("antigravity")
    assert runtime.catalog_mode == "live"
    readiness = await runtime.readiness(RuntimeReadinessContext(model=f"antigravity/{MODEL}"))
    assert readiness.credentials_ready is credentials_ready
    assert readiness.catalog_ready is catalog_ready
    assert acp.cached_profile(home) is owner
    acp.AcpProfile.start.assert_not_awaited()
    request.assert_not_awaited()
    provider_safety.verify_provider_egress.assert_not_awaited()


def test_t3_auth_generation_is_derived_from_one_atomically_promoted_token(
    tmp_path,
    monkeypatch,
):
    auth_home = tmp_path / "auth"
    token_path = _token_file(auth_home, auth.TOKEN_RELATIVE_PATH, "old-token-not-real")
    staged_token = tmp_path / "staged-token"
    staged_token.write_text("new-token-not-real", encoding="utf-8")
    staged_token.chmod(0o600)
    real_replace = os.replace
    replace_calls = []

    def recording_replace(source, destination):
        replace_calls.append((Path(source), Path(destination)))
        return real_replace(source, destination)

    monkeypatch.setattr(auth.os, "replace", recording_replace)

    old_snapshot = auth.read_auth_snapshot(auth_home)
    generation = auth.promote_staged_token(auth_home, staged_token)
    new_snapshot = auth.read_auth_snapshot(auth_home)

    assert old_snapshot.token == b"old-token-not-real"
    assert old_snapshot.generation == hashlib.sha256(old_snapshot.token).hexdigest()
    assert generation == hashlib.sha256(b"new-token-not-real").hexdigest()
    assert new_snapshot.token == b"new-token-not-real"
    assert new_snapshot.generation == generation
    assert token_path.read_bytes() == new_snapshot.token
    assert stat.S_IMODE(token_path.stat().st_mode) == 0o600
    assert replace_calls == [(staged_token, token_path)]
    assert not staged_token.exists()
    assert not (token_path.parent / "orchestra-auth-generation").exists()


def _context(tmp_path, *, resume=None):
    return BackendBuildContext(
        model=f"antigravity/{MODEL}",
        provider="google-antigravity",
        cwd=str(tmp_path),
        system_prompt="SYSTEM",
        resume_session_id=resume,
        mcp_servers={},
        is_orchestrator=False,
        scope=str(tmp_path),
        pipeline="default",
        role="worker",
        profile="",
        effort=None,
        context_limit=128_000,
    )


@pytest.mark.asyncio
async def test_account_profile_change_refuses_foreign_conversation_and_allows_explicit_new_session(
    tmp_path, monkeypatch, offline_acp,
):
    db.init_db()
    old_home = agy.ANTIGRAVITY_AUTH_HOME
    new_home = tmp_path / "second-profile"
    old_token = _token_file(old_home, ACP_TOKEN, "account-one-opaque")
    new_token = _token_file(new_home, ACP_TOKEN, "account-two-opaque")
    worker_id = "same-orchestra-worker"
    first = build_backend("antigravity", _context(tmp_path))
    first.app_session_id = worker_id
    first_events, first_calls = await turn(first, monkeypatch, result(), conversation="old-account-conversation")
    assert ending(first_events).metadata["ok"] is True
    assert [method for method, _ in first_calls] == ["session/new", "session/prompt"]
    assert first.session_id == "old-account-conversation"

    monkeypatch.setattr(agy, "ANTIGRAVITY_AUTH_HOME", new_home)
    stale = build_backend("antigravity", _context(tmp_path, resume=first.session_id))
    stale.app_session_id = worker_id
    stale_events, stale_calls = await turn(stale, monkeypatch, result())
    assert ending(stale_events).metadata["ok"] is False
    assert not stale_calls, "a foreign native ID must never reach the new account's peer"

    second = build_backend("antigravity", _context(tmp_path))
    second.app_session_id = worker_id
    second_events, second_calls = await turn(second, monkeypatch, result(), conversation="new-account-conversation")
    assert [method for method, _ in second_calls] == ["session/new", "session/prompt"]
    assert second.home == new_home and first.home == old_home
    assert second._owner.epoch != first._owner.epoch
    assert second.app_session_id == first.app_session_id == worker_id
    assert second.session_id != first.session_id
    end = ending(second_events)
    assert end.metadata["ok"] is True
    assert end.metadata["session_id"] == second.session_id
    assert old_token.read_text() == "account-one-opaque"
    assert new_token.read_text() == "account-two-opaque"


@pytest.mark.asyncio
@pytest.mark.parametrize("refusal,model_error,diagnostic", [
    ("RPC_AUTH", "protocol", "ACP RPC rejected; operator recovery required"),
    ("BAN_ROOT", "credentials", "ACP account disabled; operator recovery required"),
])
async def test_post_admission_auth_loss_is_terminal_visible_and_never_retried(
    stand, tmp_path, monkeypatch, refusal, model_error, diagnostic,
):
    db.init_db()
    monkeypatch.setattr(provider_safety, "_tripped_incidents_mem", set())
    latch = tmp_path / "disabled.json"
    monkeypatch.setenv("ORCHESTRA_DISABLED_PROVIDERS_FILE", str(latch))
    monkeypatch.setenv("ORCHESTRA_DISABLED_PROVIDERS", "")
    backend = stand.backend()
    assert ending(await stdio_turn(backend, "before auth loss")).metadata["ok"] is True

    events = await asyncio.wait_for(stdio_turn(backend, refusal), timeout=3)
    errors = [event for event in events if event.type == "error"]
    assert [event.content for event in errors] == [f"Antigravity ACP failure: {diagnostic}"]
    end = ending(events)
    assert end.metadata["ok"] is False
    assert end.metadata["model_error"] == model_error
    assert end.metadata["stop_reason"] == "error"
    methods = Counter(row["method"] for row in stand.trace())
    assert methods["spawn"] == methods["authenticate"] == 1
    assert methods["session/prompt"] == 2
    assert backend._owner._permanent_failure is (refusal == "BAN_ROOT")
    if refusal == "BAN_ROOT":
        assert "antigravity" in json.loads(latch.read_text())["disabled_providers"]
    else:
        assert not latch.exists()


def test_runtime_runbook_documents_passive_credentials_and_has_no_api_key_path():
    text = RUNBOOK.read_text(encoding="utf-8")
    for anchor in (
        "never run\nversion/models/quota commands",
        "--app-data-dir antigravity-acp",
        "credential-file presence",
        "useG1Credits: false",
        "useAiCredits:\nfalse",
        "scripts/antigravity-login.sh",
        "refuses before launching a CLI",
    ):
        assert anchor in text
    assert "API_KEY" not in text
    assert "GEMINI_API_KEY" not in text
