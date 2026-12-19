"""Offline catalog guards for the verified unlisted Neon selector."""
import pytest

from app.backend_hub import HubBackend
from app.models import HUB_NEON_MODEL
from tests.test_hub_effort import setup


def listed(*options):
    return [{"providerInstanceId": "antigravity", "models": [
        {"id": "gemini-4-neon", "options": list(options)},
    ]}]


@pytest.mark.asyncio
@pytest.mark.parametrize("effort", ["high", "xhigh"])
@pytest.mark.parametrize("providers", [
    pytest.param([], id="no-providers"),
    pytest.param([{"providerInstanceId": "codex", "models": []}], id="other-provider"),
    pytest.param(listed(), id="no-selector"),
    pytest.param(listed({"id": "effort", "type": "select", "options": [
        {"id": "high"}, {"id": "xhigh"},
    ]}), id="wrong-selector"),
    pytest.param(listed({"id": "reasoningEffort", "type": "text"}), id="wrong-type"),
    pytest.param(listed({"id": "reasoningEffort", "type": "select"}), id="no-levels"),
])
async def test_neon_requires_provider_and_exact_listed_selector(providers, effort):
    _, hub, state = setup()
    backend = HubBackend(HUB_NEON_MODEL, ".", effort=effort)
    hub.catalog = {"providers": providers}
    with pytest.raises(ValueError, match=effort):
        await backend._start(hub, state, "task")
    assert hub.calls == [("orchestrator_capabilities", {})]


@pytest.mark.asyncio
async def test_unlisted_neon_xhigh_rechecks_provider_and_levels_on_resume():
    _, hub, state = setup()
    backend = HubBackend(HUB_NEON_MODEL, ".", effort="xhigh")
    unlisted = [{"providerInstanceId": "antigravity", "models": []}]
    hub.catalog = {"providers": unlisted}
    assert await backend._start(hub, state, "task") == "run"
    expected = {"instanceId": "antigravity", "model": "gemini-4-neon",
                "options": {"reasoningEffort": "xhigh"}}
    assert hub.calls[-1][1]["modelSelection"] == expected

    reduced = listed({"id": "reasoningEffort", "type": "select", "options": [{"id": "high"}]})
    for providers in (reduced, [], listed()):
        hub.calls.clear()
        hub.catalog = {"providers": providers}
        with pytest.raises(ValueError, match="xhigh"):
            await backend._start(hub, state, "resume")
        assert hub.calls == [("orchestrator_capabilities", {})]

    hub.catalog = {"providers": unlisted}
    assert await backend._start(hub, state, "retry") == "run"
    assert ("t3_thread_configure", {"threadId": "thread", "modelSelection": expected}) in hub.calls
