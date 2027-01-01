"""Unit and integration tests for Worker Templates PR 1 (Core)."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
import uuid

from fastapi.testclient import TestClient
import pytest
import yaml

from app import (
    db,
    forbidden_strings,
    initial_deliveries,
    mcp_proof,
    mcp_stdio,
    overlay,
    pipeline,
    session as session_module,
    worker_templates,
)
from app.events import AgentEvent, InjectedMessage, MessageProvenance
from app.main import app as fastapi_app
from app.manager import SessionManager
from app.quota_gate import QuotaDecision, QuotaGateError

REPO_ROOT = Path(__file__).resolve().parents[1]


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _make_template_md(
    *,
    summary: str = "Review screen recording",
    inputs: list[str] | None = None,
    body: str = "1. Watch carefully.\n2. List defects.",
    extra: dict | None = None,
) -> str:
    meta: dict = {
        "summary": summary,
        "inputs": ["video", "duration"] if inputs is None else inputs,
    }
    if extra:
        meta.update(extra)
    return f"---\n{yaml.safe_dump(meta, sort_keys=False, allow_unicode=True)}---\n\n{body}\n"


def _make_overlay_dir(base: Path, *, project_id: str, project_scope: str) -> Path:
    _write(
        base / "overlay.yaml",
        yaml.safe_dump(
            {
                "overlay_schema_version": 1,
                "name": "test-overlay",
                "projects": {project_id: {"scope": project_scope}},
            },
            sort_keys=False,
        ),
    )
    return base


@pytest.fixture(autouse=True)
def _isolate_env(tmp_path, monkeypatch):
    monkeypatch.setenv("INTERNAL_TOKEN", "test-internal-token-wt")
    monkeypatch.delenv(overlay.ENV_VAR, raising=False)
    monkeypatch.delenv(forbidden_strings.ENV_VAR, raising=False)
    monkeypatch.delenv(forbidden_strings.PUBLIC_ENV_VAR, raising=False)
    monkeypatch.delenv("DASHBOARD_USER", raising=False)
    monkeypatch.delenv("DASHBOARD_PASSWORD", raising=False)
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "wt-test.db")
    db.init_db()
    overlay.reset_cache()
    pipeline.load_pipeline.cache_clear()
    yield
    overlay.reset_cache()
    pipeline.load_pipeline.cache_clear()


def _seed_session_row(
    *,
    sid: str,
    name: str,
    scope: str,
    role: str,
    is_orchestrator: bool,
    status: str = "idle",
    cwd: str | None = None,
    worktree_path: str = "",
    branch: str = "",
) -> dict:
    db.save_session(
        {
            "id": sid,
            "name": name,
            "scope": scope,
            "cwd": cwd or scope,
            "model": "hub-gemini-4-neon",
            "system_prompt": "",
            "status": status,
            "session_id": "",
            "cost_usd": 0.0,
            "role": role,
            "is_orchestrator": 1 if is_orchestrator else 0,
            "color": "",
            "created_at": "2026-12-25T00:00:00+00:00",
            "finished_at": None,
            "pipeline": "default",
            "worktree_path": worktree_path,
            "branch": branch,
            "total_turns": 0,
        }
    )
    return db.get_session(sid)


def _mcp_headers(sid: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {os.environ['INTERNAL_TOKEN']}",
        "X-Orchestra-Session-Id": sid,
        "X-Orchestra-Mcp-Proof": mcp_proof.issue_mcp_proof(sid),
    }


# ── 1. Schema, discovery, security & duplicate validation ─────────────────


def test_load_template_valid_and_deterministic_sha8(tmp_path):
    scope = tmp_path / "proj"
    raw = _make_template_md(
        summary="Triage incoming items",
        inputs=["batch", "items"],
        body="Check every item strictly.",
        extra={
            "description": "lifecycle=one-shot | triage",
            "owned_dirs": [".orchestra/tasks"],
            "models": ["hubneon", "hubastra"],
            "accept_criterion": "All items triaged",
        },
    )
    path = _write(scope / ".orchestra" / "worker-templates" / "triage.md", raw)
    expected_sha8 = hashlib.sha256(path.read_bytes()).hexdigest()[:8]

    tpl = worker_templates.load_template(str(scope), "triage", allow_overlay=False)
    assert tpl.id == "triage"
    assert tpl.sha8 == expected_sha8
    assert tpl.tier == "project"
    assert tpl.summary == "Triage incoming items"
    assert tpl.inputs == ("batch", "items")
    assert tpl.description == "lifecycle=one-shot | triage"
    assert tpl.owned_dirs == (".orchestra/tasks",)
    assert tpl.models == ("hubneon", "hubastra")
    assert tpl.accept_criterion == "All items triaged"
    assert tpl.body == "Check every item strictly."

    pinned = worker_templates.load_template(str(scope), f"triage@{expected_sha8}", allow_overlay=False)
    assert pinned.sha8 == expected_sha8

    with pytest.raises(worker_templates.TemplateChangedError) as exc_info:
        worker_templates.load_template(str(scope), "triage@00000000", allow_overlay=False)
    assert exc_info.value.status_code == 409
    assert exc_info.value.code == "TEMPLATE_CHANGED"


@pytest.mark.parametrize(
    "bad_key,bad_val",
    [
        ("model", "hubopus"),
        ("effort", "max"),
        ("mcp_servers", {"extra": {}}),
        ("system_prompt", "override"),
        ("disabled_tools", ["edit_file"]),
        ("accept_command", "pytest"),
        ("unknown_key", "abc"),
    ],
)
def test_forbidden_and_unknown_frontmatter_keys_refused(tmp_path, bad_key, bad_val):
    scope = tmp_path / "proj"
    _write(
        scope / ".orchestra" / "worker-templates" / "bad.md",
        _make_template_md(extra={bad_key: bad_val}),
    )
    with pytest.raises(worker_templates.WorkerTemplateError, match="disallowed frontmatter key"):
        worker_templates.load_template(str(scope), "bad")


def test_schema_required_fields_summary_limit_and_id_regex(tmp_path):
    scope = tmp_path / "proj"

    # Missing summary
    _write(scope / ".orchestra" / "worker-templates" / "no-summary.md", "---\ninputs: [a]\n---\nbody\n")
    with pytest.raises(worker_templates.WorkerTemplateError, match="summary"):
        worker_templates.load_template(str(scope), "no-summary")

    # Summary > 100 chars
    _write(
        scope / ".orchestra" / "worker-templates" / "long-summary.md",
        _make_template_md(summary="x" * 101),
    )
    with pytest.raises(worker_templates.WorkerTemplateError, match="100"):
        worker_templates.load_template(str(scope), "long-summary")

    # Missing inputs
    _write(scope / ".orchestra" / "worker-templates" / "no-inputs.md", "---\nsummary: ok\n---\nbody\n")
    with pytest.raises(worker_templates.WorkerTemplateError, match="inputs"):
        worker_templates.load_template(str(scope), "no-inputs")

    # Empty input key
    _write(
        scope / ".orchestra" / "worker-templates" / "empty-key.md",
        _make_template_md(inputs=["ok", ""]),
    )
    with pytest.raises(worker_templates.WorkerTemplateError, match="invalid input key"):
        worker_templates.load_template(str(scope), "empty-key")

    # Bad IDs & traversal
    for bad_id in ("../escape", "a/b", "UpperCase", "-dash", "x" * 49, "id@nothex!"):
        with pytest.raises(worker_templates.WorkerTemplateError):
            worker_templates.parse_template_ref(bad_id)


def test_max_file_size_8192_enforced(tmp_path):
    scope = tmp_path / "proj"
    header = "---\nsummary: Size test\ninputs: [x]\n---\n"
    exact_body = "a" * (8192 - len(header.encode("utf-8")))
    _write(scope / ".orchestra" / "worker-templates" / "exact8k.md", header + exact_body)
    tpl = worker_templates.load_template(str(scope), "exact8k")
    assert tpl.id == "exact8k"

    _write(scope / ".orchestra" / "worker-templates" / "over8k.md", header + exact_body + "b")
    with pytest.raises(worker_templates.WorkerTemplateError, match="8192"):
        worker_templates.load_template(str(scope), "over8k")


def test_symlink_escape_refused(tmp_path):
    scope = tmp_path / "proj"
    outside = _write(tmp_path / "outside.md", _make_template_md())
    tpl_dir = scope / ".orchestra" / "worker-templates"
    tpl_dir.mkdir(parents=True, exist_ok=True)
    (tpl_dir / "escaped.md").symlink_to(outside)

    with pytest.raises(worker_templates.WorkerTemplateError, match="escapes"):
        worker_templates.load_template(str(scope), "escaped")


def test_duplicate_id_across_accessible_tiers_refused_naming_both_paths(tmp_path, monkeypatch):
    scope = tmp_path / "proj"
    ov_dir = _make_overlay_dir(tmp_path / "overlay", project_id="proj", project_scope=str(scope))
    p_path = _write(scope / ".orchestra" / "worker-templates" / "dup.md", _make_template_md(summary="proj copy"))
    g_path = _write(ov_dir / "global" / "worker-templates" / "dup.md", _make_template_md(summary="global copy"))
    monkeypatch.setenv(overlay.ENV_VAR, str(ov_dir))
    overlay.reset_cache()

    with pytest.raises(worker_templates.WorkerTemplateError) as exc_info:
        worker_templates.load_template(str(scope), "dup", allow_overlay=True)
    msg = str(exc_info.value)
    assert exc_info.value.code == "duplicate_template_id"
    assert str(p_path.resolve()) in msg
    assert str(g_path.resolve()) in msg

    # When overlay is NOT accessible, project copy loads without error
    tpl = worker_templates.load_template(str(scope), "dup", allow_overlay=False)
    assert tpl.tier == "project"


def test_secret_masker_and_forbidden_strings_refuse_templates(tmp_path, monkeypatch):
    scope = tmp_path / "proj"

    # mask_secrets() catches API key value
    _write(
        scope / ".orchestra" / "worker-templates" / "leaky.md",
        _make_template_md(body="Use API_KEY=supersecretvalue1234567890 to call the endpoint."),
    )
    with pytest.raises(worker_templates.WorkerTemplateError) as exc_info:
        worker_templates.load_template(str(scope), "leaky")
    assert exc_info.value.code == "template_secret_rejected"
    assert "supersecretvalue1234567890" not in str(exc_info.value)

    # Forbidden strings file present in repo -> rejected cleanly without leaking term
    _write(scope / "data" / "secrets" / "forbidden-strings.txt", "ci:SyntheticForbiddenBrand\n")
    _write(
        scope / ".orchestra" / "worker-templates" / "branded.md",
        _make_template_md(body="Check syntheticforbiddenbrand checklist."),
    )
    with pytest.raises(worker_templates.WorkerTemplateError) as exc_info:
        worker_templates.load_template(str(scope), "branded")
    assert exc_info.value.code == "template_forbidden_string"
    assert "syntheticforbiddenbrand" not in str(exc_info.value).lower()

    # Absent forbidden-strings file must NOT crash valid template loading
    monkeypatch.setenv(forbidden_strings.ENV_VAR, str(tmp_path / "does-not-exist.txt"))
    _write(scope / ".orchestra" / "worker-templates" / "clean.md", _make_template_md(body="Clean steps."))
    tpl = worker_templates.load_template(str(scope), "clean")
    assert tpl.id == "clean"


def test_overlay_stamp_hot_reloads_worker_templates(tmp_path, monkeypatch):
    scope = tmp_path / "proj"
    ov_dir = _make_overlay_dir(tmp_path / "overlay", project_id="proj", project_scope=str(scope))
    monkeypatch.setenv(overlay.ENV_VAR, str(ov_dir))
    overlay.reset_cache()

    assert overlay.overlay_global_worker_templates_dir() is None
    assert overlay.overlay_project_worker_templates_dir(str(scope)) is None

    _write(ov_dir / "global" / "worker-templates" / "shared-review.md", _make_template_md(summary="Shared"))
    _write(ov_dir / "projects" / "proj" / "worker-templates" / "proj-only.md", _make_template_md(summary="Proj"))

    assert overlay.overlay_global_worker_templates_dir() is not None
    assert overlay.overlay_project_worker_templates_dir(str(scope)) is not None

    g_tpl = worker_templates.load_template(str(scope), "shared-review", allow_overlay=True)
    p_tpl = worker_templates.load_template(str(scope), "proj-only", allow_overlay=True)
    assert g_tpl.tier == "overlay-global"
    assert p_tpl.tier == "overlay-project"


# ── 2. Input parsing, rendering & R3 Defect 1 (origin_detail / retry) ─────


def test_input_parsing_multiline_and_rendering_format(tmp_path):
    scope = tmp_path / "proj"
    _write(
        scope / ".orchestra" / "worker-templates" / "video-review.md",
        _make_template_md(
            summary="Review recording",
            inputs=["video", "duration", "media"],
            body="Step 1: Watch.\nStep 2: Summarize.",
        ),
    )
    tpl = worker_templates.load_template(str(scope), "video-review")
    raw_task = (
        "video: demo-01.mp4\n"
        "duration: 05:47\n"
        "media:\n"
        "- chunk1.mp4\n"
        "- chunk2.mp4\n"
        "note: non-declared colon line stays in media"
    )
    parsed = worker_templates.parse_template_inputs(raw_task, tpl.inputs)
    assert parsed["video"] == "demo-01.mp4"
    assert parsed["duration"] == "05:47"
    assert "- chunk1.mp4" in parsed["media"]
    assert "note: non-declared colon line stays in media" in parsed["media"]

    rendered = worker_templates.render_template_message(tpl, raw_task)
    assert rendered == (
        f"[Template: video-review@{tpl.sha8} (project)]\n\n"
        "Step 1: Watch.\nStep 2: Summarize.\n\n"
        "## Входные данные\n"
        f"{raw_task}"
    )

    # Missing key
    with pytest.raises(worker_templates.TemplateInputError, match="media"):
        worker_templates.parse_template_inputs("video: a.mp4\nduration: 01:00", tpl.inputs)

    # Empty value
    with pytest.raises(worker_templates.TemplateInputError, match="empty value.*duration"):
        worker_templates.parse_template_inputs("video: a.mp4\nduration:   \nmedia: a", tpl.inputs)

    # Duplicate key
    with pytest.raises(worker_templates.TemplateInputError, match="duplicate.*video"):
        worker_templates.parse_template_inputs(
            "video: a.mp4\nduration: 01:00\nmedia: m.mp4\nvideo: b.mp4", tpl.inputs
        )


@pytest.mark.asyncio
async def test_r3_defect1_origin_detail_intact_and_retry_initial_delivery_succeeds(tmp_path):
    scope = tmp_path / "proj"
    _write(scope / ".orchestra" / "worker-templates" / "t1.md", _make_template_md(inputs=["item"]))
    tpl = worker_templates.load_template(str(scope), "t1")
    rendered = worker_templates.render_template_message(tpl, "item: alpha")

    sid = "sess-retry-1"
    _seed_session_row(sid=sid, name="w1", scope=str(scope), role="worker", is_orchestrator=False)
    delivery_id = str(uuid.uuid4())
    provenance = MessageProvenance(
        origin="agent", senders=("orch",), subtype="initial_delivery", ref=delivery_id
    )

    # Accept initial delivery with rendered message (no template keys in origin_detail)
    res, status = await initial_deliveries.accept_initial_delivery(
        delivery_id=delivery_id,
        session_id=sid,
        worker_name="w1",
        scope=str(scope),
        sender="orch",
        message=rendered,
        provenance=provenance,
    )
    assert status == 202
    assert res["delivery_state"] == "QUEUED"

    # Simulate PREPARING -> FAILED_BEFORE_SUBMIT
    prepared = initial_deliveries.prepare_initial_delivery(delivery_id)
    assert prepared["provenance"].to_storage()[1] == provenance.to_storage()[1]
    failed = initial_deliveries.mark_initial_delivery_failed_before_submit(
        delivery_id, RuntimeError("backend busy")
    )
    assert failed["delivery_state"] == "FAILED_BEFORE_SUBMIT"
    retry_args = failed["next_action"]["arguments"]
    assert retry_args["task"] == rendered

    # Re-submitting with exact retry_args["task"] succeeds with zero IDEMPOTENCY_CONFLICT
    retried, retry_status = await initial_deliveries.accept_initial_delivery(
        delivery_id=delivery_id,
        session_id=sid,
        worker_name="w1",
        scope=str(scope),
        sender="orch",
        message=retry_args["task"],
        provenance=MessageProvenance(
            origin="agent", senders=("orch",), subtype="initial_delivery", ref=delivery_id
        ),
    )
    assert retry_status == 202
    assert retried["delivery_state"] == "PREPARING"


# ── 3. Gated API + POST /api/sessions + Defaults + R3 Defect 5 & 7 ───────


def _make_fake_session_obj(sid: str, name: str, scope: str, **kwargs):
    data = {
        "id": sid,
        "name": name,
        "scope": scope,
        "cwd": scope,
        "model": kwargs.get("model", "hub-gemini-4-neon"),
        "status": "idle",
        "role": kwargs.get("role", "worker"),
        "is_orchestrator": bool(kwargs.get("is_orchestrator", False)),
        "pipeline": "default",
        "worktree_path": str(Path(scope) / "wt"),
        "branch": f"task-1/{name}",
        "task_id": "",
        "description": kwargs.get("description", ""),
        "owned_dirs": kwargs.get("owned_dirs", []),
        "total_turns": 0,
        "system_prompt": kwargs.get("system_prompt", "BASE SYSTEM PROMPT"),
    }
    obj = SimpleNamespace(
        **data,
        loaded=True,
        db_row=data,
        tg_topic=0,
        _spawn_repo_path=scope,
        _spawn_git_common_dir=str(Path(scope) / ".git"),
        _spawn_warning="",
        _auto_created_task=False,
        to_dict=lambda: dict(data),
    )
    return obj


def test_bad_inputs_refuse_before_creating_task_or_worktree(tmp_path, monkeypatch):
    scope = tmp_path / "proj"
    scope.mkdir(parents=True)
    _write(
        scope / ".orchestra" / "worker-templates" / "check.md",
        _make_template_md(inputs=["target", "mode"]),
    )
    orch_sid = "orch-bad-input"
    _seed_session_row(sid=orch_sid, name="orch", scope=str(scope), role="orchestrator", is_orchestrator=True)

    from app.deps import manager as live_manager

    create_spy = AsyncMock()
    monkeypatch.setattr(live_manager, "create_session", create_spy)

    client = TestClient(fastapi_app)
    resp = client.post(
        "/api/sessions",
        json={
            "name": "w-bad",
            "scope": str(scope),
            "cwd": str(scope),
            "model": "hub-gemini-4-neon",
            "use_worktree": True,
            "repo_path": str(scope),
            "role": "worker",
            "parent_name": "orch",
            "template": "check",
            "initial_task_title": "target: only-one-key",
            "initial_delivery_id": str(uuid.uuid4()),
        },
        headers=_mcp_headers(orch_sid),
    )
    assert resp.status_code == 400
    assert resp.json()["code"] == "invalid_template_inputs"
    create_spy.assert_not_awaited()


def test_template_defaults_and_caller_override_and_no_system_prompt_injection(tmp_path, monkeypatch):
    scope = tmp_path / "proj"
    scope.mkdir(parents=True)
    _write(
        scope / ".orchestra" / "worker-templates" / "recipe.md",
        _make_template_md(
            inputs=["item"],
            body="STATIC_RECIPE_MARKER",
            extra={
                "description": "lifecycle=one-shot | default desc",
                "owned_dirs": ["app/default_dir"],
                "models": ["hubastra"],
            },
        ),
    )
    orch_sid = "orch-defaults"
    _seed_session_row(sid=orch_sid, name="orch", scope=str(scope), role="orchestrator", is_orchestrator=True)

    from app.deps import manager as live_manager

    captured: list[dict] = []

    async def fake_create_session(**kwargs):
        captured.append(kwargs)
        return _make_fake_session_obj("w-sid", **kwargs)

    monkeypatch.setattr(live_manager, "create_session", fake_create_session)
    client = TestClient(fastapi_app)

    # 1. Defaults applied when omitted
    resp1 = client.post(
        "/api/sessions",
        json={
            "name": "w-def",
            "scope": str(scope),
            "cwd": str(scope),
            "model": "hub-gemini-4-neon",
            "use_worktree": True,
            "repo_path": str(scope),
            "role": "worker",
            "parent_name": "orch",
            "template": "recipe",
            "initial_task_title": "item: one",
            "initial_delivery_id": str(uuid.uuid4()),
        },
        headers=_mcp_headers(orch_sid),
    )
    assert resp1.status_code == 201
    body1 = resp1.json()
    assert captured[0]["description"] == "lifecycle=one-shot | default desc"
    assert captured[0]["owned_dirs"] == ["app/default_dir"]
    assert captured[0]["model"] == "hub-gemini-4-neon"  # advisory models never override model
    assert "STATIC_RECIPE_MARKER" not in captured[0]["system_prompt"]  # R3 Defect 3
    assert "STATIC_RECIPE_MARKER" in body1["rendered_initial_message"]
    assert "## Входные данные\nitem: one" in body1["rendered_initial_message"]
    assert body1["template"]["id"] == "recipe"
    assert body1["template"]["tier"] == "project"

    # 2. Caller explicit args override template defaults
    resp2 = client.post(
        "/api/sessions",
        json={
            "name": "w-custom",
            "scope": str(scope),
            "cwd": str(scope),
            "model": "hub-gemini-4-neon",
            "use_worktree": True,
            "repo_path": str(scope),
            "role": "worker",
            "parent_name": "orch",
            "description": "caller desc",
            "owned_dirs": ["tests"],
            "template": "recipe",
            "initial_task_title": "item: two",
            "initial_delivery_id": str(uuid.uuid4()),
        },
        headers=_mcp_headers(orch_sid),
    )
    assert resp2.status_code == 201
    assert captured[1]["description"] == "caller desc"
    assert captured[1]["owned_dirs"] == ["tests"]

    # 3. No-template spawn is completely unchanged (no template keys added)
    resp3 = client.post(
        "/api/sessions",
        json={
            "name": "w-plain",
            "scope": str(scope),
            "cwd": str(scope),
            "model": "hub-gemini-4-neon",
            "use_worktree": True,
            "repo_path": str(scope),
            "role": "worker",
            "parent_name": "orch",
            "initial_task_title": "plain task",
            "initial_delivery_id": str(uuid.uuid4()),
        },
        headers=_mcp_headers(orch_sid),
    )
    assert resp3.status_code == 201
    body3 = resp3.json()
    assert "template" not in body3
    assert "rendered_initial_message" not in body3
    assert captured[2]["description"] == ""
    assert captured[2]["owned_dirs"] == []


def test_r3_defect7_overlay_template_gated_for_caller_and_child(tmp_path, monkeypatch):
    # Use public core repo scope so 2-mode isolation distinguishes orchestrator vs coding worker
    public_scope = str(REPO_ROOT)
    other_scope = tmp_path / "private-proj"
    other_scope.mkdir(parents=True)

    ov_dir = tmp_path / "overlay"
    _write(
        ov_dir / "overlay.yaml",
        yaml.safe_dump(
            {
                "overlay_schema_version": 1,
                "name": "sec-overlay",
                "projects": {
                    "orchestra": {"scope": public_scope},
                    "priv": {"scope": str(other_scope)},
                },
            },
            sort_keys=False,
        ),
    )
    _write(
        ov_dir / "global" / "worker-templates" / "priv-global.md",
        _make_template_md(summary="Private global recipe", inputs=["x"], body="PRIVATE_GLOBAL_BODY"),
    )
    _write(
        ov_dir / "projects" / "orchestra" / "worker-templates" / "priv-orch.md",
        _make_template_md(summary="Private orch recipe", inputs=["x"], body="PRIVATE_ORCH_BODY"),
    )
    monkeypatch.setenv(overlay.ENV_VAR, str(ov_dir))
    overlay.reset_cache()

    orch_sid = "orch-core"
    fc_sid = "fc-core"
    priv_orch_sid = "orch-priv"
    _seed_session_row(sid=orch_sid, name="Orchestra-orchestrator", scope=public_scope, role="orchestrator", is_orchestrator=True)
    _seed_session_row(sid=fc_sid, name="fc-coder", scope=public_scope, role="full-cycle", is_orchestrator=False)
    _seed_session_row(sid=priv_orch_sid, name="priv-orch", scope=str(other_scope), role="orchestrator", is_orchestrator=True)

    client = TestClient(fastapi_app)

    # 1. Missing MCP proof -> 403
    r_noauth = client.get("/api/worker-templates/priv-global", params={"scope": public_scope})
    assert r_noauth.status_code == 403
    assert r_noauth.json()["code"] == "mcp_proof_required"

    # 2. Public-core full-cycle worker CANNOT read overlay templates via GET -> 403 (zero leak)
    r_fc_global = client.get("/api/worker-templates/priv-global", headers=_mcp_headers(fc_sid))
    assert r_fc_global.status_code == 403
    assert r_fc_global.json()["code"] == "overlay_template_forbidden"
    assert "PRIVATE_GLOBAL_BODY" not in r_fc_global.text

    r_fc_proj = client.get("/api/worker-templates/priv-orch", headers=_mcp_headers(fc_sid))
    assert r_fc_proj.status_code == 403
    assert "PRIVATE_ORCH_BODY" not in r_fc_proj.text

    # 3. Public-core orchestrator CAN read overlay templates for itself
    r_orch = client.get("/api/worker-templates/priv-orch", headers=_mcp_headers(orch_sid))
    assert r_orch.status_code == 200
    assert r_orch.json()["tier"] == "overlay-project"
    assert r_orch.json()["body"] == "PRIVATE_ORCH_BODY"

    # 4. Public-core orchestrator CANNOT read overlay template targeting a public-core coding worker
    r_orch_for_worker = client.get(
        "/api/worker-templates/priv-orch",
        params={"target_role": "worker"},
        headers=_mcp_headers(orch_sid),
    )
    assert r_orch_for_worker.status_code == 403
    assert r_orch_for_worker.json()["code"] == "overlay_template_forbidden"

    # 5. POST /api/sessions rejects injecting overlay template into public-core coding worker!
    from app.deps import manager as live_manager
    from app.routes import system as system_routes

    monkeypatch.setattr(system_routes, "_is_safe_path", lambda _p: True)
    create_spy = AsyncMock(
        side_effect=lambda **kw: _make_fake_session_obj("child-1", **kw)
    )
    monkeypatch.setattr(live_manager, "create_session", create_spy)

    r_spawn_core_worker = client.post(
        "/api/sessions",
        json={
            "name": "core-coder",
            "scope": public_scope,
            "cwd": public_scope,
            "model": "hub-gemini-4-neon",
            "use_worktree": True,
            "repo_path": public_scope,
            "role": "worker",
            "parent_name": "Orchestra-orchestrator",
            "template": "priv-orch",
            "initial_task_title": "x: 1",
            "initial_delivery_id": str(uuid.uuid4()),
        },
        headers=_mcp_headers(orch_sid),
    )
    assert r_spawn_core_worker.status_code == 403
    assert r_spawn_core_worker.json()["code"] == "overlay_template_forbidden"
    create_spy.assert_not_awaited()

    # 6. POST /api/sessions ALLOWS overlay template for non-public project worker
    r_spawn_priv_worker = client.post(
        "/api/sessions",
        json={
            "name": "priv-worker",
            "scope": str(other_scope),
            "cwd": str(other_scope),
            "model": "hub-gemini-4-neon",
            "use_worktree": True,
            "repo_path": str(other_scope),
            "role": "worker",
            "parent_name": "priv-orch",
            "template": "priv-global",
            "initial_task_title": "x: 1",
            "initial_delivery_id": str(uuid.uuid4()),
        },
        headers=_mcp_headers(priv_orch_sid),
    )
    assert r_spawn_priv_worker.status_code == 201
    assert create_spy.await_count == 1

    # 7. Cross-scope caller refused -> 403
    r_cross = client.get(
        "/api/worker-templates/priv-orch",
        params={"scope": public_scope},
        headers=_mcp_headers(priv_orch_sid),
    )
    assert r_cross.status_code == 403


def test_r3_defect5_cutoff_retry_detects_template_drift_and_allows_unchanged(tmp_path, monkeypatch):
    scope = tmp_path / "proj"
    scope.mkdir(parents=True)
    tpl_path = _write(
        scope / ".orchestra" / "worker-templates" / "audit.md",
        _make_template_md(inputs=["target"], body="Version 1 checklist"),
    )
    orch_sid = "orch-drift"
    _seed_session_row(sid=orch_sid, name="orch", scope=str(scope), role="orchestrator", is_orchestrator=True)

    from app.deps import manager as live_manager

    worker_sid = "worker-drift-1"
    created_obj = _make_fake_session_obj(worker_sid, "w-drift", str(scope))

    async def fake_create(**kwargs):
        _seed_session_row(
            sid=worker_sid, name=kwargs["name"], scope=kwargs["scope"],
            role="worker", is_orchestrator=False,
            worktree_path=created_obj.worktree_path, branch=created_obj.branch,
        )
        return created_obj

    monkeypatch.setattr(live_manager, "create_session", fake_create)
    monkeypatch.setattr(
        live_manager,
        "get_by_name",
        lambda name, sc: created_obj if name == "w-drift" and sc == str(scope) else None,
    )

    client = TestClient(fastapi_app)
    delivery_id = str(uuid.uuid4())
    raw_task = "target: service-a"

    # Attempt 1: POST /api/sessions succeeds (records spawn_intent with template_id + sha8)
    r1 = client.post(
        "/api/sessions",
        json={
            "name": "w-drift",
            "scope": str(scope),
            "cwd": str(scope),
            "model": "hub-gemini-4-neon",
            "use_worktree": True,
            "repo_path": str(scope),
            "role": "worker",
            "parent_name": "orch",
            "template": "audit",
            "initial_task_title": raw_task,
            "initial_delivery_id": delivery_id,
        },
        headers=_mcp_headers(orch_sid),
    )
    assert r1.status_code == 201
    sha_v1 = r1.json()["template"]["sha8"]

    # Unchanged cut-off retry via /spawn-resume succeeds and returns same rendered message
    r_same = client.post(
        "/api/sessions/w-drift/spawn-resume",
        json={"scope": str(scope), "delivery_id": delivery_id, "task": raw_task, "template": "audit"},
        headers=_mcp_headers(orch_sid),
    )
    assert r_same.status_code == 200
    assert r_same.json()["template"]["sha8"] == sha_v1
    assert "Version 1 checklist" in r_same.json()["rendered_initial_message"]

    # Edit template on disk!
    _write(tpl_path, _make_template_md(inputs=["target"], body="Version 2 edited checklist"))

    # Unpinned retry via /spawn-resume MUST fail with 409 TEMPLATE_CHANGED (R3 Defect 5)
    r_drifted = client.post(
        "/api/sessions/w-drift/spawn-resume",
        json={"scope": str(scope), "delivery_id": delivery_id, "task": raw_task, "template": "audit"},
        headers=_mcp_headers(orch_sid),
    )
    assert r_drifted.status_code == 409
    assert r_drifted.json()["code"] == "TEMPLATE_CHANGED"

    # Pinned template="audit@<old_sha8>" on POST /api/sessions MUST fail with 409 TEMPLATE_CHANGED
    r_pin = client.post(
        "/api/sessions",
        json={
            "name": "w-drift-new",
            "scope": str(scope),
            "cwd": str(scope),
            "model": "hub-gemini-4-neon",
            "use_worktree": True,
            "repo_path": str(scope),
            "role": "worker",
            "parent_name": "orch",
            "template": f"audit@{sha_v1}",
            "initial_task_title": raw_task,
            "initial_delivery_id": str(uuid.uuid4()),
        },
        headers=_mcp_headers(orch_sid),
    )
    assert r_pin.status_code == 409
    assert r_pin.json()["code"] == "TEMPLATE_CHANGED"


def test_admission_parity_studio_deny_hub_and_quota(tmp_path, monkeypatch):
    """Studio, deny_hub, and quota refusals are identical with and without template."""
    scope = tmp_path / "proj"
    scope.mkdir(parents=True)
    _write(
        scope / ".orchestra" / "worker-templates" / "code.md",
        _make_template_md(inputs=["goal"], body="Implement cleanly.", extra={"models": ["hubopus"]}),
    )
    orch_sid = "orch-parity"
    _seed_session_row(sid=orch_sid, name="orch", scope=str(scope), role="orchestrator", is_orchestrator=True)

    client = TestClient(fastapi_app)

    def _spawn(model: str, template: str = ""):
        payload = {
            "name": f"w-{uuid.uuid4().hex[:6]}",
            "scope": str(scope),
            "cwd": str(scope),
            "model": model,
            "use_worktree": False,
            "role": "worker",
            "parent_name": "orch",
            "planned_initial_turn": True,
            "initial_task_title": "goal: test parity",
            "initial_delivery_id": str(uuid.uuid4()),
        }
        if template:
            payload["template"] = template
        return client.post("/api/sessions", json=payload, headers=_mcp_headers(orch_sid))

    # 1. Studio gate refusal (hubopus outside designated studio scope)
    r_no_tpl = _spawn("hubopus", template="")
    r_with_tpl = _spawn("hubopus", template="code")
    assert r_no_tpl.status_code == r_with_tpl.status_code == 409
    assert r_no_tpl.json()["error"] == r_with_tpl.json()["error"]

    # 2. deny_hub scope policy refusal (real provider_accounts.json policy)
    from app import provider_accounts

    accounts_file = _write(
        tmp_path / "provider_accounts.json",
        json.dumps(
            {
                "version": 1,
                "accounts": {},
                "scope_policies": {
                    str(scope): {"deny_hub": True},
                },
            }
        ),
    )
    monkeypatch.setenv("ORCHESTRA_PROVIDER_ACCOUNTS_FILE", str(accounts_file))
    provider_accounts.reset_provider_accounts_cache_for_tests()
    r_deny_no_tpl = _spawn("hub-gemini-4-neon", template="")
    r_deny_with_tpl = _spawn("hub-gemini-4-neon", template="code")
    assert r_deny_no_tpl.status_code == r_deny_with_tpl.status_code == 409
    assert r_deny_no_tpl.json()["error"] == r_deny_with_tpl.json()["error"]
    monkeypatch.delenv("ORCHESTRA_PROVIDER_ACCOUNTS_FILE", raising=False)
    provider_accounts.reset_provider_accounts_cache_for_tests()

    # 3. Quota gate refusal
    from app import quota_gate

    blocked = QuotaDecision(
        state="blocked",
        model="gpt-6.3-astra",
        provider="codex",
        provider_label="Codex",
        lane="weekly",
        gated=True,
        utilization=99.0,
        progress=50.0,
        tolerance_pp=10.0,
        limit_pct=60.0,
        observed_at=1000.0,
        valid_until=2000.0,
        reset_at=None,
        window_starts_at=None,
        reason="weekly quota exceeded",
    )
    monkeypatch.setattr(quota_gate, "session_requires_quota", lambda *a, **kw: True)
    monkeypatch.setattr(quota_gate, "get_worker_admission", AsyncMock(return_value=blocked))

    r_q_no_tpl = _spawn("gpt-6.3-astra", template="")
    r_q_with_tpl = _spawn("gpt-6.3-astra", template="code")
    assert r_q_no_tpl.status_code == r_q_with_tpl.status_code == 429
    assert r_q_no_tpl.json() == r_q_with_tpl.json()


# ── 4. Delta Prompt Index <worker-templates-index> (R3 Defect 4) ─────────


def test_index_block_roles_caps_broken_entries_and_overlay_gating(tmp_path, monkeypatch):
    scope = tmp_path / "proj"
    scope.mkdir(parents=True)

    # 0 templates -> omitted cleanly
    assert worker_templates.index_block(str(scope), pipeline="default", role="orchestrator", is_orchestrator=True) == ""

    # Create 14 valid templates + 1 broken template
    for i in range(14):
        _write(
            scope / ".orchestra" / "worker-templates" / f"tpl-{i:02d}.md",
            _make_template_md(summary=f"Summary {i:02d}", inputs=["a", "b"]),
        )
    _write(scope / ".orchestra" / "worker-templates" / "aaa-broken.md", "---\nbad_key: 1\n---\nbody\n")

    # Emitted for orchestrator, sub-orchestrator, full-cycle; omitted for worker
    for role, is_orch in (("orchestrator", True), ("sub-orchestrator", True), ("full-cycle", False)):
        block = worker_templates.index_block(str(scope), pipeline="default", role=role, is_orchestrator=is_orch)
        assert block.startswith("<worker-templates-index>\n")
        assert block.endswith("\n</worker-templates-index>")
        assert len(block) <= 1500
        assert "- ⚠ aaa-broken: invalid" in block
        assert "- tpl-00 — Summary 00 (a, b)" in block
        # Capped at 12 entries (aaa-broken + tpl-00..tpl-10 = 12; tpl-11..tpl-13 excluded)
        entry_lines = [ln for ln in block.splitlines() if ln.startswith("- ")]
        assert len(entry_lines) == 12
        assert "tpl-11" not in block

    assert worker_templates.index_block(str(scope), pipeline="default", role="worker", is_orchestrator=False) == ""

    # Public-core overlay gating in index: visible to orchestrator, hidden from full-cycle
    ov_dir = _make_overlay_dir(tmp_path / "overlay", project_id="orchestra", project_scope=str(REPO_ROOT))
    _write(
        ov_dir / "projects" / "orchestra" / "worker-templates" / "ov-secret-recipe.md",
        _make_template_md(summary="Private ops checklist", inputs=["host"]),
    )
    monkeypatch.setenv(overlay.ENV_VAR, str(ov_dir))
    overlay.reset_cache()

    orch_idx = worker_templates.index_block(
        str(REPO_ROOT), pipeline="default", role="orchestrator", is_orchestrator=True
    )
    fc_idx = worker_templates.index_block(
        str(REPO_ROOT), pipeline="default", role="full-cycle", is_orchestrator=False
    )
    assert "ov-secret-recipe" in orch_idx
    assert "ov-secret-recipe" not in fc_idx


@pytest.mark.asyncio
async def test_r3_defect4_mid_session_template_change_emits_compact_delta_only(tmp_path, monkeypatch):
    scope = tmp_path / "proj"
    scope.mkdir(parents=True)
    tpl_path = _write(
        scope / ".orchestra" / "worker-templates" / "alpha.md",
        _make_template_md(summary="Alpha task", inputs=["item"], body="Body v1"),
    )

    huge_static = "STATIC_SYSTEM_PROMPT_BLOCK " * 1500  # ~40 KB
    initial_prompt = worker_templates.with_index_block(
        huge_static, scope=str(scope), pipeline="default", role="orchestrator", is_orchestrator=True
    )
    initial_fp = worker_templates.index_block_fingerprint(initial_prompt)
    assert "<worker-templates-index>" in initial_prompt

    sent_payloads: list[str] = []

    class FakeBackend:
        session_id = "native-orch-1"

        async def send(self, msg):
            sent_payloads.append(msg.text if isinstance(msg, InjectedMessage) else str(msg))

    sess = session_module.AgentSession(
        id="orch-delta-sess",
        name="proj-orch",
        scope=str(scope),
        cwd=str(scope),
        model="antigravity/gemini-4-neon-medium",
        role="orchestrator",
        pipeline="default",
        backend_type="antigravity",
        session_id="native-orch-1",
        system_prompt=initial_prompt,
        prompt_overlay="",
        _current_prompt=initial_prompt,
        _prompt_injected=True,
        _template_hash="th-1",
        _temp_rules_fp="",
        _worker_templates_fp=initial_fp,
        _is_orchestrator=True,
        _backend=FakeBackend(),
    )
    monkeypatch.setattr(session_module, "prompt_template_hash", lambda _role: "th-1")
    monkeypatch.setattr(session_module, "session_requires_quota", lambda *a, **kw: False)
    monkeypatch.setattr(session_module.temp_rules, "fingerprint", lambda **kw: "")
    monkeypatch.setattr(session_module.temp_rules, "with_block", lambda p, **kw: p)
    monkeypatch.setattr(sess, "_attach_pending_facts", lambda msg: (msg, []))
    monkeypatch.setattr(sess._turns, "claim_mailbox_held_after_stop", lambda: [])
    monkeypatch.setattr(sess._turns, "complete_mailbox_held_after_stop", Mock())
    for attr in (
        "_apply_pending_identity_restart",
        "_apply_manifest_effort",
        "_notify_scope_running",
        "_turn_event_loop",
    ):
        monkeypatch.setattr(sess, attr, AsyncMock())
    for attr in ("_persist", "_start_turn_state", "_ack_pending_facts"):
        monkeypatch.setattr(sess, attr, Mock())
    monkeypatch.setattr(sess, "_log", Mock())

    from app.deps import manager as live_manager

    monkeypatch.setattr(
        live_manager,
        "assemble_prompt",
        lambda **kw: (
            worker_templates.with_index_block(
                huge_static, scope=str(scope), pipeline="default", role="orchestrator", is_orchestrator=True
            ),
            "",
        ),
    )

    # 1. Edit ONLY the template body -> fingerprint unchanged -> ZERO refresh / ZERO delta!
    _write(tpl_path, _make_template_md(summary="Alpha task", inputs=["item"], body="Body v2 changed"))
    await sess.send("turn 2 body edit", provenance=MessageProvenance(origin="user", senders=("user",)))
    assert len(sent_payloads) == 1
    assert sent_payloads[0] == "turn 2 body edit"

    # Reset status to idle for next turn
    sess.status = session_module.AgentStatus.IDLE

    # 2. Add a NEW template mid-session -> triggers compact delta ONLY (NOT 40 KB full prompt!)
    _write(
        scope / ".orchestra" / "worker-templates" / "beta.md",
        _make_template_md(summary="Beta task", inputs=["url"], body="Check URL"),
    )
    await sess.send("turn 3 new template", provenance=MessageProvenance(origin="user", senders=("user",)))
    assert len(sent_payloads) == 2
    delivered = sent_payloads[1]
    assert "worker-templates-index" in delivered
    assert "beta — Beta task (url)" in delivered
    assert "STATIC_SYSTEM_PROMPT_BLOCK" not in delivered
    assert len(delivered) < 1000


def test_index_block_anchored_against_inline_mentions_in_live_orchestrator_prompt(tmp_path):
    """Regression: inline `<worker-templates-index>` prose must never truncate the prompt."""
    scope = tmp_path / "proj"
    _write(
        scope / ".orchestra" / "worker-templates" / "demo.md",
        _make_template_md(summary="Demo recipe", inputs=["item"], body="Run demo."),
    )

    built = pipeline.build_system_prompt("default", "orchestrator")
    # Sanity-check the live prompt actually contains the inline prose mention and sections.
    assert "`<worker-templates-index>`" in built
    assert "Template evolution" in built
    assert "<knowledge>" in built and "</knowledge>" in built
    base = (
        f"{built}\n\n"
        "<overlay-context>\nSynthetic overlay section\n</overlay-context>\n\n"
        "## Project knowledge base\n- [sample-topic](.orchestra/kb/sample.md)"
    )
    expected_fp = worker_templates.index_fingerprint(
        scope=str(scope), pipeline="default", role="orchestrator", is_orchestrator=True
    )
    assert expected_fp

    once = worker_templates.with_index_block(
        base, scope=str(scope), pipeline="default", role="orchestrator", is_orchestrator=True
    )
    twice = worker_templates.with_index_block(
        once, scope=str(scope), pipeline="default", role="orchestrator", is_orchestrator=True
    )

    assert len(twice) == len(once)
    assert twice == once
    assert worker_templates.index_block_fingerprint(once) == expected_fp
    assert worker_templates.index_block_fingerprint(twice) == expected_fp

    extracted = worker_templates.current_index_block(once)
    assert extracted.startswith("<worker-templates-index>\n")
    assert extracted.endswith("\n</worker-templates-index>")
    assert "Template evolution" not in extracted
    assert "<knowledge>" not in extracted
    assert "<overlay-context>" not in extracted

    for rendered in (once, twice):
        assert "Template evolution" in rendered
        assert "<knowledge>" in rendered and "</knowledge>" in rendered
        assert "Project knowledge base" in rendered
        assert "<overlay-context>\nSynthetic overlay section\n</overlay-context>" in rendered

    assert worker_templates.strip_index_block(once) == base
    assert worker_templates.strip_index_block(twice) == base


def test_index_block_ignores_inline_open_and_close_tags_without_standalone_block():
    prose_same_line = (
        "Mention `<worker-templates-index>` and `</worker-templates-index>` inline in prose."
    )
    prose_multi_line = (
        "First line mentions `<worker-templates-index>` inline.\n"
        "Middle paragraph stays intact.\n"
        "Last line mentions `</worker-templates-index>` inline."
    )
    for text in (prose_same_line, prose_multi_line):
        assert worker_templates.current_index_block(text) == ""
        assert worker_templates.index_block_fingerprint(text) == ""
        assert worker_templates.strip_index_block(text) == text


def test_index_block_standalone_positions_and_multiple_blocks():
    block1 = "<worker-templates-index>\n## Worker templates\n- old — Old (a)\n</worker-templates-index>"
    block2 = "<worker-templates-index>\n## Worker templates\n- new — New (b)\n</worker-templates-index>"

    # Standalone at index 0 (no leading newline)
    assert worker_templates.current_index_block(block1) == block1
    assert worker_templates.strip_index_block(block1) == ""

    # Standalone after blank line
    with_prefix = f"Intro mentions `<worker-templates-index>` inline.\n\n{block1}"
    assert worker_templates.current_index_block(with_prefix) == block1
    assert worker_templates.strip_index_block(with_prefix) == (
        "Intro mentions `<worker-templates-index>` inline."
    )

    # Standalone followed by another block preserves single blank line separator
    with_following = f"Header\n\n{block1}\n\n<temporary-rules>\n- r1\n</temporary-rules>"
    assert worker_templates.current_index_block(with_following) == block1
    assert worker_templates.strip_index_block(with_following) == (
        "Header\n\n<temporary-rules>\n- r1\n</temporary-rules>"
    )

    # Multiple standalone blocks stripped cleanly while prose survives
    multi = f"Lead `<worker-templates-index>`\n\n{block1}\n\n{block2}"
    assert worker_templates.strip_index_block(multi) == "Lead `<worker-templates-index>`"


# ── 5. MCP spawn_worker integration & compact catalog size ────────────────


@pytest.mark.asyncio
async def test_mcp_compact_catalog_size_and_spawn_worker_template_flow(tmp_path, monkeypatch):
    monkeypatch.setattr(mcp_stdio, "ROLE", "orchestrator")
    monkeypatch.setattr(mcp_stdio, "ACCESS_MODE", "full")
    monkeypatch.setattr(mcp_stdio, "SCOPE", str(tmp_path))
    monkeypatch.setenv("ORCHESTRA_MCP_COMPACT", "1")

    tools = await mcp_stdio.mcp.list_tools()
    by_name = {t.name: t for t in tools}
    assert "spawn_worker" in by_name
    assert "template" in by_name["spawn_worker"].inputSchema["properties"]
    assert "worker_template" not in by_name

    wire = [t.model_dump(mode="json", by_alias=True, exclude_none=True) for t in tools]
    compact_bytes = len(json.dumps(wire, ensure_ascii=False, separators=(",", ":")).encode())
    assert compact_bytes <= 16_000, f"compact MCP catalog exceeded 16,000 bytes: {compact_bytes}"

    # End-to-end spawn_worker call with template + cut-off retry TEMPLATE_CHANGED propagation
    calls: list[tuple[str, str, dict]] = []
    delivery_id = str(uuid.uuid4())
    rendered = "[Template: demo@1234abcd (project)]\n\nDo steps.\n\n## Входные данные\nitem: x"

    async def fake_api(method: str, path: str, **kwargs):
        calls.append((method, path, kwargs.get("json") or {}))
        if path == "/api/sessions":
            return {
                "worktree_path": str(tmp_path / "wt"),
                "repo_path": str(tmp_path),
                "git_common_dir": str(tmp_path / ".git"),
                "branch": "task-1/w1",
                "template": {"id": "demo", "sha8": "1234abcd", "tier": "project"},
                "rendered_initial_message": rendered,
            }
        if path.endswith("/initial-deliveries"):
            return {"ok": True, "delivery_id": delivery_id, "delivery_state": "QUEUED"}
        raise AssertionError(f"unexpected api call: {method} {path}")

    monkeypatch.setattr(mcp_stdio, "_api", fake_api)
    out = await mcp_stdio.spawn_worker(
        name="w1",
        task="item: x",
        repo_path=str(tmp_path),
        model="hub-gemini-4-neon",
        delivery_id=delivery_id,
        template="demo",
    )
    assert "Template: demo@1234abcd (project)" in out
    assert calls[0][2]["template"] == "demo"
    assert calls[1][2]["message"] == rendered

    # Cut-off spawn retry receiving TEMPLATE_CHANGED raises directly without REPEAT_SPAWN_SAME_ID
    async def fake_api_drift(method: str, path: str, **kwargs):
        if path == "/api/sessions":
            raise mcp_stdio.ApiToolError(code="http_409", message="session 'w1' already exists", status=409)
        if path == "/api/sessions/w1/spawn-resume":
            assert kwargs["json"]["template"] == "demo"
            raise mcp_stdio.ApiToolError(
                code="TEMPLATE_CHANGED",
                message="template 'demo' changed since spawn creation",
                status=409,
            )
        raise AssertionError(f"unexpected api call: {method} {path}")

    monkeypatch.setattr(mcp_stdio, "_api", fake_api_drift)
    with pytest.raises(mcp_stdio.ApiToolError) as exc_info:
        await mcp_stdio.spawn_worker(
            name="w1",
            task="item: x",
            repo_path=str(tmp_path),
            model="hub-gemini-4-neon",
            delivery_id=delivery_id,
            template="demo",
        )
    assert exc_info.value.code == "TEMPLATE_CHANGED"
    assert exc_info.value.status == 409
    assert "REPEAT_SPAWN_SAME_ID" not in str(exc_info.value)
