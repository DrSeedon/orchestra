"""Offline Grok ACP discovery, startup and recovery contracts for V-1498."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app import backend_grok as grok, runner_client
from app.mcp_stdio import publish_mcp_identity_canary
from app.runtime_registry import BackendBuildContext, _grok_factory, _load_scope_mcp_servers


def _write_repo(cwd, *names):
    servers = {name: {"command": "node", "args": ["repo.js"]} for name in names}
    (cwd / ".mcp.json").write_text(json.dumps({"mcpServers": servers}))


def _ready(backend, *names):
    # Grok 1.0.3 reports a count and ready names without echoing identities.
    backend._track_mcp({"method": "_x.ai/mcp/servers_updated", "params": {"mcpServers": []}})
    backend._track_mcp({"method": "_x.ai/mcp/init_progress", "params": {"total": len(names)}})
    for name in names:
        backend._track_mcp({
            "method": "_x.ai/mcp/server_status", "params": {"name": name, "status": "ready"},
        })
    backend._track_mcp({"method": "_x.ai/mcp_initialized", "params": {"mcpToolCount": 37}})


@pytest.mark.asyncio
@pytest.mark.parametrize("late_orchestra", [False, True])
async def test_failed_scope_mcp_does_not_abort_required_startup(
    tmp_path, monkeypatch, caplog, late_orchestra,
):
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "grok")
    monkeypatch.setenv("T3_VPS_ROOT", str(tmp_path / "relay"))
    monkeypatch.setattr("app.pipeline.get_role", lambda *_: SimpleNamespace(mcp_servers=[]))
    (tmp_path / ".mcp.json").write_text(json.dumps({"mcpServers": {
        "websearch": {"command": "node", "env": {"OPENROUTER_API_KEY": "fixture"}},
        "gmail": {"command": "node"},
        "yougile": {"command": "node"},
    }}))
    backend = _grok_factory(BackendBuildContext(
        model="hub-grok-4.7", provider="x-ai", cwd=str(tmp_path), system_prompt="",
        resume_session_id=None, mcp_servers={"orchestra": {"command": "managed-mcp"}},
        is_orchestrator=False, scope=str(tmp_path), pipeline="default", role="worker",
        profile="", effort="high", context_limit=100_000,
    ))
    configs = {s["name"]: s for s in backend._mcp_server_configs()}
    assert set(configs) == {"orchestra", "websearch__orch", "gmail__orch", "yougile__orch"}
    assert configs["websearch__orch"]["env"] == []
    backend._mcp_ready = asyncio.Event()
    backend._mcp_status_changed = asyncio.Event()

    def status(name, state):
        backend._track_mcp({
            "method": "_x.ai/mcp/server_status", "params": {"name": name, "status": state},
        })

    backend._track_mcp({"method": "_x.ai/mcp/servers_updated", "params": {"mcpServers": []}})
    backend._track_mcp({"method": "_x.ai/mcp/init_progress", "params": {"total": 4}})
    status("websearch__orch", "error")
    status("yougile__orch", "ready")
    if late_orchestra:
        # Deliver ready only once the verifier actually waits after mcp_initialized.
        async def late_ready():
            status("orchestra", "ready")
        monkeypatch.setattr(backend._mcp_status_changed, "wait", late_ready)
    else:
        status("orchestra", "ready")
    backend._track_mcp({"method": "_x.ai/mcp_initialized", "params": {"mcpToolCount": 37}})
    proof = publish_mcp_identity_canary({p["name"]: p["value"] for p in configs["orchestra"]["env"]})
    try:
        await asyncio.wait_for(backend._verify_mcp_isolation(), timeout=1)
        assert not proof.exists()
    finally:
        proof.unlink(missing_ok=True)
    assert backend._required_servers == {"orchestra"}
    assert backend._allowed_servers == backend._expected_servers == set(configs)
    assert backend._optional_servers == {"websearch__orch", "gmail__orch", "yougile__orch"}
    assert any(
        record.levelname == "WARNING" and "optional" in record.message
        and "websearch__orch" in record.message and "gmail__orch" in record.message
        and "yougile__orch" not in record.message
        for record in caplog.records
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("resume", [None, "saved", "expired"])
async def test_acp_launch_and_verification_share_one_plan(tmp_path, monkeypatch, resume):
    scope = tmp_path / "scope"
    scope.mkdir()
    (scope / ".mcp.json").write_text(json.dumps({"mcpServers": {
        "yandex-direct": {
            "command": "node", "args": ["managed.js"],
            "env": {"ACCOUNT": "demo", "ORCHESTRA_SESSION_ID": "forbidden"},
        },
    }}))
    servers = {"orchestra": {"command": "managed-mcp"}, **_load_scope_mcp_servers(str(scope))}
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "grok")
    monkeypatch.setenv("T3_VPS_ROOT", str(tmp_path / "relay"))
    monkeypatch.setattr(grok, "GROK_HOME_DIR", tmp_path / "managed")
    backend = grok.GrokBackend(
        "hub-grok-4.7", str(tmp_path), mcp_servers=servers,
        mcp_env={"INTERNAL_TOKEN": "fixture"}, resume_session_id=resume,
    )
    assert backend._expected_servers == {"orchestra", "yandex-direct"}
    _write_repo(tmp_path, "yandex-direct", "rogue")
    remote = SimpleNamespace(stdout=None, stdin=None, stderr=None, returncode=None, kill=AsyncMock())
    monkeypatch.setattr(backend, "_use_runner", lambda: True)
    monkeypatch.setattr(runner_client, "get_shared_runner_client", lambda _: object())
    monkeypatch.setattr(runner_client.RemoteProcess, "spawn", AsyncMock(return_value=remote))
    methods = []
    proof = None

    async def request(method, params):
        nonlocal proof
        methods.append(method)
        if method == "initialize":
            # A checkout change during startup must not split the request and verifier.
            _write_repo(tmp_path, "rogue")
            return {}
        assert params["cwd"] == str(tmp_path)
        orchestra, direct = params["mcpServers"]
        assert orchestra["name"] == "orchestra"
        assert orchestra["command"] == "managed-mcp"
        assert direct == {
            "name": "yandex-direct__orch", "type": "stdio", "command": "node",
            "args": ["managed.js"], "env": [{"name": "ACCOUNT", "value": "demo"}],
        }
        if method == "session/load":
            assert params["sessionId"] == resume
            if resume == "expired":
                raise grok.GrokProtocolError(method, {"message": "expired"})
        proof = publish_mcp_identity_canary({p["name"]: p["value"] for p in orchestra["env"]})
        _ready(backend, "orchestra", "yandex-direct__orch")
        return {"sessionId": "active"}

    monkeypatch.setattr(backend, "_request", request)
    try:
        await backend.connect()
        assert methods == ["initialize"] + {
            None: ["session/new"], "saved": ["session/load"],
            "expired": ["session/load", "session/new"],
        }[resume]
        assert proof is not None and not proof.exists()
        assert backend._expected_servers == {"orchestra", "yandex-direct__orch"}
        assert set(backend._expected_server_identities) == backend._expected_servers
        manifest = backend.build_handoff_manifest(SimpleNamespace(), validation_profile=False)
        assert set(manifest.components["tool_schemas"]) == backend._expected_servers
        assert "yandex-direct" in servers
    finally:
        await backend.disconnect()


@pytest.mark.asyncio
async def test_unplanned_repo_server_still_rejected(tmp_path):
    _write_repo(tmp_path, "yandex-direct", "rogue")
    backend = grok.GrokBackend("grok-4.6", str(tmp_path), mcp_servers={
        "orchestra": {"command": "managed-mcp"}, "yandex-direct": {"command": "node"},
    })
    backend._mcp_ready = asyncio.Event()
    _ready(backend, "orchestra", "yandex-direct__orch", "rogue")
    with pytest.raises(grok.GrokMcpIsolationError) as caught:
        await backend._verify_mcp_isolation()
    assert "unexpected servers ['rogue']" in str(caught.value)
    assert "session loaded 3 MCP servers, launch plan has 2" in str(caught.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("filename", [".mcp.json", ".grok/config.toml"])
async def test_orchestra_shadowing_remains_fail_closed(tmp_path, filename):
    if filename == ".mcp.json":
        _write_repo(tmp_path, "orchestra")
    else:
        (tmp_path / ".grok").mkdir()
        (tmp_path / filename).write_text("[mcp_servers.'orchestra']")
    backend = grok.GrokBackend("grok-4.6", str(tmp_path), mcp_servers={
        "orchestra": {"command": "managed-mcp"},
    })
    assert backend._expected_servers == {"orchestra"}
    assert backend._mcp_server_configs()[0]["name"] == "orchestra"
    with pytest.raises(grok.GrokMcpIsolationError) as caught:
        await backend._verify_mcp_isolation()
    assert f"{filename} declares 'orchestra'" in str(caught.value)


@pytest.mark.parametrize(("raw", "toml", "expected"), [
    (None, None, "foo"),
    ('{"mcpServers": {"other": {}}}', None, "foo"),
    ('{"foo": {}}', None, "foo__orch"),
    ('{"mcpServers": {"foo": {}, "foo__orch": {}}}', None, "foo__orch2"),
    ('{"mcpServers": {"foo": {}}}', '[mcp_servers.foo__orch]', "foo__orch2"),
    ('{"mcpServers": []}', '[bad', "foo"),
    ('[]', None, "foo"),
    ('{"foo":', None, "foo"),
    ('{"foo":', '[mcp_servers.foo]', "foo__orch"),
    ('{"foo": {}}', '[bad', "foo__orch"),
])
def test_local_names_and_independent_parse_failures(tmp_path, raw, toml, expected):
    if raw is not None:
        (tmp_path / ".mcp.json").write_text(raw)
    if toml is not None:
        (tmp_path / ".grok").mkdir()
        (tmp_path / ".grok/config.toml").write_text(toml)
    backend = grok.GrokBackend("grok-4.6", str(tmp_path), mcp_servers={"foo": {"command": "x"}})
    assert backend._expected_servers == {expected}
    assert backend._mcp_server_configs()[0]["name"] == expected


def test_toml_collision_reserves_later_launch_name_and_preserves_http(tmp_path):
    (tmp_path / ".grok").mkdir()
    (tmp_path / ".grok/config.toml").write_text('[mcp_servers.yandex-direct]\ncommand = "node"')
    (tmp_path / ".mcp.json").write_bytes(b"\xff")
    backend = grok.GrokBackend("grok-4.6", str(tmp_path), mcp_servers={
        "yandex-direct": {"url": "https://example.invalid", "headers": {"X-Account": "demo"}},
        "yandex-direct__orch": {"command": "node"},
    })
    http, stdio = backend._mcp_server_configs()
    assert http == {
        "name": "yandex-direct__orch2", "type": "http", "url": "https://example.invalid",
        "headers": [{"name": "X-Account", "value": "demo"}],
    }
    assert stdio["name"] == "yandex-direct__orch"


def test_mixed_launch_manifest_and_saved_aliases_share_one_namespace(tmp_path):
    _write_repo(tmp_path, "custom", "gmail")
    required = {"orchestra": {"command": "managed"}, "custom": {"command": "explicit"}}
    optional = {
        "orchestra": {"command": "foreign"}, "custom": {"command": "foreign"},
        "custom__orch": {"command": "reserved"}, "gmail": {"command": "node"},
    }

    def build():
        return grok.GrokBackend(
            "grok-4.6", str(tmp_path), mcp_servers=required, scope_mcp_servers=optional,
        )

    original = build()
    payload = original._build_attachment_payload()
    assert payload["mcp_aliases"] == {"custom": "custom__orch2", "gmail": "gmail__orch"}
    _write_repo(tmp_path, "other")
    restored = build()
    restored._prepare_mcp_launch(payload["mcp_aliases"])
    for backend in (original, restored):
        assert backend._required_servers == {"orchestra", "custom__orch2"}
        assert backend._optional_servers == {"custom__orch", "gmail__orch"}
        assert backend._launch_mcp_servers["orchestra"] == required["orchestra"]
        assert backend._launch_mcp_servers["custom__orch2"] == required["custom"]
        assert backend._mcp_status({"name": "gmail__orch", "status": "ready"}) == []
        manifest = backend.build_handoff_manifest(SimpleNamespace(), validation_profile=False)
        assert set(manifest.components["tool_schemas"]) == backend._allowed_servers
        assert set(backend._expected_server_identities) == backend._allowed_servers


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [False, True])
async def test_runner_reattach_preserves_launch_names(tmp_path, monkeypatch, legacy):
    servers = {"foo": {"command": "x"}, "orchestra": {"command": "managed-mcp"}}
    _write_repo(tmp_path, "other" if legacy else "foo")
    original = grok.GrokBackend("grok-4.6", str(tmp_path), mcp_servers=servers)
    original._active_runner_turn_id = "turn"
    payload = original._build_attachment_payload()
    payload["proc_id"] = "proc"
    if legacy:
        assert payload.pop("mcp_aliases") == {}
    else:
        assert payload["mcp_aliases"] == {"foo": "foo__orch"}
        payload["mcp_aliases"]["orchestra"] = "orchestra__orch"
    _write_repo(tmp_path, "foo" if legacy else "other")
    adopted = grok.GrokBackend("grok-4.6", str(tmp_path), mcp_servers=servers)
    client = SimpleNamespace(
        connect=AsyncMock(), socket_path=tmp_path / "mock.sock",
        turn_list_active=AsyncMock(return_value={"turns": [{"turn_id": "turn"}]}),
        proc_list=AsyncMock(return_value={"procs": [{"proc_id": "proc", "pid": 42}]}),
    )
    remote = SimpleNamespace(
        stdout=None, stdin=None, stderr=None, spool_gap=False, returncode=0, kill=AsyncMock(),
    )
    monkeypatch.setattr(runner_client, "get_shared_runner_client", lambda _: client)
    monkeypatch.setattr(runner_client.RemoteProcess, "attach", AsyncMock(return_value=remote))
    try:
        result = await adopted.reattach_turn_from_runner({"payload": payload})
        assert result["reattached"]
        expected, foreign = ("foo", "foo__orch") if legacy else ("foo__orch", "foo")
        assert adopted._expected_servers == original._expected_servers == {expected, "orchestra"}
        assert adopted._mcp_status({"name": expected, "status": "ready"}) == []
        assert adopted._mcp_status({"name": foreign, "status": "ready"})[0].type == "error"
    finally:
        await adopted.disconnect()
