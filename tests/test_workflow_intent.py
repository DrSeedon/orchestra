"""Workflow retries must recognize workers registered before goal fields existed."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app import db, workflow_runs as runs
from app.routes import workflows
from app.routes.sessions import CreateSessionRequest

# Archived pre-goal digest after spawn normalizes the request below.
LEGACY_INTENT = "088c432e6a0bc664edc5bb73b63c310c20a41c10de6073eaf077a110d4b4d0e0"


def child(**changes):
    return CreateSessionRequest(
        name="sample", cwd=".", scope=".", use_worktree=True, repo_path=".",
        role="worker", parent_name="parent", model="gpt-5.3-codex-spark",
        initial_task_title="verify π", initial_delivery_id="00000000-0000-4000-8000-000000000001",
        **changes,
    )


def test_legacy_digest_with_omitted_and_explicit_empty_goals():
    normalized = dict(planned_initial_turn=True, disabled_tools=["workflow_run"])
    assert runs.intent(child(**normalized)) == LEGACY_INTENT
    explicit = child(**normalized, accept_criterion="", accept_command="", accept_env="")
    assert runs.intent(explicit) == LEGACY_INTENT


@pytest.mark.parametrize("field", ["accept_criterion", "accept_command", "accept_env"])
def test_nonempty_goal_values_change_identity(field):
    original = child(**{field: "first"})
    changed = child(**{field: "second"})
    assert len({runs.intent(child()), runs.intent(original), runs.intent(changed)}) == 3
    assert runs.intent(original) == runs.intent(child(**{field: "first"}))


@pytest.mark.asyncio
async def test_spawn_replays_legacy_worker_and_rejects_changed_requests(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    run = dict(run_id="wf-1234567890", scope=".", parent_name="parent", parent_session_id="owner")
    request = SimpleNamespace(state=SimpleNamespace(workflow_run=run))
    parent = dict(id="owner", scope=".", role="orchestrator", status="idle", model=child().model)
    worker = dict(name="sample", scope=".", session_id="existing", intent=LEGACY_INTENT)
    monkeypatch.setattr(db, "get_session", lambda session_id: parent)
    monkeypatch.setattr(db, "kv_get", lambda key: None)
    monkeypatch.setattr(runs, "active", lambda run_id: run)
    monkeypatch.setattr(runs, "workers", lambda run_id: {"sample": worker})
    monkeypatch.setattr(runs.manager, "get_session_id", lambda name, scope: "existing")
    create = AsyncMock()

    for req in (child(), child(accept_env="")):
        result = await workflows.spawn(req, request, create)
        assert result["id"] == "existing"
    with pytest.raises(HTTPException) as mismatch:
        await workflows.spawn(child(keep_branch=True), request, create)
    assert (mismatch.value.status_code, mismatch.value.detail) == (403, "different spawn intent")
    with pytest.raises(HTTPException) as forbidden:
        await workflows.spawn(child(accept_command="check"), request, create)
    assert (forbidden.value.status_code, forbidden.value.detail) == (403, "workflow child not permitted")
    create.assert_not_awaited()
