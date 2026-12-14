"""Offline account, runtime, recovery and operator contracts for isolated Codex."""
import base64
import json
import stat
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app import backend_codex as backend
from app import db, models, provider_accounts as accounts, provider_safety as safety
from app.quota_gate import get_worker_admission, quota_bucket_for_model
from app.runtime_registry import BackendBuildContext, build_backend
from scripts import codex_profile_login as cli

ACCOUNT = "team-codex"
ASTRA = "gpt-6.3-astra"
SOL = "gpt-6.2-sol"
MODEL = f"{ACCOUNT}/{ASTRA}"
PROXY = "http://127.0.0.1:18881"
WORKSPACE = "ws-test-123"


@pytest.fixture
def case(tmp_path, monkeypatch):
    db.init_db()
    home = tmp_path / "home"
    home.mkdir()
    auth = tmp_path / "account-a"
    config = tmp_path / "accounts.json"
    latch = tmp_path / "disabled.json"
    for key, value in {
        "HOME": home, "CODEX_HOME": home / "personal", "T3_VPS_ROOT": home / "relay",
        "ORCHESTRA_PROVIDER_ACCOUNTS_FILE": config, "ORCHESTRA_DISABLED_PROVIDERS_FILE": latch,
        "ORCHESTRA_CLAUDE_PROFILES_FILE": tmp_path / "profiles.json",
        "PERSONAL_API_KEY": "personal-key", "CODEX_PROXY_URL": "wrong-proxy",
        "ORCHESTRA_HUB_DIRECT_PROVIDERS": "codex", "INTERNAL_TOKEN": "private-value",
        "ALLOW_DATACENTER_OAUTH_EGRESS": "1", "NO_PROXY": "*",
    }.items():
        monkeypatch.setenv(key, str(value))
    for key in ("ORCHESTRA_AGENT_CGROUP_REQUIRED", "ORCHESTRA_AGENT_CGROUP",
                "ORCHESTRA_DISABLED_PROVIDERS", "ORCHESTRA_RESIDENTIAL_PROXY_URL"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(backend, "_CODEX_HOME_ROOT", home / "managed")
    probe = AsyncMock(return_value={"country": "DE", "ip": "192.0.2.1", "org": "private-value"})
    monkeypatch.setattr(safety, "_verify_proxy_identity", probe)
    monkeypatch.setenv("ORCHESTRA_ENFORCE_PROVIDER_EGRESS", "1")
    cfg = {
        "provider": "codex", "auth_home": str(auth), "display_name": "Team", "badge": "TEST",
        "proxy_url": PROXY, "expected_country": "DE", "expected_workspace_id": f" {WORKSPACE} ",
        "models": [{"underlying": ASTRA}, {"underlying": SOL}],
    }

    def write(*, policies=None, extra=None, **changes):
        config.write_text(json.dumps({
            "accounts": {ACCOUNT: {**cfg, **changes}, **(extra or {})},
            "scope_policies": policies or {},
        }))
        return models.reload_provider_account_models()

    def login(**tokens):
        auth.mkdir(exist_ok=True)
        (auth / "auth.json").write_text(json.dumps({"tokens": tokens or {"account_id": WORKSPACE}}))

    accounts.reset_provider_accounts_cache_for_tests()
    safety.reset_provider_safety_state_for_tests()
    assert write()["models"] == 2
    yield SimpleNamespace(root=tmp_path, cfg=cfg, auth=auth, home=home, probe=probe, login=login,
                          write=write, latch=latch, account=accounts.require_provider_account(ACCOUNT))
    config.write_text("{}")
    accounts.reset_provider_accounts_cache_for_tests()
    models.reload_provider_account_models()
    safety.reset_provider_safety_state_for_tests()


@pytest.mark.parametrize("changes", [
    {"expected_workspace_id": ""}, {"expected_workspace_id": "  "}, {"expected_workspace_id": False},
    {"expected_plan_type": None}, {"require_residential_proxy": False}, {"auth_home": "~/.codex"},
    {"auth_home": "~/.codex/nested"}, {"auth_home": "~/personal"}, {"auth_home": "~/relay"},
    {"models": [{"underlying": "gpt-unknown"}]}, {"env_overrides": {"CODEX_HOME": "unsafe"}},
])
def test_config_fails_closed(case, changes):
    result = case.write(**changes)
    assert result["errors"] and not result["models"]
    with pytest.raises(ValueError):
        models.resolve_model(ACCOUNT)


def test_disjoint_homes_and_symlink_swap(case):
    extra = {"account-b": {**case.cfg, "auth_home": str(case.auth / "second")}}
    assert case.write(extra=extra)["models"] == 0
    assert case.write()["models"] == 2
    case.auth.symlink_to(case.home, target_is_directory=True)
    with pytest.raises(accounts.ProviderAccountError, match="symlink"):
        accounts.ensure_account_auth_home(case.account)
    assert case.write(auth_home=str(case.auth / "elsewhere"))["models"] == 0


def test_registration_scopes_flags_and_personal_latch(case):
    scope = str(case.root / "project")
    other = {"account-b": {**case.cfg, "auth_home": str(case.root / "account-b")}}
    policy = {scope: {"allowed_accounts": [ACCOUNT], "deny_personal": True, "deny_hub": True}}
    case.write(policies=policy, extra=other, allowed_scopes=[scope])
    assert models.resolve_model(ACCOUNT) == models.resolve_model(f"{ACCOUNT}-astra") == MODEL
    sol = models.resolve_model(f"{ACCOUNT}-sol")
    assert sol == f"{ACCOUNT}/{SOL}"
    assert models.provider_account_for_model(sol) == ACCOUNT
    assert models.account_underlying_model(sol) == SOL
    assert models.supports_native_audio_input(MODEL)
    spec = models.get_model_spec(MODEL)
    assert spec.runtime == spec.provider == "codex"
    assert spec.name.startswith("Team") and spec.context_length == models.get_model_spec(ASTRA).context_length
    assert accounts.account_summary(case.account)["badge"] == "TEST"
    models.validate_model_registry()
    for refused in (ASTRA, "hubastra", "account-b"):
        with pytest.raises(ValueError, match="scope_pinned"):
            models.ensure_project_model_allowed(refused, scope)
    case.latch.write_text(json.dumps({"disabled_providers": ["codex"]}))
    assert models.is_provider_disabled("codex")
    models.ensure_spawn_allowed(sol, scope=scope)
    models.ensure_dashboard_visible(MODEL, scope=scope)
    assert models.get_model_flags(sol, scope=scope) == {"agents": True, "dashboard": True}
    assert not any(models.get_model_flags(sol, scope="/wrong").values())
    for gate in (models.ensure_spawn_allowed, models.ensure_dashboard_visible, models.ensure_project_model_allowed):
        with pytest.raises(ValueError, match="scope"):
            gate(sol, scope="/wrong")
    with pytest.raises(ValueError, match="subscription"):
        models.ensure_spawn_allowed(sol, scope=scope, billing="api")
    case.write(allow_agents=False)
    with pytest.raises(ValueError, match="agents"):
        models.ensure_spawn_allowed(sol)
    models.ensure_dashboard_visible(sol)
    case.write(allow_dashboard=False)
    models.ensure_spawn_allowed(sol)
    with pytest.raises(ValueError, match="dashboard"):
        models.ensure_dashboard_visible(sol)


@pytest.mark.asyncio
async def test_quota_never_reads_personal_subscription(case):
    loader = AsyncMock(side_effect=AssertionError("personal quota queried"))
    assert quota_bucket_for_model(MODEL) is None
    assert (await get_worker_admission(MODEL, observation_loader=loader)).state == "not_applicable"
    loader.assert_not_awaited()
    assert quota_bucket_for_model(ASTRA) == "codex"


def token(**claims):
    data = json.dumps({"https://issuer/auth": claims}).encode()
    return "a." + base64.urlsafe_b64encode(data).decode().rstrip("=") + ".b"


def test_workspace_and_plan_check_rejects_conflicting_claims(case):
    assert case.account.expected_workspace_id == WORKSPACE
    case.write(expected_plan_type="team")
    account = accounts.require_provider_account(ACCOUNT)
    jwt = token(chatgpt_account_id=WORKSPACE, chatgpt_plan_type="team")
    case.login(id_token=jwt)
    accounts.verify_codex_account_auth(account)
    case.login(account_id="ws-test-456", access_token=jwt)
    with pytest.raises(accounts.ProviderAccountError, match="workspace") as exc:
        accounts.verify_codex_account_auth(account)
    assert jwt not in str(exc.value) and WORKSPACE not in str(exc.value)
    case.login(account_id=WORKSPACE, access_token=token(chatgpt_plan_type="other"))
    with pytest.raises(accounts.ProviderAccountError, match="plan"):
        accounts.verify_codex_account_auth(account)


@pytest.mark.parametrize("bad", [None, "symlink", "link", "{", "[]", "{}", '{"tokens":{"account_id":"wrong"}}',
                                 '{"tokens":{"id_token":"a.invalid.b"}}',
                                 '{"tokens":{"account_id":"ws-test-123"},"PERSONAL_API_KEY":"synthetic"}'])
@pytest.mark.asyncio
async def test_auth_failure_before_spawn(case, bad, monkeypatch):
    case.auth.mkdir()
    path = case.auth / "auth.json"
    if bad in {"symlink", "link"}:
        target = case.root / "private"
        target.write_text("{}")
        target.chmod(0o644)
        if bad == "link":
            path.hardlink_to(target)
        else:
            path.symlink_to(target)
    elif bad:
        path.write_text(bad)
    spawn = AsyncMock(side_effect=AssertionError("unsafe launch"))
    monkeypatch.setattr(backend.asyncio, "create_subprocess_exec", spawn)
    with pytest.raises(accounts.ProviderAccountError):
        await backend.CodexBackend(MODEL, str(case.root)).connect()
    spawn.assert_not_awaited()
    if bad in {"symlink", "link"}:
        assert stat.S_IMODE(target.stat().st_mode) == 0o644


def make_backend(case, session="test-session"):
    return build_backend("codex", BackendBuildContext(
        model=MODEL, provider="codex", cwd=str(case.root), scope=str(case.root),
        role="worker", pipeline="default", system_prompt="", profile="", resume_session_id=None,
        effort=None, context_limit=272000, is_orchestrator=False,
        mcp_servers={"orchestra": {"command": "python", "enabled_tools": [],
                                   "env": {"ORCHESTRA_SESSION_ID": session, "INTERNAL_TOKEN": "mcp-only"}}},
    ))


def check_env(case, env):
    assert env["CODEX_HOME"] == env["HOME"] == str(case.auth)
    assert all(env[key] == PROXY for key in (*safety.PROXY_ENV_VARS, "CODEX_PROXY_URL"))
    assert "*" not in env["NO_PROXY"]
    assert not {"T3_VPS_ROOT", "ORCHESTRA_HUB_DIRECT_PROVIDERS", "PERSONAL_API_KEY", "INTERNAL_TOKEN"} & env.keys()
    latch = Path(env["ORCHESTRA_DISABLED_PROVIDERS_FILE"])
    assert latch == accounts.account_latch_file(ACCOUNT)
    assert json.loads(latch.read_text()) == {"disabled_providers": []}
    assert stat.S_IMODE(latch.stat().st_mode) == 0o600
    assert stat.S_IMODE(case.auth.stat().st_mode) == 0o700


@pytest.mark.asyncio
async def test_launch_with_session_private_mcp_and_account_proxy(case, monkeypatch):
    case.login()
    case.latch.write_text(json.dumps({"disabled_providers": ["codex"]}))
    app = make_backend(case)
    assert (app.model, app.account_id) == (ASTRA, ACCOUNT)
    monkeypatch.setattr(backend.RuntimeProcessGroup, "create", lambda **kw: (None, "test"))
    proc = SimpleNamespace(pid=123, returncode=0, wait=AsyncMock(return_value=0))
    spawn = AsyncMock(return_value=proc)
    monkeypatch.setattr(backend.asyncio, "create_subprocess_exec", spawn)
    app._read_stdout = AsyncMock()
    app._drain_stderr = AsyncMock()
    app._notify = AsyncMock()
    app._request = AsyncMock(side_effect=[{}, {"thread": {"id": "test-thread"}}])
    try:
        await app.connect()
        check_env(case, spawn.await_args.kwargs["env"])
        assert "mcp-only" not in repr(spawn.await_args.args)
        assert "CODEX_PROXY_URL" in repr(spawn.await_args.args)
        params = app._request.await_args.args[1]
        assert params["model"] == ASTRA
        assert params["config"]["mcp_servers"]["orchestra"]["env"]["INTERNAL_TOKEN"] == "mcp-only"
        assert not (case.auth / "config.toml").exists()
        assert not (case.home / "managed").exists()
        assert case.probe.await_args.args[:2] == ("codex", PROXY)
        assert app._build_attachment_payload()["account_id"] == ACCOUNT
        app.retarget_model(f"{ACCOUNT}-sol")
        assert app.model == SOL
        with pytest.raises(ValueError, match="across"):
            app.retarget_model(ASTRA)
        case.login(account_id="ws-test-other")
        for operation in (app.send("test"), app.compact_context()):
            with pytest.raises(accounts.ProviderAccountError, match="workspace"):
                await operation
    finally:
        await app.disconnect()


@pytest.mark.asyncio
async def test_adoption_and_relay_are_separate(case):
    app = make_backend(case)
    for wrong in (None, "account-b"):
        outcome = await app.reattach_turn_from_runner({"payload": {"account_id": wrong}})
        assert outcome["status"] == "account_mismatch"
    personal = backend.CodexBackend(ASTRA, str(case.root))
    assert (await personal.reattach_turn_from_runner({"payload": app._build_attachment_payload()}))[
        "status"] == "account_mismatch"
    for kw in ({"model": ASTRA, "relay_spec": {}}, {"model": "hub-gpt-6.3-astra"}):
        with pytest.raises(ValueError, match="mutually exclusive"):
            backend.CodexBackend(cwd=str(case.root), account_id=ACCOUNT, **kw)


@pytest.mark.asyncio
async def test_country_and_latch_fail_closed(case):
    case.login()
    app = make_backend(case)
    case.probe.return_value = {"country": "FR"}
    with pytest.raises(safety.EgressSafetyError, match="country"):
        await app._verify_access()
    case.probe.return_value = {"country": "DE"}
    await app._verify_access()
    app._convert_notification({"method": "error", "params": {"error": {
        "message": "Your account has been disabled for violation of Terms of Service",
    }}})
    assert accounts.is_provider_account_disabled(ACCOUNT)
    assert not models.is_provider_disabled("codex")
    assert "codex" in json.loads(accounts.account_latch_file(ACCOUNT).read_text())["disabled_providers"]
    assert not any(models.get_model_flags(MODEL).values())
    with pytest.raises(safety.ProviderDisabledError):
        await app._verify_access()
    accounts.reset_provider_accounts_cache_for_tests()
    assert accounts.is_provider_account_disabled(ACCOUNT)


def test_preflight_before_login_verifies_egress_but_status_requires_auth(case, capsys):
    args = ["--account", ACCOUNT, "--json"]
    case.write(expected_country="NL")
    case.probe.return_value = {"country": "NL"}
    assert cli.main([*args, "--preflight"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is True and report["logged_in"] is False
    assert report["country"] == "NL" and report["workspace_checked"] is False
    case.probe.assert_awaited_once()
    assert case.probe.await_args.args[:2] == ("codex", PROXY)
    assert stat.S_IMODE(case.auth.stat().st_mode) == 0o700
    assert cli.main([*args, "--status"]) == 2
    assert json.loads(capsys.readouterr().out)["ok"] is False
    case.probe.return_value = {"country": "DE"}
    assert cli.main([*args, "--preflight"]) == 4


def test_successful_login_without_credentials_fails_verification(case, monkeypatch):
    login = Mock(return_value=SimpleNamespace(returncode=0))
    monkeypatch.setattr(cli.subprocess, "run", login)
    assert cli.main(["--account", ACCOUNT, "--login"]) == 2
    login.assert_called_once()


def test_login_then_status_and_mismatch(case, monkeypatch, capsys):
    args = ["--account", ACCOUNT, "--json"]

    def fake_login(command, *, env, cwd, **kwargs):
        check_env(case, env)
        assert command[1] == "login" and "--device-auth" in command
        assert cwd == str(case.auth)
        case.login(account_id=WORKSPACE, access_token="synthetic-token")
        return SimpleNamespace(returncode=0)

    login = Mock(side_effect=fake_login)
    monkeypatch.setattr(cli.subprocess, "run", login)
    assert cli.main([*args, "--login", "--device-auth"]) == 0
    assert stat.S_IMODE((case.auth / "auth.json").stat().st_mode) == 0o600
    assert cli.main([*args, "--status"]) == 0
    case.login(account_id="ws-test-other")
    assert cli.main([*args, "--preflight"]) == 2
    assert cli.main([*args, "--status"]) == 2
    assert cli.main([*args, "--login"]) == 2
    login.assert_called_once()
    out = capsys.readouterr().out
    assert all(secret not in out for secret in (WORKSPACE, "synthetic-token", "private-value", PROXY, "192.0.2.1"))
    assert json.loads(out.splitlines()[0])["workspace_checked"] is True


def test_login_rejects_wrong_workspace_after_authorization(case, monkeypatch, capsys):
    def wrong(*a, **kw):
        case.login(account_id="ws-test-other")
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(cli.subprocess, "run", wrong)
    assert cli.main(["--login", "--account", ACCOUNT]) == 2
    result = json.loads(capsys.readouterr().out)
    assert not result["ok"] and "workspace" in result["error"]


def test_preflight_blocks_login_on_proxy_latch_or_provider_failure(case, monkeypatch):
    login = Mock(side_effect=AssertionError("unsafe login"))
    monkeypatch.setattr(cli.subprocess, "run", login)
    args = ["--login", "--account", ACCOUNT]
    case.probe.return_value = {"country": "FR"}
    assert cli.main(args) == 4
    case.write(proxy_url="")
    assert cli.main(args) == 4
    case.write(disabled=True)
    assert cli.main(args) == 3
    case.write(provider="antigravity", models=[], expected_workspace_id=None)
    assert cli.main(args) == 2
    login.assert_not_called()


def test_dashboard_metadata_and_file_access(case):
    from app.routes import system

    case.login()
    meta = system._account_model_metadata(models.get_model_spec(MODEL), case.account)
    assert meta == {"account_id": ACCOUNT, "account_display_name": "Team", "account_badge": "TEST",
                    "account_provider": "codex", "allowed_scopes": []}
    assert WORKSPACE not in json.dumps(accounts.sanitized_accounts())
    assert system._safe_file_target(str(case.auth / "auth.json")) is None
    link = case.root / "download"
    link.symlink_to(case.auth / "auth.json")
    assert system._safe_file_target(str(link)) is None


def test_session_quota_error_does_not_schedule_a_personal_wake(case):
    from app.session import AgentSession

    session = AgentSession(id="test-session", name="session-a", cwd=str(case.root), scope=str(case.root),
                           backend_type="codex", model=MODEL)
    session._log = Mock()
    event = make_backend(case)._convert_notification({
        "method": "error",
        "params": {"error": {"codexErrorInfo": "usageLimitExceeded", "message": "limit"}},
    })[0]
    session._handle_event(event)
    assert session._session_limit_hit and session._codex_limit_wake_generation is None
    limits = [json.loads(c.args[1]) for c in session._log.call_args_list if c.args[0] == "provider_limit"]
    assert limits[0]["provider"] == f"account:{ACCOUNT}" and "wake_binding" not in limits[0]


@pytest.mark.asyncio
async def test_reconfigured_account_cannot_inherit_running_transport(case):
    case.login()
    app = make_backend(case)
    await app._verify_access()
    att = app._build_attachment_payload()
    assert PROXY not in json.dumps(att) and WORKSPACE not in json.dumps(att)
    case.write(proxy_url="http://127.0.0.1:18882")
    result = await make_backend(case).reattach_turn_from_runner({"payload": att})
    assert result["status"] == "account_mismatch"
    with pytest.raises(safety.EgressSafetyError, match="proxy_url"):
        await app._verify_access()


def test_environment_proxy_and_no_personal_or_relay_paths(case, monkeypatch):
    case.write(proxy_url="", proxy_env="ACCOUNT_A_PROXY_URL")
    monkeypatch.setenv("ACCOUNT_A_PROXY_URL", PROXY)
    monkeypatch.setenv("PATH", f"{case.home}/.codex/bin:{case.home}/personal/bin:{case.home}/relay/bin:/bin")
    env = safety.build_isolated_codex_env(accounts.require_provider_account(ACCOUNT))
    check_env(case, env)
    assert env["PATH"] == "/bin"


def test_relay_ban_does_not_latch_personal_or_account(case):
    app = backend.CodexBackend("hub-gpt-6.3-astra", str(case.root))
    assert app._relay_spec
    assert app._classify_route_error({"message": "Your account has been disabled"}) == "credentials"
    assert not models.is_provider_disabled("codex")
    assert not accounts.is_provider_account_disabled(ACCOUNT)


def test_failed_login_and_valid_other_provider_are_refused(case, monkeypatch):
    args = ["--login", "--account", ACCOUNT]
    login = Mock(return_value=SimpleNamespace(returncode=1))
    monkeypatch.setattr(cli.subprocess, "run", login)
    assert cli.main(args) == 5
    cfg = {"provider": "antigravity", "auth_home": str(case.auth), "display_name": "Account",
           "proxy_url": PROXY}
    (case.root / "accounts.json").write_text(json.dumps({"accounts": {ACCOUNT: cfg}}))
    assert accounts.require_provider_account(ACCOUNT).provider == "antigravity"
    assert cli.main(args) == 2
    login.assert_called_once()
