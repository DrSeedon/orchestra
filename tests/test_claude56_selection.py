"""Offline coverage for Claude 5.6 workflow, dashboard, and effort selection."""
import shutil
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from app import db
from app.deps import manager
from app.pipeline import get_role, resolve_effort
from tests.test_workflow_routes import child, site


@pytest.mark.asyncio
@pytest.mark.parametrize("site", ["studio-alpha"], indirect=True)
@pytest.mark.parametrize("model", [
    "hub-claude-opus-5-5", "hubopus55", "hubopus", "hub-claude-opus-5-6", "hubopus5.6",
])
async def test_hub_opus_cannot_launch_or_spawn_for_existing_workflow(site, model, monkeypatch):
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "all")
    await site.launch()
    site.parent.role = "sub-orchestrator"
    site.parent.model = model
    db.save_session(site.parent._to_db_dict())
    create = AsyncMock()
    monkeypatch.setattr(manager, "create_session", create)

    launch = await site.client.post("/api/workflows/run", headers=site.headers,
                                    json={"script": "pass", "description": "another run"})
    assert launch.status_code == 403
    assert "workflows forbidden for this parent" in launch.text
    spawn = await site.client.post("/api/sessions", headers=site.grant, json=child(site))
    assert spawn.status_code == 403
    assert "workflows forbidden for this parent" in spawn.text
    create.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("site,direct,opus_error,sonnet_error", [
    ("ordinary", "claude", None, "requires a designated studio project"),
    ("ordinary", "", "requires direct Claude relay", "requires a designated studio project"),
    ("studio-alpha", "", "requires direct Claude relay", "requires direct Claude relay"),
    ("studio-alpha", "claude", None, None),
], indirect=["site"])
@pytest.mark.parametrize("model,canonical", [
    ("hubopus", "hub-claude-opus-5-6"),
    ("hubopus5.6", "hub-claude-opus-5-6"),
    ("hubsonnet", "hub-claude-sonnet-5-6"),
])
async def test_workflow_child_keeps_model_policy_and_rejects_overrides(
    site, direct, opus_error, sonnet_error, model, canonical, monkeypatch,
):
    refusal = sonnet_error if model == "hubsonnet" else opus_error
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", direct)
    await site.launch()
    monkeypatch.setattr(manager, "create_session", site.fake_create)

    response = await site.client.post(
        "/api/sessions", headers=site.grant,
        json=child(site, model=model, model_policy_override_reason="synthetic override"),
    )
    assert response.status_code == 403
    assert "workflow child not permitted" in response.text
    assert not site.created

    response = await site.client.post("/api/sessions", headers=site.grant, json=child(site, model=model))
    if refusal is None:
        assert response.status_code == 201, response.text
        assert site.created[0]["model"] == canonical
        assert site.created[0]["disabled_tools"] == ["workflow_run"]
    else:
        assert response.status_code == 403, response.text
        assert refusal in response.text
        assert not site.created


def test_dashboard_allows_only_the_new_explicit_claude_hub_ids():
    node = shutil.which("node")
    if node is None:
        pytest.skip("node unavailable")
    source = (Path(__file__).resolve().parents[1] / "app/static/js/app.js").read_text()
    helper = source[source.index("function _modelReasonForSelection("):source.index("function _modelReasonBadge(")]
    script = r"""
const assert = require('node:assert/strict');
const alerts = [];
const window = { alert(message) { alerts.push(message); } };
const T = message => message;
eval(require('node:fs').readFileSync(0, 'utf8'));
for (const model of [
    'hub-claude-opus-5-5', 'hub-claude-haiku-5-5',
    'hub-claude-opus-5-6', 'hub-claude-sonnet-5-6',
]) {
    assert.equal(_modelReasonForSelection(model), '', model);
}
assert.equal(alerts.length, 0);
for (const model of [
    'hub-claude-sonnet-5-5',
    'hub-claude-haiku-5-6', 'hub-claude-opus-5-7', 'hub-claude-sonnet-5-7',
    'hub-grok-4.7', 'hub-gpt-6-luna', 'hub-gpt-6.1-terra',
]) {
    assert.equal(_modelReasonForSelection(model), null, model);
}
assert.equal(alerts.length, 7);
"""
    result = subprocess.run([node, "-e", script], input=helper, capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("role", ["orchestrator", "sub-orchestrator", "worker", "full-cycle"])
def test_default_pipeline_claude_effort_by_route(role):
    policy = get_role("default", role).effort
    for model, runtime, expected in (
        ("claude-opus-5-6[1m]", "claude", "xhigh"),
        ("claude-sonnet-5-6[1m]", "claude", "high"),
        ("hub-claude-opus-5-6", "claude", "high"),
        ("hub-claude-sonnet-5-6", "claude", "high"),
    ):
        previous = model.replace("5-6", "5-5")
        assert policy[model] == policy[previous] == expected
        assert resolve_effort(policy, model, runtime) == expected
        assert resolve_effort(policy, previous, "hub" if model.startswith("hub-") else runtime) == expected
