"""Model list display reads, isolation and parity with the live flag policy."""

import asyncio
import json
import sqlite3

import pytest
from fastapi import Response

from app import db, models
from app.model_catalog import CATALOG_KV_KEY
from app.routes import system


MODEL = "claude-sonnet-5-6[1m]"
OFF = {"dashboard": False, "agents": False}


@pytest.fixture(autouse=True)
def isolated_settings(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "settings.db")
    monkeypatch.setenv("ORCHESTRA_DB_PATH", str(db.DB_PATH))
    monkeypatch.setenv("ORCHESTRA_HOME", str(tmp_path))
    monkeypatch.setenv("ORCHESTRA_DISABLED_PROVIDERS_FILE", str(tmp_path / "disabled.json"))
    monkeypatch.setenv("ORCHESTRA_PROVIDER_ACCOUNTS_FILE", str(tmp_path / "accounts.json"))
    monkeypatch.setenv("ORCHESTRA_CLAUDE_PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setenv("GEMINI_WEB_AUTH_FILE", str(tmp_path / "missing.json"))
    for name in ("PROVIDERS", "PROVIDER_ACCOUNTS", "CLAUDE_PROFILES"):
        monkeypatch.delenv(f"ORCHESTRA_DISABLED_{name}", raising=False)


def dashboard():
    result = asyncio.run(system.list_models(Response()))
    return {entry["id"]: entry for entry in result["models"]}


def catalog():
    result = asyncio.run(system.get_models_catalog())
    return {entry["id"]: entry for entry in result["catalog"]}


@pytest.fixture
def sql_trace(monkeypatch):
    connections = []
    connect = sqlite3.connect

    def trace(*args, **kwargs):
        connection = connect(*args, **kwargs)
        statements = []
        connections.append(statements)
        connection.set_trace_callback(statements.append)
        return connection

    monkeypatch.setattr(sqlite3, "connect", trace)
    return connections


def read_count(connections, key):
    return sum(sql.startswith("SELECT") and f"'{key}'" in sql
               for statements in connections for sql in statements)


@pytest.mark.parametrize("handler", [dashboard, catalog])
def test_one_settings_read_per_list_and_fresh_next_request(handler, sql_trace):
    db.init_db()
    for enabled in (True, False, True):
        db.kv_set(models.MODEL_FLAGS_KV_KEY, json.dumps({MODEL: {"dashboard": enabled}}))
        sql_trace.clear()
        rows = handler()
        if handler is dashboard:
            assert (MODEL in rows) == enabled
        else:
            assert rows[MODEL]["flags"]["dashboard"] == enabled
        for key in (models.MODEL_FLAGS_KV_KEY, models.DISABLED_PROVIDERS_KV_KEY):
            assert read_count(sql_trace, key) == 1


def test_snapshot_is_immutable_and_does_not_affect_live_admission():
    db.init_db()
    snapshot = models.model_display_snapshot()
    with pytest.raises(TypeError):
        snapshot.flags[MODEL]["dashboard"] = False
    with pytest.raises(TypeError):
        snapshot.flags[MODEL] = OFF
    models.set_provider_disabled("anthropic", True)
    assert snapshot.flags[MODEL]["dashboard"] and not snapshot.providers.disabled
    assert models.get_model_flags(MODEL) == OFF
    with pytest.raises(ValueError, match="disabled"):
        models.ensure_dashboard_visible(MODEL)
    with pytest.raises(ValueError, match="disabled"):
        models.ensure_spawn_allowed(MODEL)
    assert MODEL not in dashboard()


def test_catalog_matches_every_live_flag_and_provider_with_file_precedence(tmp_path, monkeypatch):
    db.init_db()
    db.kv_set(models.MODEL_FLAGS_KV_KEY, json.dumps({
        mid: {"dashboard": True, "agents": True} for mid in models.MODEL_SPECS
    }))
    db.kv_set(models.DISABLED_PROVIDERS_KV_KEY, '["openai"]')
    monkeypatch.setenv("ORCHESTRA_DISABLED_PROVIDERS", "xai,unknown")
    path = tmp_path / "disabled.json"
    path.write_text('{"disabled_providers":["anthropic"]}')
    response = asyncio.run(system.get_models_catalog())
    assert response["disabled_providers"] == ["claude", "grok"]
    assert [row["id"] for row in response["catalog"]] == list(models.MODEL_SPECS)
    for row in response["catalog"]:
        spec = models.get_model_spec(row["id"])
        assert row["flags"] == models.get_model_flags(spec.id)
        assert row["provider_disabled"] == system._catalog_provider_disabled(spec)
    path.write_text("{")
    assert asyncio.run(system.get_models_catalog())["disabled_providers"] == ["codex", "grok"]


def test_missing_table_and_invalid_json_recover_on_next_request():
    assert MODEL in dashboard()
    db.init_db()
    for raw in ("{", "[]"):
        db.kv_set(models.MODEL_FLAGS_KV_KEY, raw)
        assert catalog()[MODEL]["flags"]["dashboard"]
    models.set_model_flags(MODEL, dashboard=False)
    assert MODEL not in dashboard()
    assert not catalog()[MODEL]["flags"]["dashboard"]


def test_refreshed_harness_record_still_controls_visibility():
    db.init_db()
    mid = "test/display:free"
    assert mid not in catalog()
    models.register_model(models.ModelSpec(
        id=mid, name="Test", runtime="harness", provider="openrouter", supported_parameters=("tools",),
    ))
    try:
        assert catalog()[mid]["flags"] == OFF
        models.set_model_flags(mid, dashboard=True)
        for available in (True, False, True):
            record = {"id": mid, "harness_eligible": True, "available": available}
            db.kv_set(CATALOG_KV_KEY, json.dumps({"models": [record]}))
            assert (mid in dashboard()) == available
            assert catalog()[mid]["available"] == available
    finally:
        models.unregister_model(mid)
    assert mid not in catalog()


def test_isolated_account_uses_own_latch_and_preserves_scope(tmp_path):
    db.init_db()
    scope = str(tmp_path / "project")
    base = "gpt-6.3-astra"
    mid = f"test-account/{base}"
    config = tmp_path / "accounts.json"
    config.write_text(json.dumps({"accounts": {"test-account": {
        "provider": "codex", "display_name": "Test", "auth_home": str(tmp_path / "isolated"),
        "allowed_scopes": [scope], "allow_agents": False, "models": [{"underlying": base}],
    }}}))
    try:
        assert models.reload_provider_account_models()["models"] == 1
        models.set_provider_disabled("codex", True)
        models.set_model_flags(mid, dashboard=True, agents=True)
        assert dashboard()[mid]["allowed_scopes"] == [scope]
        assert models.get_model_flags(mid, scope=str(tmp_path / "other")) == OFF
        row = catalog()[mid]
        assert row["flags"] == {"dashboard": True, "agents": False}
        assert not row["provider_disabled"]
        latch = tmp_path / "disabled_provider_accounts.json"
        latch.write_text("{")
        assert catalog()[mid]["provider_disabled"]
        assert mid not in dashboard()
        latch.write_text('{"disabled_provider_accounts":[]}')
        assert mid in dashboard()
    finally:
        config.write_text("{}")
        models.reload_provider_account_models()


def test_catalog_reads_each_isolated_latch_once_for_multiple_models(tmp_path, sql_trace, monkeypatch):
    db.init_db()
    profiles = tmp_path / "profiles.json"
    accounts = tmp_path / "accounts.json"
    profiles.write_text(json.dumps({"profiles": {"test-profile": {
        "display_name": "Profile", "config_dir": str(tmp_path / "profile"),
        "models": [{"underlying": MODEL}, {"underlying": "claude-opus-5-6[1m]"}],
    }}}))
    accounts.write_text(json.dumps({"accounts": {"test-account": {
        "provider": "codex", "display_name": "Account", "auth_home": str(tmp_path / "account"),
        "models": [{"underlying": "gpt-6.3-astra"}, {"underlying": "gpt-6.2-sol"}],
    }}}))
    try:
        assert models.reload_claude_profile_models()["models"] == 2
        assert models.reload_provider_account_models()["models"] == 2
        monkeypatch.setenv("ORCHESTRA_DISABLED_PROVIDERS", "claude,codex")
        for disabled in (False, True):
            if disabled:
                monkeypatch.setenv("ORCHESTRA_DISABLED_CLAUDE_PROFILES", "test-profile")
                monkeypatch.setenv("ORCHESTRA_DISABLED_PROVIDER_ACCOUNTS", "test-account")
            sql_trace.clear()
            rows = catalog()
            assert read_count(sql_trace, models.DISABLED_CLAUDE_PROFILES_KV_KEY) == 1
            assert read_count(sql_trace, models.DISABLED_PROVIDER_ACCOUNTS_KV_KEY) == 1
            for mid in (f"test-profile/{MODEL}", "test-account/gpt-6.3-astra"):
                assert rows[mid]["provider_disabled"] == disabled
                assert rows[mid]["flags"] == models.get_model_flags(mid)
                assert rows[mid]["flags"]["dashboard"] != disabled
    finally:
        profiles.write_text("{}")
        accounts.write_text("{}")
        models.reload_claude_profile_models()
        models.reload_provider_account_models()
