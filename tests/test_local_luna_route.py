"""V-1152: protected-work local Luna admission; every other native route stays refused."""
from unittest.mock import AsyncMock

import pytest

from app import models

NATIVE = [spec.id for spec in models.SELECTABLE_MODEL_SPECS if spec.runtime != 'hub']


@pytest.fixture
def admission(monkeypatch):
    from app import backend_hub

    stored = {model: {'agents': True, 'dashboard': True} for model in models.MODELS}
    monkeypatch.setattr(models, '_load_model_flags', lambda: stored)
    monkeypatch.setattr(backend_hub, 'hub_configured', lambda: None)
    return stored


# ── V-1152: protected-work local Luna route ──────────────────────────────────────────
LUNA = models.LOCAL_LUNA_MODEL
REASON = 'protected data must stay on this machine'


def test_luna_is_the_only_native_route_admitted_and_only_with_a_reason(admission):
    models.ensure_spawn_allowed(LUNA, model_reason=REASON)
    models.ensure_spawn_allowed(models.resolve_model('luna'), model_reason=f'  {REASON}  ')
    # Luna is in NATIVE_CODEX_AGENT_MODELS so cron/watchdog spawns do not fail without a reason.
    for reason in ('', '   ', None):
        models.ensure_spawn_allowed(LUNA, model_reason=reason)
    admitted_native = (
        models.NATIVE_CODEX_AGENT_MODELS
        | models.ANTIGRAVITY_G1_AGENT_MODELS
        | models.FREE_POOL_MODEL_IDS
        | models.PAID_HARNESS_ROUTES
    )
    retired_ids = models.RETIRED_SOL_ASTRA_IDS | models.RETIRED_ANTIGRAVITY_XHIGH_IDS
    refused_checked = 0
    for spec in models.SELECTABLE_MODEL_SPECS:
        if spec.runtime == 'hub' or spec.provider_account or spec.claude_profile:
            continue
        if spec.id in admitted_native or spec.id in retired_ids:
            continue
        refused_checked += 1
        with pytest.raises(ValueError, match=models.AGENT_HUB_ROUTE_RULE):
            models.ensure_spawn_allowed(spec.id, model_reason=REASON)
    assert refused_checked > 0
    for retired in ('claude-opus-4-6', 'gpt-5.6-luna'):
        with pytest.raises(ValueError):
            models.ensure_spawn_allowed(retired, model_reason=REASON)


@pytest.mark.parametrize('billing', ['api_credit', 'invalid'])
def test_reason_does_not_turn_luna_into_a_billing_route(admission, billing):
    with pytest.raises(ValueError):
        models.ensure_spawn_allowed(LUNA, billing=billing, model_reason=REASON)


def test_catalog_flag_still_gates_luna_and_hub_outage_never_opens_it(admission, monkeypatch):
    from app import backend_hub

    admission[LUNA]['agents'] = False
    with pytest.raises(ValueError) as flag:
        models.ensure_spawn_allowed(LUNA, model_reason=REASON)
    assert models.AGENT_HUB_ROUTE_RULE not in str(flag.value)
    admission[LUNA]['agents'] = True
    # The hub being down blocks hub routes; it never opens manual-only native routes.
    monkeypatch.setattr(backend_hub, 'hub_configured', lambda: 'test hub unavailable')
    with pytest.raises(ValueError, match='test hub unavailable'):
        models.ensure_spawn_allowed(models.resolve_model('hubsol'), model_reason=REASON)
    with pytest.raises(ValueError, match=models.AGENT_HUB_ROUTE_RULE):
        models.ensure_spawn_allowed('gpt-6.2-sol', model_reason=REASON)
    with pytest.raises(ValueError, match=models.AGENT_HUB_ROUTE_RULE):
        models.ensure_spawn_allowed('grok-4.6')


def test_reason_metadata_is_kept_for_luna_and_optional_for_manual_selection(monkeypatch):
    monkeypatch.setenv("ORCHESTRA_STUDIO_PATH_TOKENS", "studio-alpha")
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "claude")
    assert models.validate_model_reason('luna', f' {REASON} ') == REASON
    assert models.validate_model_reason('luna') == ''
    assert models.validate_model_reason('sol', REASON) == ''
    for alias in ('hubsol', 'hubastra', 'hubneon', 'hubsonnet'):
        assert models.validate_model_reason(alias, scope='/studio-alpha') == ''


class _Sentinel(Exception):
    pass


@pytest.mark.asyncio
async def test_spawn_passes_admission_for_luna_with_reason_and_reaches_quota_gate(
    admission, monkeypatch, tmp_path,
):
    from app import manager as module, quota_gate

    seen = []

    def blocked(decision):
        seen.append(decision)
        raise _Sentinel

    async def admission_for(model):
        seen.append(model)
        return 'decision'

    monkeypatch.setattr(module, 'get_session_by_name', lambda *a, **k: None)
    monkeypatch.setattr(quota_gate, 'get_worker_admission', admission_for)
    monkeypatch.setattr(quota_gate, 'require_worker_admission', blocked)
    manager = module.SessionManager()
    with pytest.raises(_Sentinel):
        await manager.create_session(
            'worker', str(tmp_path), str(tmp_path), 'luna', parent_name='orchestrator',
            use_worktree=False, planned_initial_turn=True, model_reason=REASON,
        )
    assert seen == [LUNA, 'decision']
    assert not manager.sessions
    # Manual-only native Sol is still rejected before reaching quota_gate.
    with pytest.raises(ValueError, match=models.AGENT_HUB_ROUTE_RULE):
        await manager.create_session(
            'worker', str(tmp_path), str(tmp_path), 'sol', parent_name='orchestrator',
            use_worktree=False, planned_initial_turn=True,
        )
    assert seen == [LUNA, 'decision']


@pytest.mark.asyncio
async def test_change_to_luna_needs_a_reason_and_forwards_it(admission, monkeypatch):
    from app.routes import sessions
    from tests.mcp_request import verified_mcp_request

    scope = '/synthetic/project'
    request = verified_mcp_request(monkeypatch, scope)
    worker = AsyncMock()
    worker.change_model.return_value = {'ok': True, 'changed': False}
    monkeypatch.setattr(sessions.manager, 'ensure_loaded', AsyncMock(return_value=worker))
    other = await sessions.change_model(
        'worker', {'model': 'sol', 'via': 'mcp', 'model_reason': REASON, 'scope': scope}, request)
    assert other.status_code == 409
    assert models.AGENT_HUB_ROUTE_RULE in other.body.decode()
    worker.change_model.assert_not_awaited()
    result = await sessions.change_model(
        'worker', {'model': 'luna', 'via': 'mcp', 'model_reason': REASON, 'scope': scope}, request)
    assert result['ok']
    worker.change_model.assert_awaited_once_with(LUNA, model_reason=REASON)
    no_reason = await sessions.change_model('worker', {'model': 'luna', 'via': 'mcp', 'scope': scope}, request)
    assert no_reason['ok']
