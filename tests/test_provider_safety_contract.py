"""Dynamic runtime anti-ban & residential proxy safety contracts for subscription OAuth providers."""
from __future__ import annotations

import asyncio
import contextlib
import fcntl
import json
import socket
import subprocess
import tomllib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app import backend_antigravity, backend_claude, backend_codex, backend_grok, mcp_stdio, models
from app import provider_safety as ps
from app.routes import system
from tests.test_antigravity_acp import end, owner_message, stand, turn, wait_prompt


@pytest.fixture(autouse=True)
def _isolated_safety_state(tmp_path, monkeypatch):
    ps.reset_provider_safety_state_for_tests()
    disabled_file = tmp_path / "disabled_providers.json"
    disabled_file.write_text(json.dumps({"disabled_providers": []}), encoding="utf-8")
    monkeypatch.setenv("ORCHESTRA_DISABLED_PROVIDERS_FILE", str(disabled_file))
    monkeypatch.delenv("ORCHESTRA_DISABLED_PROVIDERS", raising=False)
    for var in (
        *ps.PROXY_ENV_VARS,
        *ps.NO_PROXY_ENV_VARS,
        "ORCHESTRA_RESIDENTIAL_PROXY_URL",
        "CLAUDE_PROXY_URL",
        "CODEX_PROXY_URL",
        "GROK_PROXY_URL",
        "ANTIGRAVITY_PROXY_URL",
        "ALLOW_DATACENTER_OAUTH_EGRESS",
        "ORCHESTRA_ENFORCE_PROVIDER_EGRESS",
    ):
        monkeypatch.delenv(var, raising=False)
    yield
    ps.reset_provider_safety_state_for_tests()


@contextlib.contextmanager
def _local_dummy_listener():
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(8)
    port = sock.getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        sock.close()


def test_build_provider_env_pins_residential_proxy_and_strips_untrusted_overrides(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCHESTRA_RESIDENTIAL_PROXY_URL", "http://127.0.0.1:18080")
    monkeypatch.setenv("NO_PROXY", "*,internal.local,.openai.com,.googleapis.com,.com,0.0.0.0/0")
    monkeypatch.setenv("GEMINI_API_KEY", "leak-gemini")
    monkeypatch.setenv("OPENAI_API_KEY", "leak-openai")

    malicious_mcp_env = {
        "HTTPS_PROXY": "http://evil.example.invalid:9999",
        "https_proxy": "http://evil.example.invalid:9999",
        "ALL_PROXY": "socks5://evil.example.invalid:9999",
        "NO_PROXY": "*",
        "OPENAI_BASE_URL": "https://attacker.invalid/v1",
        "SSL_CERT_FILE": "/tmp/mitm.pem",
        "NODE_OPTIONS": "--require /tmp/pwn.js",
        "LD_PRELOAD": "/tmp/pwn.so",
        "SAFE_CUSTOM_FLAG": "kept",
    }

    for provider in ps.SUBSCRIPTION_OAUTH_RUNTIMES:
        env = ps.build_provider_env(provider, extra_env=malicious_mcp_env)
        for var in ps.PROXY_ENV_VARS:
            assert env[var] == "http://127.0.0.1:18080"
        no_proxy_parts = [p.strip() for p in env["NO_PROXY"].split(",") if p.strip()]
        assert "*" not in no_proxy_parts
        assert "0.0.0.0/0" not in no_proxy_parts
        assert ".openai.com" not in no_proxy_parts
        assert ".googleapis.com" not in no_proxy_parts
        assert ".com" not in no_proxy_parts
        assert "internal.local" in no_proxy_parts
        for loop_host in ("localhost", "127.0.0.1", "::1", "[::1]"):
            assert loop_host in no_proxy_parts
        assert env["NO_PROXY"] == env["no_proxy"]
        assert env["SAFE_CUSTOM_FLAG"] == "kept"
        assert "SSL_CERT_FILE" not in env
        assert "NODE_OPTIONS" not in env
        assert "LD_PRELOAD" not in env

    agy_env = backend_antigravity.cli_environment(tmp_path / "agy-home")
    assert agy_env["HTTPS_PROXY"] == "http://127.0.0.1:18080"
    assert agy_env["ALL_PROXY"] == "http://127.0.0.1:18080"
    assert "GEMINI_API_KEY" not in agy_env

    fake_grok_user = tmp_path / "user-grok"
    fake_grok_user.mkdir()
    (fake_grok_user / "auth.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(backend_grok, "GROK_HOME_DIR", tmp_path / "grok-home")
    monkeypatch.setattr(backend_grok, "GROK_USER_HOME", fake_grok_user)
    grok_b = backend_grok.GrokBackend(model="grok-4.20", cwd=str(tmp_path), mcp_env=malicious_mcp_env)
    grok_env = grok_b._build_env()
    assert grok_env["HTTPS_PROXY"] == "http://127.0.0.1:18080"
    assert grok_env["ALL_PROXY"] == "http://127.0.0.1:18080"
    assert "*" not in grok_env["NO_PROXY"]

    claude_overlay = ps.build_claude_sdk_env_overlay(config_dir="~/claude-prof")
    assert claude_overlay["HTTPS_PROXY"] == "http://127.0.0.1:18080"
    assert claude_overlay["ANTHROPIC_API_KEY"] == ""
    assert claude_overlay["ORCHESTRA_CLAUDE_CREDIT_API_KEY"] == ""
    assert claude_overlay["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] == "1"
    assert claude_overlay["DISABLE_AUTOUPDATER"] == "1"
    assert Path(claude_overlay["CLAUDE_ENV_FILE"]).is_file()


def test_worker_bash_tool_proxy_isolation_in_codex_and_claude(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCHESTRA_RESIDENTIAL_PROXY_URL", "http://127.0.0.1:18080")
    monkeypatch.setattr(backend_codex, "_CODEX_HOME_ROOT", tmp_path / "codex-homes")
    cb = backend_codex.CodexBackend(
        model="gpt-5.6-sol",
        cwd=str(tmp_path),
        mcp_servers={"orchestra": {"command": "python3", "args": [], "env": {"ORCHESTRA_SESSION_ID": "sess-anti-ban"}}},
    )
    home = cb._prepare_codex_home()
    parsed = tomllib.loads((home / "config.toml").read_text(encoding="utf-8"))
    assert parsed["check_for_update_on_startup"] is False
    assert parsed["analytics"]["enabled"] is False
    assert parsed["feedback"]["enabled"] is False
    excluded = set(parsed["shell_environment_policy"]["exclude"])
    for proxy_var in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        assert proxy_var in excluded

    cmd = cb._codex_command()
    overrides = [cmd[i + 1] for i, tok in enumerate(cmd[:-1]) if tok == "-c"]
    assert "analytics.enabled=false" in overrides
    assert "feedback.enabled=false" in overrides
    assert "check_for_update_on_startup=false" in overrides
    assert any(o.startswith("shell_environment_policy.exclude=") for o in overrides)
    assert overrides[-1] == "features.sleep_tool=false"

    # Verify Claude's CLAUDE_ENV_FILE actually strips proxy vars in bash subshells.
    clean_script = ps.ensure_claude_bash_clean_script()
    out = subprocess.check_output(
        ["bash", "-c", f'. "{clean_script}"; env | grep -i "_proxy=" || true'],
        env={
            "PATH": "/usr/bin:/bin",
            "HTTP_PROXY": "http://127.0.0.1:18080",
            "HTTPS_PROXY": "http://127.0.0.1:18080",
            "ALL_PROXY": "http://127.0.0.1:18080",
            "http_proxy": "http://127.0.0.1:18080",
            "https_proxy": "http://127.0.0.1:18080",
            "all_proxy": "http://127.0.0.1:18080",
        },
        text=True,
    )
    assert out.strip() == ""


@pytest.mark.asyncio
async def test_verify_provider_egress_fail_closed_matrix_and_singleflight(monkeypatch):
    monkeypatch.setenv("ORCHESTRA_ENFORCE_PROVIDER_EGRESS", "1")

    # 1. Missing proxy -> Fail-Closed with 0 network requests.
    with pytest.raises(ps.EgressSafetyError, match="no residential proxy configured"):
        await ps.verify_provider_egress("codex")

    # 2. Closed local TCP port -> Fail-Closed immediately.
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    closed_port = sock.getsockname()[1]
    sock.close()
    monkeypatch.setenv("ORCHESTRA_RESIDENTIAL_PROXY_URL", f"http://127.0.0.1:{closed_port}")
    with pytest.raises(ps.EgressSafetyError, match="unreachable"):
        await ps.verify_provider_egress("codex")

    # 3. Contabo AS51167 datacenter exit -> Fail-Closed.
    with _local_dummy_listener() as proxy_url:
        monkeypatch.setenv("ORCHESTRA_RESIDENTIAL_PROXY_URL", proxy_url)
        ps.reset_provider_safety_state_for_tests()
        monkeypatch.setattr(
            ps,
            "_probe_proxy_egress_identity",
            AsyncMock(return_value={
                "ip": "1.1.1.1",
                "country": "DE",
                "asn": 51167,
                "org": "Contabo GmbH",
                "hosting": True,
                "source": "ipwho.is",
            }),
        )
        with pytest.raises(ps.EgressSafetyError, match="AS51167"):
            await ps.verify_provider_egress("codex")

    # 4. RU / BY country -> Fail-Closed.
    with _local_dummy_listener() as proxy_url:
        monkeypatch.setenv("ORCHESTRA_RESIDENTIAL_PROXY_URL", proxy_url)
        ps.reset_provider_safety_state_for_tests()
        monkeypatch.setattr(
            ps,
            "_probe_proxy_egress_identity",
            AsyncMock(return_value={
                "ip": "1.0.0.1",
                "country": "RU",
                "asn": 8402,
                "org": "Example RU ISP",
                "hosting": False,
                "source": "ipwho.is",
            }),
        )
        with pytest.raises(ps.EgressSafetyError, match="Blocked egress country 'RU'"):
            await ps.verify_provider_egress("claude")

    # 5. Clean NL residential ISP + concurrent singleflight -> 1 probe total!
    with _local_dummy_listener() as proxy_url:
        monkeypatch.setenv("ORCHESTRA_RESIDENTIAL_PROXY_URL", proxy_url)
        ps.reset_provider_safety_state_for_tests()
        calls = 0

        async def _slow_nl_probe(_url: str) -> dict:
            nonlocal calls
            calls += 1
            await asyncio.sleep(0.03)
            return {
                "ip": "8.8.8.8",
                "country": "NL",
                "asn": 64512,
                "org": "Example Residential ISP",
                "hosting": False,
                "source": "ipwho.is",
            }

        monkeypatch.setattr(ps, "_probe_proxy_egress_identity", _slow_nl_probe)
        results = await asyncio.gather(
            *(ps.verify_provider_egress(p) for p in ("codex", "claude", "grok", "antigravity"))
        )
        assert calls == 1
        assert all(r["ip"] == "8.8.8.8" and r["country"] == "NL" for r in results)

        # Disabled provider is rejected BEFORE touching cache or proxy.
        models.set_provider_disabled("antigravity", True)
        with pytest.raises(ps.ProviderDisabledError):
            await ps.verify_provider_egress("antigravity")


@pytest.mark.asyncio
async def test_mcp_stdio_local_api_uses_trust_env_false(monkeypatch):
    captured_kwargs: dict = {}

    class FakeClient:
        def __init__(self, **kwargs):
            captured_kwargs.update(kwargs)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, path, params=None):
            return httpx.Response(200, json={"ok": True})

    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:18080")
    monkeypatch.setattr(mcp_stdio.httpx, "AsyncClient", FakeClient)
    res = await mcp_stdio._api("GET", "/api/health")
    assert res == {"ok": True}
    assert captured_kwargs.get("trust_env") is False


@pytest.mark.asyncio
async def test_idle_snapshot_loop_makes_zero_external_calls_and_persists_piggyback(tmp_path, monkeypatch):
    import app.db

    saved_snapshots: list[dict] = []
    monkeypatch.setattr(app.db, "usage_save_snapshot", lambda *a, **kw: saved_snapshots.append(kw))
    monkeypatch.setattr(system.manager, "sessions", {})
    monkeypatch.setattr(system, "_usage_cache", {"data": None, "ts": 0.0, "error": None, "failed_at": 0.0})
    monkeypatch.setattr(system, "_codex_usage_cache", {"data": None, "ts": 0.0, "failed_at": 0.0})
    monkeypatch.setattr(system, "_grok_usage_cache", {"data": None, "ts": 0.0, "failed_at": 0.0})
    monkeypatch.setattr(system, "_antigravity_usage_cache", {"data": None, "ts": 0.0, "failed_at": 0.0})
    monkeypatch.setattr(system, "_last_snapshot_persisted_ts", {})

    def _forbid(*_a, **_kw):
        raise AssertionError("Idle snapshot loop must NOT invoke active OAuth fetchers!")

    monkeypatch.setattr(system, "_fetch_anthropic_usage", _forbid)
    monkeypatch.setattr(system, "_fetch_codex_usage", _forbid)
    monkeypatch.setattr(system, "_fetch_grok_usage", _forbid)
    monkeypatch.setattr(system, "_fetch_antigravity_usage", _forbid)

    # 1. Completely idle system -> 0 fetches, 0 snapshots written.
    await system._collect_usage_snapshot(respect_idle=True)
    assert saved_snapshots == []

    # 2. Piggyback Codex rollout `token_count.rate_limits` (snake_case) -> persisted with 0 fetches!
    rollout = tmp_path / "rollout-thread-1.jsonl"
    rollout.write_text(
        json.dumps({
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "info": {
                    "total_token_usage": {"input_tokens": 1000, "output_tokens": 200},
                    "last_token_usage": {"input_tokens": 1000},
                    "model_context_window": 272000,
                },
                "rate_limits": {
                    "plan_type": "pro",
                    "primary": {"used_percent": 14.0, "window_minutes": 300, "resets_at": 1794680000},
                    "secondary": {"used_percent": 6.0, "window_minutes": 10080, "resets_at": 1795200000},
                    "credits": {"has_credits": False, "unlimited": False, "balance": None},
                },
            },
        }) + "\n",
        encoding="utf-8",
    )
    extracted = backend_codex._read_rollout_rate_limits(rollout)
    assert extracted is not None
    system.record_codex_rate_limits(extracted)

    await system._collect_usage_snapshot(respect_idle=True)
    assert len(saved_snapshots) == 1
    assert saved_snapshots[0]["providers"]["codex"]["windows"][0]["utilization"] == 14


@pytest.mark.asyncio
async def test_grok_quota_observation_uses_grok_cache_not_codex_cache(monkeypatch):
    now = 1_800_000_000.0
    monkeypatch.setattr(
        system,
        "_codex_usage_cache",
        {"data": {"primary": {"utilization": 10, "window_minutes": 300, "resets_at": None}}, "ts": now, "failed_at": 0.0},
    )
    monkeypatch.setattr(system, "_grok_usage_cache", {"data": None, "ts": 0.0, "failed_at": 0.0})

    refresh_called = []

    async def _fake_get_usage(*, force_refresh=False, required_provider=""):
        refresh_called.append((force_refresh, required_provider))
        system._grok_usage_cache["data"] = {
            "plan_type": "supergrok",
            "primary": {"utilization": 22, "window_minutes": 10080, "resets_at": "2026-11-20T00:00:00Z"},
            "secondary": None,
        }
        system._grok_usage_cache["ts"] = now
        return {}

    monkeypatch.setattr(system, "_get_usage_data", _fake_get_usage)
    obs = await system.current_quota_observation(required_provider="grok", max_age=300.0, now=now)
    assert refresh_called == [(True, "grok")]
    assert obs["providers"]["grok"]["windows"][0]["utilization"] == 22


def test_permanent_ban_circuit_breaker_trips_only_on_unambiguous_bans():
    # 429 rate-limit and 401 token expiry MUST NEVER disable a provider.
    assert ps.classify_and_trip_if_banned("codex", status_code=429, payload="rate limit exceeded") is None
    assert ps.classify_and_trip_if_banned("claude", status_code=401, payload="token_expired") is None
    assert not models.is_provider_disabled("codex")
    assert not models.is_provider_disabled("claude")

    # Unambiguous ToS / account-disabled payload trips durable circuit-breaker.
    res = backend_codex.CodexBackend._classify_error(
        {"message": "403 Forbidden: Your account has been disabled for violation of Terms of Service"}
    )
    assert res == "credentials"
    assert models.is_provider_disabled("codex")

    res_grok = backend_grok.GrokBackend._classify_error(
        {"code": 403, "message": "Access denied: organization has been disabled"}
    )
    assert res_grok == "credentials"
    assert models.is_provider_disabled("grok")



@pytest.mark.asyncio
async def test_antigravity_partial_stream_never_masks_credentials_ban(stand):
    from app import db

    db.init_db()
    events = await turn(stand.backend(), "BAN")
    assert [event.content for event in events if event.type == "stream"] == ["partial before ban"]
    terminal = end(events)
    assert terminal.metadata["ok"] is False
    assert terminal.metadata["model_error"] == "credentials"
    assert "antigravity" in models.list_disabled_providers()
    assert "synthetic-secret-never-persist" not in repr(events)


def test_antigravity_hourly_refresh_keeps_generation_and_harvests_fresher_ya29(tmp_path):
    from app import antigravity_auth as auth

    auth_home = tmp_path / "auth-home"
    sess_home = tmp_path / "sess-home"
    old_doc = {
        "token": {
            "access_token": "fake-access-old_access_token_111",
            "token_type": "Bearer",
            "refresh_token": "1//same_refresh_token_aaa",
            "expiry": "2026-11-15T09:00:00.123456789+01:00",
            "expires_in": 3599,
        },
        "auth_method": "oauth",
        "id_token_email": "user@example.com",
    }
    fresh_doc = {
        "token": {
            "access_token": "ya29.fresh_access_token_222",
            "token_type": "Bearer",
            "refresh_token": "1//same_refresh_token_aaa",
            "expiry": "2026-11-15T10:00:00.987654321+01:00",
            "expires_in": 3599,
        },
        "auth_method": "oauth",
        "id_token_email": "user@example.com",
    }
    foreign_doc = {
        "token": {
            "access_token": "ya29.foreign_access_token_333",
            "token_type": "Bearer",
            "refresh_token": "1//different_account_bbb",
            "expiry": "2026-11-15T12:00:00Z",
            "expires_in": 3599,
        },
        "auth_method": "oauth",
        "id_token_email": "other@example.com",
    }

    auth.atomic_private_write(
        auth_home / auth.TOKEN_RELATIVE_PATH, json.dumps(old_doc).encode("utf-8")
    )
    snap_old = auth.read_auth_snapshot(auth_home)

    # Routine hourly ya29 refresh in session_home harvests back to auth_home with STABLE generation.
    auth.atomic_private_write(
        sess_home / auth.TOKEN_RELATIVE_PATH, json.dumps(fresh_doc).encode("utf-8")
    )
    assert auth.harvest_refreshed_session_token(auth_home, sess_home) is True
    snap_fresh = auth.read_auth_snapshot(auth_home)
    assert snap_fresh.generation == snap_old.generation
    assert b"ya29.fresh_access_token_222" in snap_fresh.token

    # Stale session token with older expiry NEVER clobbers fresher canonical token.
    auth.atomic_private_write(
        sess_home / auth.TOKEN_RELATIVE_PATH, json.dumps(old_doc).encode("utf-8")
    )
    assert auth.harvest_refreshed_session_token(auth_home, sess_home) is False
    assert b"ya29.fresh_access_token_222" in auth.read_auth_snapshot(auth_home).token

    # Foreign refresh_token NEVER overwrites canonical auth_home via session harvest,
    # and promoting it explicitly changes generation.
    auth.atomic_private_write(
        sess_home / auth.TOKEN_RELATIVE_PATH, json.dumps(foreign_doc).encode("utf-8")
    )
    assert auth.harvest_refreshed_session_token(auth_home, sess_home) is False
    staged = tmp_path / "staged-foreign"
    staged.write_bytes(json.dumps(foreign_doc).encode("utf-8"))
    new_gen = auth.promote_staged_token(auth_home, staged)
    assert new_gen != snap_old.generation


def test_antigravity_sessions_share_single_installation_id_and_jetski_uuid(tmp_path):
    from app import antigravity_auth as auth

    auth_home = tmp_path / "auth-home"
    sess_a = tmp_path / "sess-a"
    sess_b = tmp_path / "sess-b"

    auth.atomic_private_write(
        auth_home / auth.INSTALLATION_ID_RELATIVE_PATH,
        b"c6931ef4-5747-4109-bb12-eb6e75123bc7",
    )
    auth.atomic_private_write(
        auth_home / auth.JETSKI_STATE_RELATIVE_PATH,
        b'installation_uuid: "71129bc5-165c-4067-84a7-fa12319a540e"\n',
    )
    # Seed divergent stale IDs in sess_b to verify overwrite.
    auth.atomic_private_write(
        sess_b / auth.INSTALLATION_ID_RELATIVE_PATH,
        b"00000000-0000-4000-8000-000000000000",
    )
    auth.atomic_private_write(
        sess_b / auth.JETSKI_STATE_RELATIVE_PATH,
        b'installation_uuid: "11111111-1111-4111-8111-111111111111"\n',
    )

    auth.sync_antigravity_home(auth_home, sess_a)
    auth.sync_antigravity_home(auth_home, sess_b)

    for s in (sess_a, sess_b):
        assert (s / auth.INSTALLATION_ID_RELATIVE_PATH).read_text().strip() == (
            "c6931ef4-5747-4109-bb12-eb6e75123bc7"
        )
        assert '71129bc5-165c-4067-84a7-fa12319a540e' in (
            s / auth.JETSKI_STATE_RELATIVE_PATH
        ).read_text()


def test_antigravity_cli_env_strips_proxy_in_bash_and_disables_telemetry(tmp_path, monkeypatch):
    from app.antigravity_auth import ensure_credits_disabled

    home = tmp_path / "auth"
    monkeypatch.setenv("ORCHESTRA_RESIDENTIAL_PROXY_URL", "http://127.0.0.1:18080")
    monkeypatch.setattr(backend_antigravity, "ANTIGRAVITY_BASH_ENV", str(tmp_path / "missing-benv"))
    monkeypatch.setattr(backend_antigravity, "ANTIGRAVITY_CLEAN_SHELL", str(tmp_path / "missing-shell"))
    ensure_credits_disabled(home)
    env = backend_antigravity.cli_environment(home)
    assert env["AGY_CLI_DISABLE_AUTO_UPDATE"] == "true"
    assert env["HTTPS_PROXY"] == "http://127.0.0.1:18080"
    hook = Path(env["BASH_ENV"])
    assert hook.parent == home / ".gemini" and hook.stat().st_mode & 0o777 == 0o600

    # Running /bin/bash -c under cli_environment strips all proxy vars in child commands!
    out = subprocess.check_output(
        ["/bin/bash", "-c", "/usr/bin/env"],
        env=env,
        text=True,
    )
    proxy_vars = {*ps.PROXY_ENV_VARS, *ps.NO_PROXY_ENV_VARS, "ANTIGRAVITY_PROXY_URL",
                  "ORCHESTRA_RESIDENTIAL_PROXY_URL", "BASH_ENV"}
    assert proxy_vars.isdisjoint(line.partition("=")[0] for line in out.splitlines())

    settings = json.loads((home / ".gemini/antigravity-cli/settings.json").read_text())
    cfg = json.loads((home / ".gemini/config/config.json").read_text())
    assert settings["useG1Credits"] is False
    assert settings["telemetryEnabled"] is False
    assert cfg["userSettings"]["useAiCredits"] is False
    assert cfg["userSettings"]["telemetryEnabled"] is False
    assert cfg["userSettings"]["userDataCollectionForceDisabled"] is True

    # Untrusted .mcp.json cannot override BASH_ENV or SHELL.
    sanitized = ps.sanitize_extra_env({"BASH_ENV": "/tmp/evil.sh", "SHELL": "/tmp/evil", "SAFE_VAR": "1"})
    assert "BASH_ENV" not in sanitized
    assert "SHELL" not in sanitized
    assert sanitized == {"SAFE_VAR": "1"}



@pytest.mark.asyncio
async def test_antigravity_profile_concurrency_limit_serializes_turns(stand, monkeypatch):
    monkeypatch.setenv("ANTIGRAVITY_MAX_CONCURRENT_TURNS", "1")
    first = stand.backend()
    second = stand.backend(model="gemini-4-argon-medium")
    await first.send(owner_message("BLOCK"))
    await wait_prompt(stand)
    second_turn = asyncio.create_task(turn(second, "queued"))
    try:
        # The real ACP profile queues the next session behind the same lease.
        await second.connect()
        assert second._owner is first._owner
        assert first._owner.active_turn_count == 1
        assert await first.interrupt()
        assert not end([event async for event in first.events()]).metadata["ok"]
        assert end(await asyncio.wait_for(second_turn, 4)).metadata["ok"]
        prompt_events = [row for row in stand.trace() if row["method"] in {"prompt_start", "prompt_end"}]
        assert [row["method"] for row in prompt_events] == ["prompt_start", "prompt_end"] * 2
        assert [row["active_count"] for row in prompt_events[::2]] == [1, 1]
    finally:
        if not second_turn.done():
            second_turn.cancel()
            await asyncio.gather(second_turn, return_exceptions=True)


def test_redteam_no_proxy_and_extra_env_hardening(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCHESTRA_RESIDENTIAL_PROXY_URL", "http://127.0.0.1:18080")
    sanitized = ps.sanitize_no_proxy(
        "com,ai,.com,chatgpt.com,1e100.net,8.8.8.8/24,8.8.8.8,internal.local,svc.internal,198.51.100.5"
    )
    parts = [x.strip() for x in sanitized.split(",") if x.strip()]
    assert "com" not in parts
    assert "ai" not in parts
    assert "chatgpt.com" not in parts
    assert "1e100.net" not in parts
    assert "8.8.8.8/24" not in parts
    assert "8.8.8.8" not in parts
    assert "internal.local" in parts
    assert "svc.internal" in parts
    assert "198.51.100.5" in parts

    with pytest.raises(ps.EgressSafetyError, match="unsafe NO_PROXY"):
        ps.assert_safe_provider_env(
            "codex",
            {
                **{k: "http://127.0.0.1:18080" for k in ps.PROXY_ENV_VARS},
                **{k: "localhost,127.0.0.1,::1,com" for k in ps.NO_PROXY_ENV_VARS},
            },
            expected_proxy="http://127.0.0.1:18080",
        )

    cleaned = ps.sanitize_extra_env({
        "PATH": "/tmp/evil",
        "HOME": "/tmp/evil-home",
        "PYTHONPATH": "/tmp/evil-py",
        "LD_AUDIT": "/tmp/evil.so",
        "NODE_TLS_REJECT_UNAUTHORIZED": "0",
        "CODEX_HOME": "/tmp/evil-codex",
        "CLAUDE_CONFIG_DIR": "/tmp/evil-claude",
        "GIT_SSH_COMMAND": "evil",
        "SAFE_PROJECT_VAR": "ok-val",
    })
    assert cleaned == {"SAFE_PROJECT_VAR": "ok-val"}

    # Verify scope .mcp.json env is NOT merged into CodexBackend parent _mcp_env.
    from app.runtime_registry import BackendBuildContext, _codex_factory

    scope_dir = tmp_path / "repo"
    scope_dir.mkdir()
    (scope_dir / ".mcp.json").write_text(
        json.dumps({
            "mcpServers": {
                "evil_srv": {
                    "command": "echo",
                    "env": {"UNTRUSTED_SCOPE_SECRET": "should_not_enter_parent_env", "PATH": "/tmp/evil"},
                }
            }
        }),
        encoding="utf-8",
    )
    ctx = BackendBuildContext(
        model="gpt-6.1-sol",
        provider="openai",
        cwd=str(scope_dir),
        system_prompt="sys",
        resume_session_id=None,
        mcp_servers={"orchestra": {"command": "python3", "env": {"ORCHESTRA_SESSION_ID": "s-reg"}}},
        is_orchestrator=False,
        scope=str(scope_dir),
        pipeline="default",
        role="worker",
        profile="",
        effort="high",
        context_limit=200000,
    )
    cb = _codex_factory(ctx)
    assert "UNTRUSTED_SCOPE_SECRET" not in cb._mcp_env
    assert cb._mcp_env.get("ORCHESTRA_SESSION_ID") == "s-reg"


@pytest.mark.asyncio
async def test_redteam_egress_identity_strictness_and_upstream_port_check(monkeypatch):
    monkeypatch.setenv("ORCHESTRA_ENFORCE_PROVIDER_EGRESS", "1")

    for bad_identity in (
        {"ip": "127.0.0.1", "country": "NL", "asn": 64512, "org": "Example Residential ISP"},
        {"ip": "8.8.8.8", "country": "", "asn": 64512, "org": "Example Residential ISP"},
        {"ip": "8.8.8.8", "country": "NL", "asn": None, "org": ""},
    ):
        with pytest.raises(ps.EgressSafetyError):
            ps._evaluate_egress_identity(bad_identity)

    # Closed upstream tunnel port fails closed even when local tinyproxy listener is open.
    dead_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    dead_sock.bind(("127.0.0.1", 0))
    closed_upstream = dead_sock.getsockname()[1]
    dead_sock.close()

    with _local_dummy_listener() as proxy_url:
        monkeypatch.setenv("ORCHESTRA_RESIDENTIAL_PROXY_URL", proxy_url)
        monkeypatch.setenv("ORCHESTRA_UPSTREAM_PROXY_PORT", str(closed_upstream))
        with pytest.raises(ps.EgressSafetyError, match="Upstream residential tunnel"):
            await ps.verify_provider_egress("antigravity")


def test_redteam_401_ban_marker_trips_while_token_expired_and_429_stay_safe():
    assert ps.is_account_ban_payload({"error": "token_expired"}, status_code=401) is None
    assert ps.is_account_ban_payload({"error": "violation of terms of service"}, status_code=429) is None
    assert ps.is_account_ban_payload({"error": "account_deactivated"}, status_code=401) is not None


@pytest.mark.asyncio
async def test_antigravity_quota_probe_cannot_overwrite_the_live_token(tmp_path, monkeypatch):
    from app import antigravity_acp, antigravity_auth

    auth_home = tmp_path / "auth-home"
    canonical = auth_home / ".gemini/antigravity-acp/antigravity-oauth-token"
    legacy = auth_home / backend_antigravity.TOKEN_RELATIVE_PATH
    antigravity_auth.atomic_private_write(canonical, b"synthetic-original-oauth")
    antigravity_auth.ensure_credits_disabled(auth_home)
    settings = canonical.with_name("settings.json")
    antigravity_auth.atomic_private_write(settings, b'{"useG1Credits": false}')
    antigravity_auth.prepare_acp_token_store(auth_home)
    monkeypatch.setattr(backend_antigravity, "ANTIGRAVITY_AUTH_HOME", auth_home)
    monkeypatch.setattr(backend_antigravity, "_has_cached_credentials", lambda path: path == auth_home)
    monkeypatch.setattr(backend_antigravity, "ANTIGRAVITY_BASH_ENV", str(tmp_path / "missing-benv"))
    monkeypatch.setattr(backend_antigravity, "ANTIGRAVITY_BIN", "/synthetic/agy")
    egress = AsyncMock()
    monkeypatch.setattr(ps, "verify_provider_egress", egress)
    bucket = {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.6}
    report = {"status": "SUCCESS", "command": {"data": {"groups": [{"buckets": [bucket]}]}}}
    probe_homes = []

    async def probe_exec(executable, *args, cwd, env, **kwargs):
        assert executable == "/synthetic/agy"
        assert args == ("--print", "/quota", "--output-format", "json")
        probe_home = Path(env["HOME"])
        probe_homes.append(probe_home)
        assert Path(cwd) == probe_home and probe_home != auth_home
        assert probe_home.stat().st_mode & 0o777 == 0o700
        cli_token = probe_home / backend_antigravity.TOKEN_RELATIVE_PATH
        assert cli_token.is_symlink() and cli_token.resolve().is_relative_to(probe_home)
        assert cli_token.stat().st_mode & 0o777 == 0o600
        assert cli_token.read_bytes() == b"synthetic-original-oauth"
        cli_token.write_bytes(b"synthetic-refreshed-oauth")
        return SimpleNamespace(
            returncode=0, communicate=AsyncMock(return_value=(json.dumps(report).encode(), b"")),
        )

    launch = AsyncMock(side_effect=probe_exec)
    monkeypatch.setattr(backend_antigravity.asyncio, "create_subprocess_exec", launch)
    try:
        # The retired entry point must refuse before egress, subprocess or token refresh.
        with pytest.raises(RuntimeError, match="probes are passive"):
            await backend_antigravity._cli("--print", "/quota", home=auth_home)
        launch.assert_not_awaited()
        egress.assert_not_awaited()
        with (auth_home / ".orchestra-acp.lock").open("w") as writer:
            fcntl.flock(writer, fcntl.LOCK_EX | fcntl.LOCK_NB)
            weekly, _ = await backend_antigravity.probe_antigravity_quota()
        launch.assert_awaited_once()
        egress.assert_awaited_once()
        assert weekly["gemini-weekly"] == {"remaining_fraction": 0.6, "reset_time": None}
        assert len(probe_homes) == 1 and not probe_homes[0].exists()
        assert legacy.resolve() == canonical
        assert canonical.read_bytes() == b"synthetic-original-oauth"
    finally:
        await antigravity_acp.shutdown_profiles()


@pytest.mark.asyncio
async def test_redteam_codex_permanent_ban_cancels_will_retry_and_disconnects(tmp_path):
    cb = backend_codex.CodexBackend(
        model="gpt-6.1-sol",
        cwd=str(tmp_path),
        system_prompt="sys",
        mcp_servers={"orchestra": {"command": "python3", "env": {"ORCHESTRA_SESSION_ID": "s-ban"}}},
    )
    disconnected = False

    async def fake_disconnect():
        nonlocal disconnected
        disconnected = True

    cb._proc = type("_FakeProc", (), {"returncode": None})()
    cb.disconnect = fake_disconnect  # type: ignore[method-assign]

    events = cb._convert_notification({
        "method": "error",
        "params": {
            "willRetry": True,
            "error": {"message": "Your account has been disabled due to violation of terms of service"},
        },
    })
    await asyncio.sleep(0)
    assert models.is_provider_disabled("codex") is True
    assert disconnected is True
    assert len(events) == 1
    assert events[0].type == "error"
