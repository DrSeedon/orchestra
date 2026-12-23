import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app import backend_claude, db, models, pipeline, runtime_registry
from app.routes import system


@pytest.fixture
def profiles(tmp_path, monkeypatch):
    home = tmp_path / "home"
    project = tmp_path / "project"
    for path in (home, project):
        path.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setenv("T3_VPS_ROOT", str(tmp_path / "runtime"))
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "state" / "test.sqlite")
    db.init_db()

    codex = project / "private" / "account"
    claude = project / "private" / "profile"
    codex.mkdir(parents=True)
    claude.mkdir()
    registry_target = project / "account-settings.json"
    registry = project / "catalog.json"
    registry.symlink_to(registry_target)
    legacy = project / "profile-settings.json"
    monkeypatch.setenv("ORCHESTRA_PROVIDER_ACCOUNTS_FILE", str(registry))
    monkeypatch.setenv("ORCHESTRA_CLAUDE_PROFILES_FILE", str(legacy))
    registry_target.write_text(json.dumps({"accounts": {
        "sample-account": {
            "provider": "codex", "display_name": "Sample account", "auth_home": str(codex),
            "proxy_url": "http://127.0.0.1:19000",
        },
    }}))
    legacy.write_text(json.dumps({"profiles": {
        "sample-profile": {
            "display_name": "Sample profile", "config_dir": str(claude),
            "proxy_url": "http://127.0.0.1:19000",
        },
    }}))
    ordinary = project / "ordinary"
    ordinary.mkdir()
    alias = project / "profile-alias"
    alias.symlink_to(claude, target_is_directory=True)

    monkeypatch.setattr(system, "_get_allowed_roots", lambda: [str(project)])
    monkeypatch.setattr(system, "is_owner_mode", lambda: True)
    app = FastAPI()
    app.include_router(system.router)
    with TestClient(app) as client:
        yield SimpleNamespace(
            client=client, project=project, codex=codex, claude=claude, alias=alias,
            registry=registry, registry_target=registry_target, legacy=legacy, ordinary=ordinary,
        )


def test_private_catalogs_and_homes_are_hidden_from_file_routes(profiles):
    project = profiles.project
    names = (".credentials.json", ".claude.json", "provider_accounts.json", "claude_profiles.json")
    named_paths = [project / name for name in names]
    private_files = [profiles.codex / "settings.txt", profiles.claude / "state.txt"]
    for path in [*named_paths, *private_files]:
        path.write_text("synthetic private data")

    ordinary = profiles.ordinary / "readme.txt"
    ordinary.write_text("ordinary text")
    (project / "ordinary-link").symlink_to(ordinary)
    hidden_links = []
    for index, target in enumerate([*named_paths, *private_files, profiles.registry, profiles.legacy]):
        link = project / f"private-link-{index}.txt"
        link.symlink_to(target)
        hidden_links.append(link)
    (profiles.claude / "public-link").symlink_to(ordinary)

    denied = [
        *named_paths, *private_files, *hidden_links, profiles.registry, profiles.registry_target,
        profiles.legacy, profiles.alias / "state.txt", profiles.alias / "public-link",
        profiles.ordinary / ".." / profiles.registry.name,
    ]
    for path in denied:
        assert system._safe_file_target(str(path)) is None
        for route in ("content", "raw"):
            response = profiles.client.get(f"/api/files/{route}", params={"path": str(path)})
            assert response.status_code == 403
            assert response.json() == {"error": "access denied"}

    for path in (profiles.codex, profiles.claude, profiles.alias):
        assert profiles.client.get("/api/files", params={"path": str(path)}).status_code == 403
    listing = profiles.client.get("/api/files", params={"path": str(project)})
    assert {entry["name"] for entry in listing.json()} == {"ordinary", "ordinary-link", "private"}
    for path in (ordinary, project / "ordinary-link"):
        assert profiles.client.get("/api/files/raw", params={"path": str(path)}).text == "ordinary text"
        response = profiles.client.get("/api/files/content", params={"path": str(path)})
        assert response.json()["content"] == "ordinary text"


@pytest.mark.parametrize("target", ["codex", "claude", "ancestor", "descendant", "alias"])
def test_legacy_profile_upsert_rejects_overlaps_without_changing_saved_row(profiles, target):
    targets = {
        "codex": profiles.codex, "claude": profiles.claude, "ancestor": profiles.claude.parent,
        "descendant": profiles.codex / "nested", "alias": profiles.alias,
    }
    db.upsert_profile("sample", str(profiles.ordinary))
    with pytest.raises(ValueError, match="config_dir overlaps"):
        db.upsert_profile("sample", str(targets[target]))
    assert db.get_profile("sample")["config_dir"] == str(profiles.ordinary)


def test_profile_http_errors_are_controlled_and_ordinary_profiles_work(profiles):
    response = profiles.client.post("/api/profiles", json={"name": "sample", "config_dir": str(profiles.alias)})
    assert response.status_code == 400
    assert response.json() == {"error": "config_dir overlaps an isolated provider account home"}
    assert db.get_profile("sample") is None

    for config_dir in (str(profiles.ordinary), ""):
        response = profiles.client.post("/api/profiles", json={"name": "sample", "config_dir": config_dir})
        assert response.status_code == 200
        assert response.json()["warning"] is None
        assert db.get_profile("sample")["config_dir"] == config_dir


def _build_context(profiles, **overrides):
    return runtime_registry.BackendBuildContext(**{
        "model": models.SONNET55_MODEL, "provider": "claude", "cwd": str(profiles.project),
        "system_prompt": "", "resume_session_id": None, "mcp_servers": {}, "is_orchestrator": False,
        "scope": str(profiles.project), "pipeline": "default", "role": "worker", "profile": "sample",
        "effort": None, "context_limit": 0, **overrides,
    })


@pytest.mark.parametrize("source", ["legacy", "legacy_mcp", "relative_override"])
def test_nonisolated_factory_rejects_before_user_mcp_read_or_backend_construction(
    profiles, monkeypatch, source,
):
    saved = profiles.ordinary if source == "relative_override" else profiles.alias
    override = {"legacy": "", "legacy_mcp": str(profiles.ordinary), "relative_override": "profile-alias"}[source]
    # Existing rows may predate the upsert guard.
    with db._conn() as conn:
        conn.execute("INSERT INTO profiles (name, config_dir) VALUES (?, ?)", ("sample", str(saved)))
    monkeypatch.setattr(pipeline, "get_role", lambda *_: SimpleNamespace(inherit_claude_md=True, mcp_servers="all"))
    read_user = Mock()
    construct = Mock()
    monkeypatch.setattr(runtime_registry, "_load_user_mcp_servers", read_user)
    monkeypatch.setattr(backend_claude, "ClaudeBackend", construct)

    with pytest.raises(ValueError, match="config_dir overlaps"):
        runtime_registry.build_backend("claude", _build_context(profiles, config_dir_override=override))

    read_user.assert_not_called()
    construct.assert_not_called()


def test_factory_keeps_ordinary_and_registered_isolated_profiles_working(profiles, monkeypatch):
    monkeypatch.setattr(pipeline, "get_role", lambda *_: SimpleNamespace(inherit_claude_md=True, mcp_servers="all"))
    db.upsert_profile("sample", str(profiles.ordinary))
    (profiles.ordinary / ".claude.json").write_text(json.dumps({
        "mcpServers": {"sample": {"command": "sample-tool", "args": []}},
    }))
    ordinary = runtime_registry.build_backend("claude", _build_context(profiles))
    assert Path(ordinary._config_dir) == profiles.ordinary
    assert ordinary._user_mcp_servers["sample"]["command"] == "sample-tool"

    try:
        models.reload_claude_profile_models()
        model = models.resolve_model("sample-profile")
        isolated = runtime_registry.build_backend("claude", _build_context(profiles, model=model))
        assert Path(isolated._config_dir) == profiles.claude
    finally:
        profiles.legacy.write_text("{}")
        models.reload_claude_profile_models()
