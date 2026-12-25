"""Tests for Worker Templates PR 2: workflow_sdk.render_template, workflow allowlist, accept_criterion guard, and script_path."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
import uuid

from fastapi import FastAPI
import httpx
import pytest
import pytest_asyncio
import yaml

from app import (
    db,
    forbidden_strings,
    mcp_proof,
    overlay,
    pipeline,
    worker_templates,
    workflow_runner,
    workflow_runs as runs,
    workflow_sdk as sdk,
)
from app.bg_jobs import BgJobManager
from app.deps import manager
from app.main import AuthMiddleware
from app.routes import bg, sessions, system, workflows
from app.session import AgentSession

REPO_ROOT = Path(__file__).resolve().parents[1]


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _make_template_md(
    *,
    summary: str = "Review recording",
    inputs: list[str] | None = None,
    body: str = "1. Inspect carefully.\n2. Report concrete findings.",
    extra: dict | None = None,
) -> str:
    meta: dict = {
        "summary": summary,
        "inputs": ["video", "duration"] if inputs is None else inputs,
    }
    if extra:
        meta.update(extra)
    return f"---\n{yaml.safe_dump(meta, sort_keys=False, allow_unicode=True)}---\n\n{body}\n"


@pytest.fixture(autouse=True)
def _isolate_env(tmp_path, monkeypatch):
    monkeypatch.setenv("INTERNAL_TOKEN", "test-internal-token-wf-tpl")
    monkeypatch.delenv(overlay.ENV_VAR, raising=False)
    monkeypatch.delenv(forbidden_strings.ENV_VAR, raising=False)
    monkeypatch.delenv(forbidden_strings.PUBLIC_ENV_VAR, raising=False)
    monkeypatch.delenv("DASHBOARD_USER", raising=False)
    monkeypatch.delenv("DASHBOARD_PASSWORD", raising=False)
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "wf-tpl.db")
    db.init_db()
    overlay.reset_cache()
    pipeline.load_pipeline.cache_clear()
    yield
    overlay.reset_cache()
    pipeline.load_pipeline.cache_clear()


@pytest_asyncio.fixture
async def wf_site(monkeypatch, tmp_path):
    """Full ASGI workflow site with AuthMiddleware + workflows/sessions/system/bg routers."""
    project = tmp_path / "proj"
    project.mkdir(parents=True, exist_ok=True)
    scope = str(project)

    monkeypatch.setattr(manager, "sessions", {})
    monkeypatch.setattr(bg, "WORKFLOW_RUNS_DIR", tmp_path / "runs")
    jobs = BgJobManager()
    monkeypatch.setattr(workflows, "bg_manager", jobs)
    monkeypatch.setattr(jobs, "_start_task", lambda *args: None)
    active = AsyncMock(return_value=True)
    monkeypatch.setattr(system, "acp_mcp_turn_active", active)
    monkeypatch.setattr(system, "_get_allowed_roots", lambda: [str(tmp_path), str(REPO_ROOT)])

    app = FastAPI()
    app.include_router(workflows.router)
    app.include_router(sessions.router)
    app.include_router(system.router)
    app.include_router(bg.router)
    app.add_middleware(AuthMiddleware)

    def make_parent(
        *,
        sid: str = "parent-orch",
        name: str = "boss",
        parent_scope: str = scope,
        role: str = "orchestrator",
        is_orchestrator: bool = True,
        model: str = "antigravity/gemini-4-neon-medium",
    ) -> tuple[AgentSession, dict[str, str]]:
        parent = AgentSession(
            id=sid,
            name=name,
            scope=parent_scope,
            cwd=parent_scope,
            role=role,
            is_orchestrator=is_orchestrator,
            model=model,
        )
        db.save_session(parent._to_db_dict())
        hdrs = {
            "authorization": f"Bearer {os.environ['INTERNAL_TOKEN']}",
            "x-orchestra-session-id": parent.id,
            mcp_proof.PROOF_HEADER: mcp_proof.issue_mcp_proof(parent.id),
            mcp_proof.ACP_MCP_TOKEN_HEADER: "turn",
        }
        return parent, hdrs

    parent, headers = make_parent()
    created: list[dict] = []

    async def fake_create(**kwargs):
        created.append(kwargs)
        await asyncio.sleep(0)
        worker = AgentSession(
            id=str(uuid.uuid4()),
            name=kwargs["name"],
            scope=kwargs["scope"],
            cwd=kwargs["cwd"],
            parent_name=kwargs["parent_name"],
            parent_id=kwargs.get("parent_id", ""),
            role=kwargs["role"],
            model=kwargs["model"],
            branch="task-V-99",
            disabled_tools=kwargs.get("disabled_tools", []),
            owned_dirs=kwargs.get("owned_dirs", []),
            description=kwargs.get("description", ""),
        )
        worker._spawn_repo_path = kwargs.get("repo_path") or kwargs["scope"]
        worker._spawn_git_common_dir = ""
        worker._spawn_warning = ""
        db.save_session(worker._to_db_dict())
        return worker

    monkeypatch.setattr(manager, "create_session", fake_create)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        state = SimpleNamespace(
            app=app,
            transport=transport,
            client=client,
            scope=scope,
            project=project,
            parent=parent,
            headers=headers,
            make_parent=make_parent,
            created=created,
            jobs=jobs,
        )

        async def launch(
            *,
            use_parent: AgentSession | None = None,
            use_headers: dict[str, str] | None = None,
            **options,
        ):
            p = use_parent or state.parent
            h = use_headers or state.headers
            data = {"description": "workflow goal", "script": "log(1)", **options}
            resp = await client.post("/api/workflows/run", json=data, headers=h)
            assert resp.status_code == 202, resp.text
            run_id = resp.json()["run_id"]
            grant = {
                mcp_proof.WORKFLOW_ID_HEADER: run_id,
                mcp_proof.WORKFLOW_TOKEN_HEADER: mcp_proof.issue_workflow_token(run_id, p.id),
            }
            return SimpleNamespace(
                run_id=run_id,
                job_id=resp.json()["bg_job_id"],
                folder=runs.directory(run_id),
                grant=grant,
                parent=p,
                scope=p.scope,
            )

        state.launch = launch
        yield state


def _child_payload(wf, **overrides):
    return {
        "scope": wf.scope,
        "parent_name": wf.parent.name,
        "name": f"worker-{uuid.uuid4().hex[:6]}",
        "cwd": wf.scope,
        "use_worktree": True,
        "repo_path": wf.scope,
        "model": "hubneon",
        "role": "worker",
        "initial_task_title": "video: clip.mp4\nduration: 02:10",
        "initial_delivery_id": str(uuid.uuid4()),
        **overrides,
    }


def _bind_sdk(wf, wf_site, monkeypatch):
    monkeypatch.setenv("ORCHESTRA_URL", "http://test")
    monkeypatch.setenv(
        "ORCHESTRA_WORKFLOW_TOKEN",
        wf.grant[mcp_proof.WORKFLOW_TOKEN_HEADER],
    )
    req_data = json.loads((wf.folder / "request.json").read_text(encoding="utf-8"))
    workflow = sdk.Workflow(wf.folder, req_data)
    sdk_headers = dict(workflow.client.headers)
    workflow.client = httpx.AsyncClient(
        base_url="http://test",
        headers=sdk_headers,
        transport=wf_site.transport,
    )
    sdk.configure(workflow)
    return workflow


# ── 1. authorize() allowlist & overlay gating (R3 Defect 2a) ──────────────


@pytest.mark.asyncio
async def test_authorize_allows_worker_templates_in_scope_and_blocks_cross_scope_and_other_paths(
    wf_site, tmp_path
):
    tpl_path = _write(
        wf_site.project / ".orchestra" / "worker-templates" / "video-review.md",
        _make_template_md(
            summary="Review screen recording",
            inputs=["video", "duration"],
            body="Watch every frame carefully.",
            extra={"owned_dirs": [".orchestra/tasks"], "models": ["hubneon"]},
        ),
    )
    sha8 = hashlib.sha256(tpl_path.read_bytes()).hexdigest()[:8]
    wf = await wf_site.launch()

    # Matching explicit scope -> 200
    r_ok = await wf_site.client.get(
        "/api/worker-templates/video-review",
        params={"scope": wf.scope},
        headers=wf.grant,
    )
    assert r_ok.status_code == 200, r_ok.text
    assert r_ok.json()["id"] == "video-review"
    assert r_ok.json()["sha8"] == sha8
    assert r_ok.json()["tier"] == "project"

    # Omitted scope defaults cleanly to run["scope"] -> 200
    r_default = await wf_site.client.get(
        f"/api/worker-templates/video-review@{sha8}",
        headers=wf.grant,
    )
    assert r_default.status_code == 200, r_default.text
    assert r_default.json()["sha8"] == sha8

    # Cross-scope rejected -> 403
    other = tmp_path / "other-proj"
    other.mkdir()
    r_cross = await wf_site.client.get(
        "/api/worker-templates/video-review",
        params={"scope": str(other)},
        headers=wf.grant,
    )
    assert r_cross.status_code == 403

    # Mixed credentials rejected -> 403
    r_mixed = await wf_site.client.get(
        "/api/worker-templates/video-review",
        params={"scope": wf.scope},
        headers={**wf.grant, **wf_site.headers},
    )
    assert r_mixed.status_code == 403

    # Other methods / nested paths / unrelated endpoints remain blocked -> 403
    for method, url in [
        ("POST", "/api/worker-templates/video-review"),
        ("GET", "/api/worker-templates/video-review/extra"),
        ("GET", "/api/worker-templates/"),
        ("GET", "/api/pipelines"),
        ("GET", "/api/profiles"),
    ]:
        resp = await wf_site.client.request(
            method, url, params={"scope": wf.scope}, headers=wf.grant
        )
        assert resp.status_code == 403, (method, url, resp.status_code, resp.text)


@pytest.mark.asyncio
async def test_workflow_overlay_gating_enforces_both_parent_and_child(wf_site, tmp_path, monkeypatch):
    public_scope = str(REPO_ROOT)
    priv_scope = wf_site.scope

    ov_dir = tmp_path / "overlay"
    _write(
        ov_dir / "overlay.yaml",
        yaml.safe_dump(
            {
                "overlay_schema_version": 1,
                "name": "wf-overlay",
                "projects": {
                    "orchestra": {"scope": public_scope},
                    "priv": {"scope": priv_scope},
                },
            },
            sort_keys=False,
        ),
    )
    _write(
        ov_dir / "global" / "worker-templates" / "priv-global.md",
        _make_template_md(inputs=["x"], body="SECRET_GLOBAL_RECIPE"),
    )
    _write(
        ov_dir / "projects" / "orchestra" / "worker-templates" / "priv-core.md",
        _make_template_md(inputs=["x"], body="SECRET_CORE_RECIPE"),
    )
    _write(
        ov_dir / "projects" / "priv" / "worker-templates" / "priv-proj.md",
        _make_template_md(inputs=["x"], body="PRIVATE_PROJECT_RECIPE"),
    )
    monkeypatch.setenv(overlay.ENV_VAR, str(ov_dir))
    overlay.reset_cache()

    # 1. Public-core orchestrator parent (overlay=True) -> workflow child worker (overlay=False):
    #    MUST reject overlay templates (zero body leak) and refuse target_role=orchestrator!
    core_orch, core_orch_hdrs = wf_site.make_parent(
        sid="core-orch",
        name="core-boss",
        parent_scope=public_scope,
        role="orchestrator",
        is_orchestrator=True,
    )
    wf_core = await wf_site.launch(use_parent=core_orch, use_headers=core_orch_hdrs)

    for tid in ("priv-global", "priv-core"):
        r_get = await wf_site.client.get(
            f"/api/worker-templates/{tid}",
            params={"scope": public_scope},
            headers=wf_core.grant,
        )
        assert r_get.status_code == 403, (tid, r_get.text)
        assert r_get.json()["code"] == "overlay_template_forbidden"
        assert "SECRET_" not in r_get.text

    # Trying to spoof target_role=orchestrator or target_is_orchestrator=true MUST fail 403
    for extra_params in (
        {"target_role": "orchestrator"},
        {"target_is_orchestrator": "true"},
        {"target_role": "sub-orchestrator"},
    ):
        r_spoof = await wf_site.client.get(
            "/api/worker-templates/priv-core",
            params={"scope": public_scope, **extra_params},
            headers=wf_core.grant,
        )
        assert r_spoof.status_code == 403, (extra_params, r_spoof.text)
        assert r_spoof.json()["code"] == "workflow_target_forbidden"
        assert "SECRET_CORE_RECIPE" not in r_spoof.text

    # 2. Public-core full-cycle parent (overlay=False) -> workflow child (overlay=False): MUST reject 403
    core_fc, core_fc_hdrs = wf_site.make_parent(
        sid="core-fc",
        name="core-fc-boss",
        parent_scope=public_scope,
        role="full-cycle",
        is_orchestrator=False,
        model="hubastra",
    )
    wf_fc = await wf_site.launch(use_parent=core_fc, use_headers=core_fc_hdrs)
    r_fc = await wf_site.client.get(
        "/api/worker-templates/priv-global",
        params={"scope": public_scope},
        headers=wf_fc.grant,
    )
    assert r_fc.status_code == 403
    assert r_fc.json()["code"] == "overlay_template_forbidden"
    assert "SECRET_GLOBAL_RECIPE" not in r_fc.text

    # 3. Non-public project orchestrator parent (overlay=True) + workflow child (overlay=True) -> ALLOWED 200
    wf_priv = await wf_site.launch()
    r_priv_proj = await wf_site.client.get(
        "/api/worker-templates/priv-proj",
        params={"scope": priv_scope},
        headers=wf_priv.grant,
    )
    assert r_priv_proj.status_code == 200, r_priv_proj.text
    assert r_priv_proj.json()["tier"] == "overlay-project"
    assert r_priv_proj.json()["body"] == "PRIVATE_PROJECT_RECIPE"

    r_priv_global = await wf_site.client.get(
        "/api/worker-templates/priv-global",
        params={"scope": priv_scope},
        headers=wf_priv.grant,
    )
    assert r_priv_global.status_code == 200, r_priv_global.text
    assert r_priv_global.json()["tier"] == "overlay-global"

    # 4. If parent fails should_inject_overlay_context() while child passes -> MUST still reject 403!
    real_should_inject = overlay.should_inject_overlay_context

    def _deny_parent_only(*, role: str, scope: str, is_orchestrator=None, **kw):
        if is_orchestrator:
            return False
        return real_should_inject(role=role, scope=scope, is_orchestrator=is_orchestrator, **kw)

    monkeypatch.setattr(overlay, "should_inject_overlay_context", _deny_parent_only)
    r_parent_denied = await wf_site.client.get(
        "/api/worker-templates/priv-proj",
        params={"scope": priv_scope},
        headers=wf_priv.grant,
    )
    assert r_parent_denied.status_code == 403
    assert r_parent_denied.json()["code"] == "overlay_template_forbidden"
    assert "PRIVATE_PROJECT_RECIPE" not in r_parent_denied.text


# ── 2. workflow_sdk.render_template() ─────────────────────────────────────


@pytest.mark.asyncio
async def test_sdk_render_template_str_dict_multiline_pin_and_input_errors(wf_site, monkeypatch):
    tpl_path = _write(
        wf_site.project / ".orchestra" / "worker-templates" / "video-review.md",
        _make_template_md(
            summary="Review recording",
            inputs=["video", "duration", "media"],
            body="Step 1: Watch.\nStep 2: Summarize.",
            extra={
                "description": "lifecycle=one-shot | video review",
                "owned_dirs": [".orchestra/tasks"],
                "models": ["hubneon", "hubastra"],
                "accept_criterion": "",
            },
        ),
    )
    sha8 = hashlib.sha256(tpl_path.read_bytes()).hexdigest()[:8]
    wf = await wf_site.launch()
    workflow = _bind_sdk(wf, wf_site, monkeypatch)
    try:
        # 1. Raw string input with multi-line list
        raw_str = "video: demo.mp4\nduration: 05:47\nmedia:\n- chunk1.mp4\n- chunk2.mp4"
        res_str = await sdk.render_template("video-review", raw_str)
        assert isinstance(res_str, sdk.RenderedTemplate)
        assert res_str.template_id == "video-review"
        assert res_str.sha8 == sha8
        assert res_str.tier == "project"
        assert res_str.description == "lifecycle=one-shot | video review"
        assert res_str.owned_dirs == [".orchestra/tasks"]
        assert res_str.models == ["hubneon", "hubastra"]
        assert res_str.accept_criterion == ""
        assert str(res_str) == res_str.rendered_message
        assert res_str.rendered_message == (
            f"[Template: video-review@{sha8} (project)]\n\n"
            f"Step 1: Watch.\nStep 2: Summarize.\n\n"
            f"## Входные данные\n"
            f"{raw_str}"
        )

        # 2. Dict input (intentionally reversed key order + list[str] + multi-line value)
        res_dict = await sdk.render_template(
            f"video-review@{sha8}",
            {
                "media": ["chunk1.mp4", "chunk2.mp4"],
                "duration": "05:47",
                "video": "demo.mp4",
            },
        )
        assert res_dict.rendered_message == res_str.rendered_message
        assert res_dict.raw_task == raw_str

        # Multi-line string value in dict round-trips cleanly
        res_ml = await sdk.render_template(
            "video-review",
            {
                "video": "demo.mp4",
                "duration": "05:47",
                "media": "first line\nsecond line",
            },
        )
        assert "media:\nfirst line\nsecond line" in res_ml.rendered_message

        # 3. Missing input error (both str and dict)
        with pytest.raises(sdk.WorkflowError, match="missing required template input"):
            await sdk.render_template("video-review", "video: demo.mp4\nduration: 05:47")
        with pytest.raises(worker_templates.TemplateInputError, match="missing required template input"):
            await sdk.render_template("video-review", {"video": "demo.mp4"})

        # 4. Empty value error (blank string & empty list)
        with pytest.raises(sdk.WorkflowError, match="empty value for required template input"):
            await sdk.render_template(
                "video-review", {"video": "demo.mp4", "duration": "   ", "media": ["a.mp4"]}
            )
        with pytest.raises(sdk.WorkflowError, match="empty value for required template input"):
            await sdk.render_template(
                "video-review", {"video": "demo.mp4", "duration": "05:47", "media": []}
            )

        # 5. Duplicate input key error (str and whitespace-colliding dict)
        with pytest.raises(sdk.WorkflowError, match="duplicate template input key"):
            await sdk.render_template(
                "video-review",
                "video: a.mp4\nvideo: b.mp4\nduration: 05:47\nmedia: x.mp4",
            )
        with pytest.raises(sdk.WorkflowError, match="duplicate template input key"):
            await sdk.render_template(
                "video-review",
                {"video": "a.mp4", " video ": "b.mp4", "duration": "05:47", "media": "x.mp4"},
            )

        # 6. @sha8 pin mismatch after editing template -> 409 TEMPLATE_CHANGED
        _write(
            tpl_path,
            _make_template_md(
                summary="Review recording",
                inputs=["video", "duration", "media"],
                body="Edited checklist v2.",
            ),
        )
        with pytest.raises(worker_templates.TemplateChangedError) as exc_info:
            await sdk.render_template(f"video-review@{sha8}", raw_str)
        assert isinstance(exc_info.value, sdk.WorkflowError)
        assert exc_info.value.status_code == 409
        assert exc_info.value.code == "TEMPLATE_CHANGED"
        assert "TEMPLATE_CHANGED" in str(exc_info.value)
    finally:
        await workflow.close()


# ── 3. Workflow spawn() accept_criterion guard & overlay gating (R3 Defect 2b) ──


@pytest.mark.asyncio
async def test_workflow_spawn_rejects_template_with_accept_criterion_explicitly(wf_site, monkeypatch):
    _write(
        wf_site.project / ".orchestra" / "worker-templates" / "guarded.md",
        _make_template_md(
            summary="Guarded coding template",
            inputs=["goal"],
            body="Implement feature and run checks.",
            extra={"accept_criterion": "All focused pytest checks pass"},
        ),
    )
    wf = await wf_site.launch()

    # 1. Direct POST /api/sessions with template="guarded" -> explicit 403 (NOT opaque "workflow child not permitted")
    r_direct = await wf_site.client.post(
        "/api/sessions",
        json=_child_payload(wf, template="guarded", initial_task_title="goal: ship feature"),
        headers=wf.grant,
    )
    assert r_direct.status_code == 403, r_direct.text
    body = r_direct.json()
    assert body["code"] == "workflow_template_accept_criterion_forbidden"
    assert "accept_criterion" in body["error"]["message"]
    assert "guarded" in body["error"]["message"]
    assert "workflow child not permitted" not in r_direct.text
    assert len(wf_site.created) == 0

    # 2. render_template() exposes accept_criterion AND passing rendered_message to POST /api/sessions
    #    is ALSO explicitly rejected by workflows.spawn() (never silently stripped!)
    workflow = _bind_sdk(wf, wf_site, monkeypatch)
    try:
        rendered = await sdk.render_template("guarded", {"goal": "ship feature"})
        assert rendered.accept_criterion == "All focused pytest checks pass"

        r_rendered = await wf_site.client.post(
            "/api/sessions",
            json=_child_payload(wf, initial_task_title=rendered.rendered_message),
            headers=wf.grant,
        )
        assert r_rendered.status_code == 403, r_rendered.text
        r_body = r_rendered.json()
        assert r_body["code"] == "workflow_template_accept_criterion_forbidden"
        assert "accept_criterion" in r_body["error"]["message"]
        assert "guarded" in r_body["error"]["message"]
        assert len(wf_site.created) == 0

        # 3. Passing RenderedTemplate directly to sdk.agent() also fails clearly
        with pytest.raises(sdk.WorkflowError, match="accept_criterion"):
            sdk.agent(rendered, model="hubneon")
    finally:
        await workflow.close()


@pytest.mark.asyncio
async def test_workflow_spawn_with_valid_template_and_overlay_gating(wf_site, tmp_path, monkeypatch):
    _write(
        wf_site.project / ".orchestra" / "worker-templates" / "clean-review.md",
        _make_template_md(
            summary="Clean review",
            inputs=["video", "duration"],
            body="Verify audio and visuals.",
            extra={
                "description": "lifecycle=one-shot | clean review",
                "owned_dirs": [".orchestra/tasks"],
            },
        ),
    )

    public_scope = str(REPO_ROOT)
    ov_dir = tmp_path / "overlay"
    _write(
        ov_dir / "overlay.yaml",
        yaml.safe_dump(
            {
                "overlay_schema_version": 1,
                "name": "spawn-overlay",
                "projects": {
                    "orchestra": {"scope": public_scope},
                    "priv": {"scope": wf_site.scope},
                },
            },
            sort_keys=False,
        ),
    )
    _write(
        ov_dir / "projects" / "orchestra" / "worker-templates" / "priv-core-only.md",
        _make_template_md(inputs=["x"], body="CORE_SECRET_BODY"),
    )
    _write(
        ov_dir / "projects" / "priv" / "worker-templates" / "priv-proj-ok.md",
        _make_template_md(inputs=["x"], body="PRIV_PROJ_BODY"),
    )
    monkeypatch.setenv(overlay.ENV_VAR, str(ov_dir))
    overlay.reset_cache()

    # 1. Valid project template succeeds cleanly on workflow spawn
    wf_priv = await wf_site.launch()
    payload = _child_payload(
        wf_priv,
        name="tpl-worker-1",
        template="clean-review",
        initial_task_title="video: clip.mp4\nduration: 03:00",
    )
    r_ok = await wf_site.client.post("/api/sessions", json=payload, headers=wf_priv.grant)
    assert r_ok.status_code == 201, r_ok.text
    data = r_ok.json()
    assert data["template"]["id"] == "clean-review"
    assert data["template"]["tier"] == "project"
    assert "Verify audio and visuals." in data["rendered_initial_message"]
    assert wf_site.created[-1]["owned_dirs"] == [".orchestra/tasks"]

    # Idempotent retry with identical payload + template replays the same worker
    r_retry = await wf_site.client.post("/api/sessions", json=payload, headers=wf_priv.grant)
    assert r_retry.status_code == 201, r_retry.text
    assert r_retry.json()["id"] == data["id"]

    # 2. Valid overlay template succeeds on non-public project workflow (parent=True, child=True)
    r_priv_ov = await wf_site.client.post(
        "/api/sessions",
        json=_child_payload(
            wf_priv,
            name="tpl-worker-ov",
            template="priv-proj-ok",
            initial_task_title="x: 1",
        ),
        headers=wf_priv.grant,
    )
    assert r_priv_ov.status_code == 201, r_priv_ov.text
    assert r_priv_ov.json()["template"]["tier"] == "overlay-project"
    assert "PRIV_PROJ_BODY" in r_priv_ov.json()["rendered_initial_message"]

    # 3. Public-core orchestrator workflow CANNOT spawn with an overlay template (child fails overlay gate!)
    core_orch, core_orch_hdrs = wf_site.make_parent(
        sid="core-spawn-orch",
        name="core-spawn-boss",
        parent_scope=public_scope,
        role="orchestrator",
        is_orchestrator=True,
    )
    wf_core = await wf_site.launch(use_parent=core_orch, use_headers=core_orch_hdrs)
    before_count = len(wf_site.created)

    r_core_denied = await wf_site.client.post(
        "/api/sessions",
        json=_child_payload(
            wf_core,
            name="core-tpl-worker",
            template="priv-core-only",
            initial_task_title="x: 1",
        ),
        headers=wf_core.grant,
    )
    assert r_core_denied.status_code == 403, r_core_denied.text
    assert r_core_denied.json()["code"] == "overlay_template_forbidden"
    assert "CORE_SECRET_BODY" not in r_core_denied.text
    assert len(wf_site.created) == before_count

    # Forged rendered header for overlay template in initial_task_title is ALSO blocked 403
    ov_sha8 = hashlib.sha256(
        (ov_dir / "projects" / "orchestra" / "worker-templates" / "priv-core-only.md").read_bytes()
    ).hexdigest()[:8]
    forged_msg = f"[Template: priv-core-only@{ov_sha8} (overlay-project)]\n\nforged"
    r_forged = await wf_site.client.post(
        "/api/sessions",
        json=_child_payload(wf_core, name="core-forged", initial_task_title=forged_msg),
        headers=wf_core.grant,
    )
    assert r_forged.status_code == 403, r_forged.text
    assert r_forged.json()["code"] == "overlay_template_forbidden"
    assert len(wf_site.created) == before_count


# ── 4. request.json script_path recording & runner EXPORTS ────────────────


@pytest.mark.asyncio
async def test_request_json_records_script_path_for_file_and_inline_launches(wf_site):
    _write(wf_site.project / "scripts" / "demo_flow.py", "log('from file')\n")

    # 1. Launched via script_path
    wf_file = await wf_site.launch(script="", script_path="scripts/demo_flow.py")
    req_file = json.loads((wf_file.folder / "request.json").read_text(encoding="utf-8"))
    assert req_file["script_path"] == "scripts/demo_flow.py"

    # 2. Launched via inline script
    wf_inline = await wf_site.launch(script="log('inline')")
    req_inline = json.loads((wf_inline.folder / "request.json").read_text(encoding="utf-8"))
    assert req_inline["script_path"] == ""


def test_workflow_runner_exports_render_template():
    assert "render_template" in workflow_runner.EXPORTS
    assert "RenderedTemplate" in workflow_runner.EXPORTS
    assert getattr(sdk, "render_template") is sdk.render_template
    assert getattr(sdk, "RenderedTemplate") is sdk.RenderedTemplate


@pytest.mark.asyncio
async def test_sdk_agent_delivers_rendered_template_for_both_direct_and_helper_flows(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCHESTRA_URL", "http://test")
    monkeypatch.setenv("ORCHESTRA_WORKFLOW_TOKEN", "grant")
    spawns: list[dict] = []
    deliveries: list[dict] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path == "/api/worker-templates/clean":
            return httpx.Response(
                200,
                json={
                    "id": "clean",
                    "sha8": "1234abcd",
                    "tier": "project",
                    "summary": "Clean review",
                    "inputs": ["item"],
                    "description": "lifecycle=one-shot | clean",
                    "owned_dirs": ["evidence"],
                    "models": ["hubneon"],
                    "accept_criterion": "",
                    "body": "Check item carefully.",
                },
            )
        if request.method == "POST" and path == "/api/sessions":
            payload = json.loads(request.content)
            spawns.append(payload)
            resp: dict = {"id": f"child-{len(spawns)}", "branch": "task-V-1"}
            if payload.get("template") == "clean":
                resp["rendered_initial_message"] = (
                    "[Template: clean@1234abcd (project)]\n\n"
                    "Check item carefully.\n\n"
                    "## Входные данные\n"
                    f"{payload['initial_task_title']}"
                )
            return httpx.Response(201, json=resp)
        if request.method == "POST" and path.endswith("/initial-deliveries"):
            deliveries.append(json.loads(request.content))
            return httpx.Response(202, json={"delivery_state": "QUEUED"})
        if request.method == "GET" and "/message-deliveries/" in path:
            return httpx.Response(200, json={"delivery_state": "SUBMITTED", "user_log_id": 1})
        if request.method == "GET" and path.endswith("/stream"):
            events = [
                {"id": 2, "type": "text", "content": "done", "agent_status": "running"},
                {"id": 3, "type": "status", "content": "turn ended (ok)", "agent_status": "idle"},
            ]
            return httpx.Response(200, text="".join(f"data: {json.dumps(e)}\n\n" for e in events))
        if request.method == "GET" and path.endswith("/wip"):
            return httpx.Response(
                200,
                json={"status": "idle", "readiness": {"worker_dirty": False}, "unmerged_commits": []},
            )
        if request.method == "DELETE":
            return httpx.Response(200, json={"ok": True})
        raise AssertionError(f"unexpected request: {request.method} {path}")

    req_data = {
        "run_id": "wf-1234567890",
        "description": "tpl flow",
        "parent_name": "boss",
        "scope": str(tmp_path),
        "cwd": str(tmp_path),
        "args": {},
    }
    workflow = sdk.Workflow(tmp_path, req_data)
    hdrs = dict(workflow.client.headers)
    await workflow.client.aclose()
    workflow.client = httpx.AsyncClient(
        base_url="http://test", headers=hdrs, transport=httpx.MockTransport(handler)
    )
    sdk.configure(workflow)
    try:
        # Flow A: render_template() -> agent(rendered, model=...)
        rendered = await sdk.render_template("clean", {"item": "alpha"})
        res_a = await sdk.agent(rendered, model="hubneon")
        assert res_a.ok and res_a.text == "done"
        assert spawns[0]["owned_dirs"] == ["evidence"]
        assert deliveries[0]["message"] == rendered.rendered_message

        # Flow B: agent("item: beta", model=..., template="clean")
        res_b = await sdk.agent("item: beta", model="hubneon", template="clean")
        assert res_b.ok and res_b.text == "done"
        assert spawns[1]["template"] == "clean"
        assert "owned_dirs" not in spawns[1]
        assert deliveries[1]["message"].startswith("[Template: clean@1234abcd (project)]\n\nCheck item carefully.")
        assert deliveries[1]["message"].endswith("## Входные данные\nitem: beta")
    finally:
        await workflow.close()

