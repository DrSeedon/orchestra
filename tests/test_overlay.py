"""Tests for Stage 1A Public Core + Private Overlay (ORCHESTRA_OVERLAY_DIR)."""
from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient
import pytest
import yaml

from app import db, forbidden_strings, kb_index, overlay, pipeline, project_catalog, temp_rules
from app.auth import create_session
from app.main import app as fastapi_app
from app.manager import ROLE_SYSTEM_PROMPT, SessionManager

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLES_OVERLAY = REPO_ROOT / "examples" / "overlay"


@pytest.fixture(autouse=True)
def _clean_overlay_env(monkeypatch):
    monkeypatch.delenv(overlay.ENV_VAR, raising=False)
    monkeypatch.delenv("ORCHESTRA_PROJECT_CATALOG", raising=False)
    monkeypatch.delenv(forbidden_strings.ENV_VAR, raising=False)
    overlay.reset_cache()
    project_catalog.reset_cache()
    pipeline.load_pipeline.cache_clear()
    yield
    overlay.reset_cache()
    project_catalog.reset_cache()
    pipeline.load_pipeline.cache_clear()


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _make_valid_overlay(base: Path) -> Path:
    _write(
        base / "overlay.yaml",
        yaml.safe_dump(
            {
                "overlay_schema_version": 1,
                "name": "overlay-demo",
                "projects": {
                    "project-a": {"scope": "/srv/project-a"},
                },
            },
            sort_keys=False,
        ),
    )
    _write(
        base / "projects.yaml",
        yaml.safe_dump(
            {
                "version": 1,
                "projects": [
                    {
                        "tag": "project-a",
                        "name": "Project A",
                        "scope": "/srv/project-a",
                        "write_namespace": "project-a",
                        "namespaces": {"project-a": ""},
                        "archived": False,
                    }
                ],
            },
            sort_keys=False,
        ),
    )
    _write(base / "global" / "rules.d" / "10-second.md", "GLOBAL_RULE_SECOND")
    _write(base / "global" / "rules.d" / "00-first.md", "GLOBAL_RULE_FIRST")
    _write(base / "global" / "prompts.d" / "00-global-prompt.md", "GLOBAL_PROMPT_SNIPPET")
    _write(
        base / "global" / "kb.d" / "README.md",
        "- [ops](ops.md) — Global overlay operations guide\n",
    )
    _write(base / "global" / "kb.d" / "ops.md", "# Global Ops\nSynthetic content.\n")

    _write(base / "projects" / "project-a" / "rules.d" / "00-a.md", "PROJECT_A_RULE")
    _write(base / "projects" / "project-a" / "prompts.d" / "00-a.md", "PROJECT_A_PROMPT")
    _write(
        base / "projects" / "project-a" / "kb.d" / "README.md",
        "- [a-guide](a-guide.md) — Project A private KB topic\n",
    )
    _write(base / "projects" / "project-a" / "kb.d" / "a-guide.md", "# Project A Guide\n")

    _write(
        base / "projects" / "project-b" / "project.yaml",
        yaml.safe_dump({"scope": "/srv/project-b"}, sort_keys=False),
    )
    _write(base / "projects" / "project-b" / "rules.d" / "00-b.md", "PROJECT_B_RULE")
    _write(base / "projects" / "project-b" / "prompts.d" / "00-b.md", "PROJECT_B_PROMPT")
    _write(base / "projects" / "project-b" / "kb.d" / "b-secret.md", "# Project B Secret Topic\n")

    _write(
        base / "ui" / "widgets.json",
        json.dumps(
            {
                "schema_version": 1,
                "widgets": [
                    {
                        "id": "demo-pill",
                        "type": "status_pill",
                        "slot": "header",
                        "label": "Demo",
                        "status": "ok",
                        "tone": "ok",
                        "order": 1,
                    },
                    {
                        "id": "demo-quota",
                        "type": "quota_slot",
                        "slot": "header",
                        "label": "Quota",
                        "provider": "demo-provider",
                        "metric": "daily",
                        "order": 2,
                    },
                ],
            }
        ),
    )
    _write(base / "security" / "public-forbidden-strings.txt", "# demo\nci:synthetic-secret-token\n")
    return base


# ── 1. Autonomous public defaults when ORCHESTRA_OVERLAY_DIR is unset ──────


def test_unset_overlay_runs_autonomously_on_public_defaults(tmp_path):
    assert overlay.overlay_root() is None
    assert overlay.overlay_projects_file() is None
    assert overlay.overlay_temp_rules_file() is None
    assert overlay.overlay_global_rules_dir() is None
    assert overlay.overlay_global_prompts_dir() is None
    assert overlay.overlay_global_kb_dir() is None
    assert overlay.overlay_pipelines_dir() is None
    assert overlay.overlay_security_forbidden_file() is None
    assert overlay.overlay_widgets() == []
    assert not overlay.overlay_project_dirs("/srv/example-app")

    status = overlay.overlay_status()
    assert status["configured"] is False
    assert status["active"] is False
    assert status["healthy"] is True
    assert status["degraded"] is False
    assert status["fallback"] == "none"
    assert status["error"] is None

    prompt = ROLE_SYSTEM_PROMPT("default", "worker", str(tmp_path))
    assert "<overlay-context>" not in prompt
    assert kb_index.kb_index_block(str(tmp_path)) == ""


# ── 2. Valid open-source template examples/overlay/ ────────────────────────


def test_examples_overlay_template_loads_and_validates(monkeypatch, tmp_path):
    assert EXAMPLES_OVERLAY.is_dir()
    monkeypatch.setenv(overlay.ENV_VAR, str(EXAMPLES_OVERLAY))

    assert overlay.overlay_root() == EXAMPLES_OVERLAY.resolve()
    status = overlay.overlay_status()
    assert status["configured"] is True
    assert status["active"] is True
    assert status["healthy"] is True
    assert status["degraded"] is False
    assert status["schema_version"] == 1
    assert status["error"] is None

    assert overlay.overlay_projects_file() == (EXAMPLES_OVERLAY / "projects.yaml").resolve()
    assert overlay.overlay_global_rules_dir() == (EXAMPLES_OVERLAY / "global" / "rules.d").resolve()
    assert overlay.overlay_global_kb_dir() == (EXAMPLES_OVERLAY / "global" / "kb.d").resolve()
    assert (
        overlay.overlay_security_forbidden_file()
        == (EXAMPLES_OVERLAY / "security" / "public-forbidden-strings.txt").resolve()
    )

    # Project mapping & catalog integration
    assert overlay.resolve_project_id("/srv/example-app") == "example-app"
    dirs = overlay.overlay_project_dirs("/srv/example-app")
    assert dirs.project_id == "example-app"
    assert dirs.rules_dir == (EXAMPLES_OVERLAY / "projects" / "example-app" / "rules.d").resolve()

    assert project_catalog.catalog_path() == (EXAMPLES_OVERLAY / "projects.yaml").resolve()
    cat = project_catalog.catalog()
    assert cat.by_tag("example-app") is not None
    assert cat.by_scope("/srv/example-app").tag == "example-app"

    # Explicit ORCHESTRA_PROJECT_CATALOG env override still wins over overlay
    custom_cat = _write(
        tmp_path / "override-projects.yaml",
        yaml.safe_dump({"version": 1, "projects": []}, sort_keys=False),
    )
    monkeypatch.setenv("ORCHESTRA_PROJECT_CATALOG", str(custom_cat))
    assert project_catalog.catalog_path() == custom_cat

    # Forbidden strings picks up overlay list unless explicitly overridden
    assert forbidden_strings.list_path() == (
        EXAMPLES_OVERLAY / "security" / "public-forbidden-strings.txt"
    ).resolve()
    custom_forbid = _write(tmp_path / "forbid.txt", "demo\n")
    monkeypatch.setenv(forbidden_strings.ENV_VAR, str(custom_forbid))
    assert forbidden_strings.list_path() == custom_forbid

    # Widgets validate cleanly
    widgets = overlay.overlay_widgets()
    assert len(widgets) == 3
    assert {w["type"] for w in widgets} == {"status_pill", "metric_badge", "link_chip"}


def test_json_manifest_fallback_supported(monkeypatch, tmp_path):
    root = tmp_path / "json-overlay"
    _write(
        root / "overlay.json",
        json.dumps(
            {
                "overlay_schema_version": 1,
                "projects": {"example-app": {"scope": "/srv/example-app"}},
            }
        ),
    )
    monkeypatch.setenv(overlay.ENV_VAR, str(root))
    assert overlay.overlay_root() == root.resolve()
    assert overlay.resolve_project_id("/srv/example-app") == "example-app"
    assert overlay.overlay_status()["healthy"] is True


# ── 3. Fail-safe validation & last-known-good fallback ─────────────────────


@pytest.mark.parametrize(
    "manifest_text",
    [
        "name: missing-version\n",
        "overlay_schema_version: 2\n",
        "overlay_schema_version: '1'\n",
        "overlay_schema_version: true\n",
        "overlay_schema_version: [unclosed\n",
        "- not-a-mapping\n",
    ],
)
def test_invalid_manifest_falls_back_to_base_without_crashing(monkeypatch, tmp_path, manifest_text):
    bad_dir = tmp_path / "bad-overlay"
    _write(bad_dir / "overlay.yaml", manifest_text)
    monkeypatch.setenv(overlay.ENV_VAR, str(bad_dir))

    assert overlay.overlay_root() is None
    assert overlay.overlay_widgets() == []
    status = overlay.overlay_status()
    assert status["configured"] is True
    assert status["active"] is False
    assert status["healthy"] is False
    assert status["degraded"] is True
    assert status["fallback"] == "base"
    assert status["error"]


def test_corrupt_update_falls_back_to_last_known_good_snapshot(monkeypatch, tmp_path):
    root = _make_valid_overlay(tmp_path / "lkg-overlay")
    monkeypatch.setenv(overlay.ENV_VAR, str(root))

    assert overlay.overlay_status()["healthy"] is True
    assert overlay.resolve_project_id("/srv/project-a") == "project-a"
    assert len(overlay.overlay_widgets()) == 2

    # Corrupt overlay.yaml on disk after a valid snapshot was cached
    _write(root / "overlay.yaml", "overlay_schema_version: 99\n:::broken\n")

    status = overlay.overlay_status()
    assert status["configured"] is True
    assert status["active"] is True
    assert status["healthy"] is False
    assert status["degraded"] is True
    assert status["fallback"] == "last_known_good"
    assert status["error"]
    # Last-known-good snapshot keeps operator control & widgets alive
    assert overlay.resolve_project_id("/srv/project-a") == "project-a"
    assert len(overlay.overlay_widgets()) == 2


def test_path_traversal_and_symlink_escape_rejected(monkeypatch, tmp_path):
    outside = _write(tmp_path / "outside-secret.md", "OUTSIDE_SECRET_DATA")

    # Case A: symlink escape inside global/rules.d
    ov_sym = _make_valid_overlay(tmp_path / "ov-sym")
    (ov_sym / "global" / "rules.d" / "99-escape.md").symlink_to(outside)
    monkeypatch.setenv(overlay.ENV_VAR, str(ov_sym))
    assert overlay.overlay_root() is None
    status = overlay.overlay_status()
    assert status["healthy"] is False
    assert status["fallback"] == "base"
    assert "escape" in (status["error"] or "").lower()

    # Case B: '..' traversal in overlay.yaml paths
    ov_dotdot = tmp_path / "ov-dotdot"
    _write(
        ov_dotdot / "overlay.yaml",
        yaml.safe_dump(
            {
                "overlay_schema_version": 1,
                "paths": {"projects": "../outside-secret.md"},
            }
        ),
    )
    monkeypatch.setenv(overlay.ENV_VAR, str(ov_dotdot))
    assert overlay.overlay_root() is None
    assert overlay.overlay_status()["healthy"] is False

    # Case C: duplicate scope conflict between two projects fails validation
    ov_conflict = tmp_path / "ov-conflict"
    _write(
        ov_conflict / "overlay.yaml",
        yaml.safe_dump(
            {
                "overlay_schema_version": 1,
                "projects": {
                    "alpha": {"scope": "/srv/shared"},
                    "beta": {"scope": "/srv/shared"},
                },
            }
        ),
    )
    monkeypatch.setenv(overlay.ENV_VAR, str(ov_conflict))
    assert overlay.overlay_root() is None
    assert "conflict" in (overlay.overlay_status()["error"] or "").lower()


# ── 4. Strict per-project isolation & deterministic snippet ordering ───────


def test_strict_per_project_isolation_across_rules_prompts_and_kb(monkeypatch, tmp_path):
    root = _make_valid_overlay(tmp_path / "iso-overlay")
    monkeypatch.setenv(overlay.ENV_VAR, str(root))

    prompt_a = ROLE_SYSTEM_PROMPT("default", "worker", "/srv/project-a")
    prompt_b = ROLE_SYSTEM_PROMPT("default", "worker", "/srv/project-b")
    prompt_c = ROLE_SYSTEM_PROMPT("default", "worker", "/srv/unmapped-project")

    # Project A gets global (sorted) + ONLY Project A
    assert "GLOBAL_RULE_FIRST" in prompt_a
    assert "GLOBAL_RULE_SECOND" in prompt_a
    assert prompt_a.index("GLOBAL_RULE_FIRST") < prompt_a.index("GLOBAL_RULE_SECOND")
    assert "GLOBAL_PROMPT_SNIPPET" in prompt_a
    assert "Global overlay operations guide" in prompt_a
    assert "PROJECT_A_RULE" in prompt_a
    assert "PROJECT_A_PROMPT" in prompt_a
    assert "Project A private KB topic" in prompt_a
    assert "PROJECT_B_RULE" not in prompt_a
    assert "PROJECT_B_PROMPT" not in prompt_a
    assert "Project B Secret Topic" not in prompt_a

    # Project B gets global + ONLY Project B (resolved via projects/project-b/project.yaml)
    assert "GLOBAL_RULE_FIRST" in prompt_b
    assert "PROJECT_B_RULE" in prompt_b
    assert "PROJECT_B_PROMPT" in prompt_b
    assert "Project B Secret Topic" in prompt_b
    assert "PROJECT_A_RULE" not in prompt_b
    assert "PROJECT_A_PROMPT" not in prompt_b
    assert "Project A private KB topic" not in prompt_b

    # Unmapped project gets global, NEVER Project A or Project B
    assert "GLOBAL_RULE_FIRST" in prompt_c
    assert "PROJECT_A_RULE" not in prompt_c
    assert "PROJECT_B_RULE" not in prompt_c
    assert not overlay.overlay_project_dirs("/srv/unmapped-project")


# ── 5. Public-core coding worker isolation (2 isolation modes) ─────────────


def test_public_core_coding_worker_isolation_and_orchestrator_access(monkeypatch, tmp_path):
    root = _make_valid_overlay(tmp_path / "core-iso-overlay")
    # Also map REPO_ROOT to an overlay project to prove even matched project rules stay isolated
    _write(
        root / "projects" / "core-ops" / "project.yaml",
        yaml.safe_dump({"scope": str(REPO_ROOT)}, sort_keys=False),
    )
    _write(root / "projects" / "core-ops" / "rules.d" / "00-core.md", "CORE_PRIVATE_OPS_RULE")
    _write(root / "projects" / "core-ops" / "prompts.d" / "00-core.md", "CORE_PRIVATE_OPS_PROMPT")
    _write(root / "projects" / "core-ops" / "kb.d" / "core-ops.md", "# Core Private KB\n")
    monkeypatch.setenv(overlay.ENV_VAR, str(root))

    # Mode 1: Ordinary coding worker on public core REPO_ROOT receives ZERO overlay rules/prompts/KB
    worker_core_prompt = ROLE_SYSTEM_PROMPT("default", "worker", str(REPO_ROOT))
    assert "<overlay-context>" not in worker_core_prompt
    assert "GLOBAL_RULE_FIRST" not in worker_core_prompt
    assert "GLOBAL_PROMPT_SNIPPET" not in worker_core_prompt
    assert "CORE_PRIVATE_OPS_RULE" not in worker_core_prompt
    assert "CORE_PRIVATE_OPS_PROMPT" not in worker_core_prompt
    assert "Global overlay operations guide" not in worker_core_prompt
    assert "Core Private KB" not in worker_core_prompt

    # Linked git worktree of REPO_ROOT is ALSO treated as public core scope
    fake_wt = tmp_path / "linked-core-wt"
    fake_wt.mkdir()
    gitdir_target = REPO_ROOT / ".git"
    if gitdir_target.is_file():
        # Running inside a worktree: extract real common .git/worktrees/<name>
        gitdir_line = gitdir_target.read_text(encoding="utf-8").splitlines()[0]
        _write(fake_wt / ".git", gitdir_line + "\n")
    else:
        _write(fake_wt / ".git", f"gitdir: {REPO_ROOT / '.git' / 'worktrees' / 'wt-demo'}\n")
    assert overlay.is_public_core_scope(str(fake_wt)) is True
    wt_worker_prompt = ROLE_SYSTEM_PROMPT("default", "worker", str(fake_wt))
    assert "<overlay-context>" not in wt_worker_prompt
    assert "GLOBAL_RULE_FIRST" not in wt_worker_prompt
    assert "CORE_PRIVATE_OPS_RULE" not in wt_worker_prompt
    assert "Global overlay operations guide" not in wt_worker_prompt

    # Mode 2a: Orchestrator on REPO_ROOT receives global + core-ops overlay context
    orch_core_prompt = ROLE_SYSTEM_PROMPT("default", "orchestrator", str(REPO_ROOT))
    assert "<overlay-context>" in orch_core_prompt
    assert "GLOBAL_RULE_FIRST" in orch_core_prompt
    assert "CORE_PRIVATE_OPS_RULE" in orch_core_prompt
    assert "CORE_PRIVATE_OPS_PROMPT" in orch_core_prompt
    assert "Global overlay operations guide" in orch_core_prompt
    assert "Core Private KB" in orch_core_prompt
    # Still isolated from unrelated projects
    assert "PROJECT_A_RULE" not in orch_core_prompt
    assert "PROJECT_B_RULE" not in orch_core_prompt

    # Mode 2b: Explicit incident/ops worker (allow_overlay_context=True) on REPO_ROOT receives overlay
    ops_worker_prompt = ROLE_SYSTEM_PROMPT(
        "default", "worker", str(REPO_ROOT), allow_overlay_context=True
    )
    assert "GLOBAL_RULE_FIRST" in ops_worker_prompt
    assert "CORE_PRIVATE_OPS_RULE" in ops_worker_prompt
    assert "Core Private KB" in ops_worker_prompt

    # SessionManager.assemble_prompt honors both modes
    mgr = SessionManager.__new__(SessionManager)
    assembled_coding, _ = mgr.assemble_prompt(
        pipeline="default",
        role="worker",
        scope=str(REPO_ROOT),
        is_orch=False,
        name="coding-worker",
        owned_dirs=[],
        branch="task-demo",
        stored_overlay="",
        old_prompt="",
        allow_missing_layout=True,
    )
    assert "GLOBAL_RULE_FIRST" not in assembled_coding
    assert "CORE_PRIVATE_OPS_RULE" not in assembled_coding

    assembled_ops, _ = mgr.assemble_prompt(
        pipeline="default",
        role="worker",
        scope=str(REPO_ROOT),
        is_orch=False,
        name="ops-worker",
        owned_dirs=[],
        branch="task-demo",
        stored_overlay="",
        old_prompt="",
        allow_missing_layout=True,
        allow_overlay_context=True,
    )
    assert "GLOBAL_RULE_FIRST" in assembled_ops
    assert "CORE_PRIVATE_OPS_RULE" in assembled_ops


# ── 6. Overlay pipelines & temp-rules.yaml layering ────────────────────────


def test_overlay_pipeline_layers_over_public_default(monkeypatch, tmp_path):
    root = _make_valid_overlay(tmp_path / "pipe-overlay")
    pipe_dir = root / "pipelines" / "overlay-ops"
    _write(
        pipe_dir / "pipeline.yaml",
        yaml.safe_dump(
            {
                "name": "overlay-ops",
                "description": "Synthetic overlay pipeline",
                "validation": "fail-open",
                "defaults": {"model": "hubsol", "skills": []},
                "roles": {
                    "orchestrator": {"kind": "orchestrator", "label": "Ops Lead", "can_spawn": ["worker"]},
                    "worker": {"kind": "worker", "label": "Ops Worker"},
                },
            },
            sort_keys=False,
        ),
    )
    _write(pipe_dir / "prompts" / "roles" / "worker.md", "OVERLAY_CUSTOM_WORKER_ROLE")
    monkeypatch.setenv(overlay.ENV_VAR, str(root))

    listed = {item["name"]: item for item in pipeline.list_pipelines()}
    assert "default" in listed and listed["default"]["valid"] is True
    assert "overlay-ops" in listed and listed["overlay-ops"]["valid"] is True

    prompt = pipeline.build_system_prompt("overlay-ops", "worker", "/srv/project-a")
    assert "OVERLAY_CUSTOM_WORKER_ROLE" in prompt
    # Inherited base.md from public default pipeline
    assert "<platform>" in prompt
    assert "PROJECT_A_RULE" in prompt


def test_overlay_temp_rules_override_for_global_scope(monkeypatch, tmp_path):
    root = _make_valid_overlay(tmp_path / "tr-overlay")
    _write(
        root / "temp-rules.yaml",
        yaml.safe_dump(
            {
                "rules": [
                    {
                        "id": "rule-overlay-demo",
                        "project": "*",
                        "mode": "expires",
                        "expires_at": "2099-01-01T00:00:00+00:00",
                        "targets": ["all"],
                        "author": "Orchestra-orchestrator",
                        "created_at": "2026-12-14T00:00:00+00:00",
                        "text": "Synthetic global overlay temp rule",
                        "reason": "test coverage",
                        "failure_bucket": "skill_or_rules",
                    }
                ]
            },
            sort_keys=False,
        ),
    )
    monkeypatch.setenv(overlay.ENV_VAR, str(root))
    assert temp_rules._path(temp_rules.ORCHESTRA_SCOPE) == (root / "temp-rules.yaml").resolve()
    block = temp_rules.active_block(
        role="orchestrator", is_orch=True, scope="/srv/project-a", name="demo-orch"
    )
    assert "Synthetic global overlay temp rule" in block


# ── 7. Declarative UI widgets security & GET /api/overlay/widgets contract ─


def test_declarative_widgets_accept_allowlisted_and_reject_injections(monkeypatch, tmp_path):
    root = _make_valid_overlay(tmp_path / "widget-overlay")
    _write(
        root / "ui" / "widgets.json",
        json.dumps(
            {
                "schema_version": 1,
                "widgets": [
                    {
                        "id": "good-badge",
                        "type": "metric_badge",
                        "slot": "header",
                        "label": "Active Jobs",
                        "value": 7,
                        "unit": "jobs",
                        "tone": "info",
                    },
                    {
                        "id": "good-link",
                        "type": "link_chip",
                        "slot": "toolbar",
                        "label": "Docs",
                        "href": "https://example.org/docs",
                    },
                    {
                        "id": "bad-type",
                        "type": "raw_html",
                        "slot": "header",
                        "label": "Unsafe",
                    },
                    {
                        "id": "bad-onclick",
                        "type": "metric_badge",
                        "slot": "header",
                        "label": "Click",
                        "value": "1",
                        "onclick": "alert(1)",
                    },
                    {
                        "id": "bad-script-field",
                        "type": "status_pill",
                        "slot": "header",
                        "label": "Ok",
                        "status": "ok",
                        "script": "window.pwn()",
                    },
                    {
                        "id": "bad-html-label",
                        "type": "status_pill",
                        "slot": "header",
                        "label": "<script>alert(1)</script>",
                        "status": "ok",
                    },
                    {
                        "id": "bad-js-href",
                        "type": "link_chip",
                        "slot": "toolbar",
                        "label": "Trap",
                        "href": "javascript:alert(1)",
                    },
                    {
                        "id": "bad-proto-href",
                        "type": "link_chip",
                        "slot": "toolbar",
                        "label": "Proto",
                        "href": "//evil.example/x",
                    },
                ],
            }
        ),
    )
    monkeypatch.setenv(overlay.ENV_VAR, str(root))

    widgets = overlay.overlay_widgets()
    assert [w["id"] for w in widgets] == ["good-badge", "good-link"]
    status = overlay.overlay_status()
    assert status["widget_count"] == 2
    assert status["rejected_widgets"] == 6


def test_api_overlay_widgets_endpoint_contract_and_owner_auth(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "overlay_auth.db")
    db.init_db()
    client = TestClient(fastapi_app)

    # Unset overlay -> fail-safe empty list, owner mode enabled by default when auth disabled
    monkeypatch.delenv("DASHBOARD_USER", raising=False)
    monkeypatch.delenv("DASHBOARD_PASSWORD", raising=False)
    monkeypatch.delenv("OWNER_MODE", raising=False)

    res = client.get("/api/overlay/widgets")
    assert res.status_code == 200
    body = res.json()
    assert body["schema_version"] == 1
    assert body["widgets"] == []
    assert body["status"]["configured"] is False
    assert "root" not in body["status"]

    # Valid overlay -> returns validated widgets without leaking host root path
    root = _make_valid_overlay(tmp_path / "api-overlay")
    monkeypatch.setenv(overlay.ENV_VAR, str(root))
    res_ok = client.get("/api/overlay/widgets")
    assert res_ok.status_code == 200
    body_ok = res_ok.json()
    assert body_ok["schema_version"] == 1
    assert [w["id"] for w in body_ok["widgets"]] == ["demo-pill", "demo-quota"]
    assert body_ok["status"]["active"] is True
    assert "root" not in body_ok["status"]

    # Agent MCP session header is rejected (owner-only endpoint)
    res_agent = client.get("/api/overlay/widgets", headers={"x-orchestra-session-id": "sess-1"})
    assert res_agent.status_code == 403

    # Non-owner mode is rejected
    monkeypatch.setenv("OWNER_MODE", "0")
    res_non_owner = client.get("/api/overlay/widgets")
    assert res_non_owner.status_code == 403

    # With dashboard auth + OWNER_MODE=1: unauthenticated -> 401, internal token -> 403, owner cookie -> 200
    monkeypatch.setenv("DASHBOARD_USER", "owner")
    monkeypatch.setenv("DASHBOARD_PASSWORD", "test-pass-123")
    monkeypatch.setenv("OWNER_MODE", "1")
    monkeypatch.setenv("INTERNAL_TOKEN", "internal-test-token")

    assert client.get("/api/overlay/widgets").status_code == 401
    assert (
        client.get(
            "/api/overlay/widgets",
            headers={"Authorization": "Bearer internal-test-token"},
        ).status_code
        == 403
    )

    session_token = create_session("owner")
    authed_client = TestClient(fastapi_app, cookies={"session": session_token})
    res_authed = authed_client.get("/api/overlay/widgets")
    assert res_authed.status_code == 200
    assert len(res_authed.json()["widgets"]) == 2

    # Fail-safe empty widgets when overlay becomes invalid from scratch
    bad_dir = tmp_path / "broken-api-overlay"
    _write(bad_dir / "overlay.yaml", "overlay_schema_version: 999\n")
    monkeypatch.setenv(overlay.ENV_VAR, str(bad_dir))
    res_broken = authed_client.get("/api/overlay/widgets")
    assert res_broken.status_code == 200
    broken_body = res_broken.json()
    assert broken_body["widgets"] == []
    assert broken_body["status"]["degraded"] is True
    assert broken_body["status"]["fallback"] == "base"


def test_overlay_prompt_block_is_bounded(monkeypatch, tmp_path):
    root = _make_valid_overlay(tmp_path / "bounded-overlay")
    for idx in range(5):
        _write(root / "global" / "rules.d" / f"2{idx}-big.md", f"RULE_{idx}_" + ("x" * 12000))
    monkeypatch.setenv(overlay.ENV_VAR, str(root))

    from app.prompting import build_overlay_prompt_block

    block = build_overlay_prompt_block("/srv/project-a", role="worker", is_orchestrator=False)
    assert block.startswith("<overlay-context>\n")
    assert block.endswith("\n</overlay-context>")
    assert len(block) <= overlay.MAX_OVERLAY_PROMPT_CHARS
    assert "truncated" in block


@pytest.mark.parametrize("remaining_before_next", [0, 1, 52, 53])
def test_overlay_prompt_block_truncation_exact_boundaries(monkeypatch, remaining_before_next):
    from app.prompting import build_overlay_prompt_block

    cap = overlay.MAX_OVERLAY_PROMPT_CHARS
    open_tag = "<overlay-context>\n"
    close_tag = "\n</overlay-context>"
    notice = "\n[... overlay context truncated to prompt budget ...]"
    budget = cap - len(open_tag) - len(close_tag)

    heading = "Global rules"
    section_prefix = f"## {heading}\n\n"
    first_header = "### 00-first.md\n"
    first_text_len = budget - remaining_before_next - len(section_prefix) - len(first_header)
    assert first_text_len > 0

    sections = [
        (
            heading,
            (
                overlay.OverlaySnippet("00-first.md", Path("/synthetic/00-first.md"), "a" * first_text_len),
                overlay.OverlaySnippet("01-second.md", Path("/synthetic/01-second.md"), "b" * 200),
            ),
        )
    ]
    monkeypatch.setattr(overlay, "overlay_prompt_snippets", lambda *args, **kwargs: sections)

    block = build_overlay_prompt_block("/srv/project-a", role="worker", is_orchestrator=False)
    assert block.startswith(open_tag)
    assert block.endswith(close_tag)
    assert notice in block
    assert len(block) <= cap


def test_overlay_prompt_block_multibyte_and_project_section_boundary(monkeypatch):
    from app.prompting import build_overlay_prompt_block

    cap = overlay.MAX_OVERLAY_PROMPT_CHARS
    open_tag = "<overlay-context>\n"
    close_tag = "\n</overlay-context>"
    notice = "\n[... overlay context truncated to prompt budget ...]"
    budget = cap - len(open_tag) - len(close_tag)

    global_heading = "Global rules"
    project_heading = "Project project-a rules"
    first_prefix = f"## {global_heading}\n\n### 00-cyr.md\n"
    # Leave 10 chars before budget so the subsequent project section header pushes over budget
    # with remaining <= len(notice) + 32 and budget - used < len(notice).
    cyr_len = budget - 10 - len(first_prefix)
    assert cyr_len > 0

    sections = [
        (
            global_heading,
            (overlay.OverlaySnippet("00-cyr.md", Path("/synthetic/00-cyr.md"), "Ж" * cyr_len),),
        ),
        (
            project_heading,
            (overlay.OverlaySnippet("00-proj.md", Path("/synthetic/00-proj.md"), "П" * 200),),
        ),
    ]
    monkeypatch.setattr(overlay, "overlay_prompt_snippets", lambda *args, **kwargs: sections)

    block = build_overlay_prompt_block("/srv/project-a", role="worker", is_orchestrator=False)
    assert block.startswith(open_tag)
    assert block.endswith(close_tag)
    assert block.encode("utf-8").decode("utf-8") == block
    assert notice in block
    assert f"## {project_heading}" not in block
    assert len(block) <= cap


@pytest.mark.parametrize("cap", [0, 10, 36, 37, 38, 60, 89, 90, 150])
def test_overlay_prompt_block_small_cap_never_overflows(monkeypatch, cap):
    from app.prompting import build_overlay_prompt_block

    open_tag = "<overlay-context>\n"
    close_tag = "\n</overlay-context>"
    notice = "\n[... overlay context truncated to prompt budget ...]"
    monkeypatch.setattr(overlay, "MAX_OVERLAY_PROMPT_CHARS", cap)

    sections = [
        (
            "Global rules",
            (overlay.OverlaySnippet("00-rule.md", Path("/synthetic/00-rule.md"), "x" * 200),),
        )
    ]
    monkeypatch.setattr(overlay, "overlay_prompt_snippets", lambda *args, **kwargs: sections)

    block = build_overlay_prompt_block("/srv/project-a", role="worker", is_orchestrator=False)
    assert len(block) <= cap
    if cap <= len(open_tag) + len(close_tag):
        assert block == ""
    else:
        assert block.startswith(open_tag)
        assert block.endswith(close_tag)
        if cap >= len(open_tag) + len(close_tag) + len(notice):
            assert notice in block


# ── 8. Prompt default rule-writing destination points to private overlay ───


def test_default_prompts_direct_operational_rules_to_private_overlay():
    prompts = REPO_ROOT / ".orchestra" / "pipelines" / "default" / "prompts"
    code_quality = (prompts / "modules" / "code-quality.md").read_text(encoding="utf-8")
    orchestrator = (prompts / "roles" / "orchestrator.md").read_text(encoding="utf-8")
    worker = (prompts / "roles" / "worker.md").read_text(encoding="utf-8")

    assert "ORCHESTRA_OVERLAY_DIR" in code_quality
    assert "$ORCHESTRA_OVERLAY_DIR/global/rules.d/" in code_quality
    assert "ORCHESTRA_OVERLAY_DIR" in orchestrator
    assert "ORCHESTRA_OVERLAY_DIR" in worker
