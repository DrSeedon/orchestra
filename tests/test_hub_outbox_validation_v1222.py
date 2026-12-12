"""V-1222: rejected bookkeeping cannot poison the durable report/recovery FIFO."""
import copy
import json
from unittest.mock import AsyncMock

import httpx
import pytest

from app import backend_hub as hub, checklists, hub_outbox as ob, hub_workspace as hw
from tests.test_hub_workspace import repo, _offline_hub_pool, _outbox_backend, _turn


INVALID = {'tool': 'update_checklist', 'args': {
    'items': ['Inspect', 'Verify'], 'completed': [0], 'current': 0,
    'estimates_minutes': [2, 3],
}}
VALID = {'tool': 'update_checklist', 'args': {**INVALID['args'], 'current': 1}}
REPORT = {'tool': 'send_message', 'args': {'message': 'DONE: synthetic result'}}
ERROR = 'current step cannot also be completed'


class LocalApi:
    """Real local HTTP adapter with an offline transport and canonical validator."""
    def __init__(self, monkeypatch):
        self.calls = []
        self.receipts = {}
        self.previous = None
        self.failure = None
        self.lose_ack = False
        self.reported = []
        client = httpx.AsyncClient
        transport = httpx.MockTransport(self.handle)
        monkeypatch.setattr(httpx, 'AsyncClient', lambda **kw: client(transport=transport, **kw))
        monkeypatch.setenv('ORCHESTRA_URL', 'http://synthetic.invalid')

    async def handle(self, request):
        body = json.loads(request.content)
        self.calls.append((request.url.path, copy.deepcopy(body)))
        if self.failure is not None:
            if isinstance(self.failure, Exception):
                raise self.failure
            status, payload = self.failure
            return httpx.Response(status, json=payload)
        if request.url.path.endswith('/checklist'):
            try:
                steps = checklists.validate_items(**body, previous_items=self.previous)
            except ValueError as exc:
                return httpx.Response(422, json={'error': str(exc)})
            self.previous = steps
        elif request.url.path.endswith('/send'):
            key = body['delivery_id']
            if key in self.receipts:
                assert self.receipts[key] == body, 'replay changed delivery body'
            self.receipts[key] = body
            if self.lose_ack:
                self.lose_ack = False
                raise httpx.ReadError('synthetic lost ack after acceptance')
            return httpx.Response(200, json={'ok': True, 'delivery_state': 'QUEUED'})
        return httpx.Response(200, json={'ok': True})

    def bridge(self, identity):
        return ob.HubBridge(identity, on_parent_report=self.reported.append)


@pytest.mark.asyncio
async def test_saved_invalid_checklist_recovers_then_allows_valid_action_and_resume(
    repo, tmp_path, monkeypatch, caplog,
):
    api = LocalApi(monkeypatch)
    backend, ssh, mc = _outbox_backend(repo, tmp_path, monkeypatch, [INVALID, VALID, REPORT], None)
    backend._bridge = api.bridge(backend._bridge.identity)
    # Save precisely the old pending journal shape, before any local API attempt.
    delete = ssh.delete_files
    ssh.delete_files = AsyncMock(side_effect=hw.HubWorkspaceError('synthetic ack outage'))
    events = await _turn(backend, 'first')
    assert events[-1].metadata['ok'] is False
    saved = hw.WorkspaceState.load(backend.session_id)
    original = copy.deepcopy(saved.pending_sync['entries'])
    assert [e['tool'] for e in original] == ['update_checklist', 'update_checklist', 'send_message']
    ssh.delete_files = delete
    # Reconstruct the broker: automatic pre-generation recovery, no journal edits.
    recovered = hub.HubBackend(backend.model, str(repo), bridge=backend._bridge, paths=backend._paths)
    recovered._state = saved
    recovered._client = backend._client
    recovered._ssh = ssh
    events = await _turn(recovered, 'resume')
    text = '\n'.join(e.content for e in events)
    assert events[-1].metadata['ok'], text
    assert 'update_checklist (retired no-op)' in text
    assert not hw.WorkspaceState.load(saved.ws_id).pending_sync
    assert not any(path.endswith('/checklist') for path, _ in api.calls)
    assert len(api.receipts) == 1
    # Recovery delivers the old turn's report without marking the new turn
    # reported; its own eventual auto-report must still be possible.
    assert not api.reported
    assert 'DONE: synthetic result' in next(iter(api.receipts.values()))['message']
    assert any(name == 't3_thread_send' for name, _ in mc.calls), 'resume never reached generation'
    calls = len(api.calls)
    await _turn(recovered, 'another follow-up')
    assert len(api.calls) == calls, 'recovered outbox entries retried on later follow-up'


@pytest.mark.asyncio
async def test_terminal_diagnostic_is_saved_before_lost_parent_ack_and_replayed_once(
    repo, tmp_path, monkeypatch,
):
    api = LocalApi(monkeypatch)
    backend, ssh, mc = _outbox_backend(repo, tmp_path, monkeypatch, [INVALID, REPORT], None)
    backend._bridge = api.bridge(backend._bridge.identity)
    api.lose_ack = True
    events = await _turn(backend, 'go')
    assert events[-1].metadata['ok'] is False
    saved = hw.WorkspaceState.load(backend.session_id)
    assert [e['tool'] for e in saved.pending_sync['entries']] == ['send_message']
    assert saved.pending_sync['done'] == ['update_checklist (retired no-op)']
    assert not saved.pending_sync['dropped']
    send = copy.deepcopy(saved.pending_sync['entries'][0])
    assert not api.reported
    recovered = hub.HubBackend(backend.model, str(repo), bridge=backend._bridge)
    summary = await recovered._sync_back(ssh, saved, repo, tmp_path)
    assert 'update_checklist (retired no-op)' in summary
    assert len(api.receipts) == len(api.reported) == 1
    assert [body for path, body in api.calls if path.endswith('/send')][0] == api.calls[-1][1]
    assert api.calls[-1][1]['delivery_id'] == send['_delivery_id']
    assert not any(path.endswith('/checklist') for path, _ in api.calls)
    assert not hw.WorkspaceState.load(saved.ws_id).pending_sync


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', [
    httpx.ReadTimeout('synthetic temporary outage'),
    (503, {'error': ERROR}), (401, {'error': ERROR}), (403, {'error': ERROR}),
    (409, {'error': ERROR}), (422, {'detail': 'unknown outcome'}),
    (422, {'error': {'code': 'UNKNOWN'}}), (200, {'error': ERROR}),
    (200, {}), (200, {'ok': False}), (200, None),
])
async def test_uncertain_or_authority_failure_retains_pending_and_stable_ids(
    repo, tmp_path, monkeypatch, failure,
):
    api = LocalApi(monkeypatch)
    backend, ssh, mc = _outbox_backend(repo, tmp_path, monkeypatch, [VALID, REPORT], None)
    backend._bridge = api.bridge(backend._bridge.identity)
    api.failure = failure
    events = await _turn(backend, 'go')
    assert events[-1].metadata['ok'] is False
    saved = hw.WorkspaceState.load(backend.session_id)
    entries = copy.deepcopy(saved.pending_sync['entries'])
    assert [e['tool'] for e in entries] == ['send_message']
    assert saved.pending_sync['done'] == ['update_checklist (retired no-op)']
    events = await _turn(backend, 'retry once')
    assert events[-1].metadata['ok'] is False
    assert hw.WorkspaceState.load(saved.ws_id).pending_sync['entries'] == entries
    assert not api.receipts and not api.reported
    api.failure = None
    await backend._sync_back(ssh, saved, repo, tmp_path)
    assert not hw.WorkspaceState.load(saved.ws_id).pending_sync
    assert api.calls[-1][1]['delivery_id'] == entries[-1]['_delivery_id']
    assert len(api.receipts) == len(api.reported) == 1


@pytest.mark.asyncio
async def test_legacy_checklist_outbox_entries_are_retired_noops(monkeypatch):
    api = LocalApi(monkeypatch)
    who = ob.Identity('s', 'worker', '/synthetic', parent_name='boss')
    bridge = api.bridge(lambda: who)
    first = await bridge.run([VALID])
    reuse = {**VALID, 'args': {k: v for k, v in VALID['args'].items() if k != 'estimates_minutes'}}
    second = await bridge.run([reuse])
    assert first.done == second.done == ['update_checklist (retired no-op)']
    assert not first.dropped and not second.dropped
    assert api.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', [
    (422, {'error': ERROR}), (403, {'error': 'ownership denied'}),
    (200, {'ok': True, 'delivery_state': 'DELIVERY_UNKNOWN'}),
])
async def test_send_message_rejection_is_never_terminal_bookkeeping(
    repo, tmp_path, monkeypatch, failure,
):
    api = LocalApi(monkeypatch)
    backend, ssh, mc = _outbox_backend(repo, tmp_path, monkeypatch, [REPORT], None)
    backend._bridge = api.bridge(backend._bridge.identity)
    api.failure = failure
    events = await _turn(backend, 'go')
    assert events[-1].metadata['ok'] is False
    saved = hw.WorkspaceState.load(backend.session_id)
    entry, = copy.deepcopy(saved.pending_sync['entries'])
    assert entry['tool'] == 'send_message' and entry['_delivery_id']
    assert not saved.pending_sync['dropped']
    api.failure = None
    await backend._sync_back(ssh, saved, repo, tmp_path)
    assert api.calls[0][1] == api.calls[-1][1]
    assert len(api.receipts) == len(api.reported) == 1


@pytest.mark.asyncio
async def test_invalid_send_message_stays_pending_instead_of_being_discarded(repo, tmp_path, monkeypatch):
    api = LocalApi(monkeypatch)
    invalid = {'tool': 'send_message', 'args': {'message': ''}}
    backend, ssh, mc = _outbox_backend(repo, tmp_path, monkeypatch, [invalid, REPORT], None)
    backend._bridge = api.bridge(backend._bridge.identity)
    events = await _turn(backend, 'go')
    assert events[-1].metadata['ok'] is False
    saved = hw.WorkspaceState.load(backend.session_id)
    assert [e['args'] for e in saved.pending_sync['entries']] == [invalid['args'], REPORT['args']]
    assert not api.calls


@pytest.mark.asyncio
async def test_real_checklist_route_keeps_validation_strict_and_preserves_previous_state(
    tmp_path, monkeypatch,
):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import Mock
    from fastapi import FastAPI
    from app import db
    from app.routes import sessions as routes
    from app.session import AgentStatus
    from tests.test_checklists_v858 import _insert_session

    db.init_db()
    checklists.ensure_schema()
    _insert_session(db, 'worker', 'task-1')
    session = SimpleNamespace(
        id='worker', name='worker', scope='/v858', loaded=True,
        status=AgentStatus.RUNNING, task_id='task-1', _turn_gen=1,
        _checklist_turn_key='synthetic-turn', _checklist_activity_event=asyncio.Event(), _log=Mock(),
    )
    monkeypatch.setattr(routes.manager, 'sessions', {'worker': session})
    application = FastAPI()
    application.include_router(routes.router)
    client = httpx.AsyncClient
    transport = httpx.ASGITransport(app=application)
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kw: client(transport=transport, **kw))
    monkeypatch.setenv('ORCHESTRA_URL', 'http://synthetic.invalid')
    who = ob.Identity('worker', 'worker', '/v858', parent_name='boss')
    bridge = ob.HubBridge(lambda: who)
    # Historical HTTP checklist route stays strict and backward-compatible when called directly.
    first = await ob.local_api_call(who, 'POST', '/api/sessions/worker/checklist', VALID['args'])
    assert first.get('ok') is True
    previous = checklists.get_checklist('worker', 'task-1')
    with pytest.raises(ob.BookkeepingValidationError, match=ERROR):
        await ob.local_api_call(who, 'POST', '/api/sessions/worker/checklist', INVALID['args'])
    assert checklists.get_checklist('worker', 'task-1') == previous
    malformed_args = {**VALID['args'], 'current': 'invalid-index'}
    with pytest.raises(ob.BookkeepingValidationError):
        await ob.local_api_call(who, 'POST', '/api/sessions/worker/checklist', malformed_args)
    assert checklists.get_checklist('worker', 'task-1') == previous
    session.status = AgentStatus.IDLE  # lifecycle/ownership refusal stays intact
    denied = await ob.local_api_call(who, 'POST', '/api/sessions/worker/checklist', VALID['args'])
    assert denied.get('error') and denied.get('http_status') == 409
    session.status = AgentStatus.RUNNING
    reuse_args = {**VALID['args'], 'estimates_minutes': [None, None]}
    accepted = await ob.local_api_call(who, 'POST', '/api/sessions/worker/checklist', reuse_args)
    assert accepted.get('ok') is True
    # Legacy hub outbox entries for retired update_checklist return soft no-ops without altering DB state.
    after_http = checklists.get_checklist('worker', 'task-1')
    legacy = await bridge.run([INVALID, {'tool': 'update_checklist', 'args': malformed_args}])
    assert legacy.done == ['update_checklist (retired no-op)', 'update_checklist (retired no-op)']
    assert not legacy.dropped and not legacy.rejected
    assert checklists.get_checklist('worker', 'task-1') == after_http


@pytest.mark.asyncio
@pytest.mark.parametrize('args', [
    {**VALID['args'], 'items': []},
    {**VALID['args'], 'completed': [0, 0]},
    {**VALID['args'], 'current': 2},
    {**VALID['args'], 'estimates_minutes': [None, None]},
    {**VALID['args'], 'estimates_minutes': [-1, 3]},
    {**VALID['args'], 'completed': 'invalid'},
    {**VALID['args'], 'items': 'invalid'},
])
async def test_optional_validation_rejection_is_terminal_and_keeps_original_action(monkeypatch, args):
    api = LocalApi(monkeypatch)
    entry = {'tool': 'update_checklist', 'args': args, '_delivery_id': 'broker-owned-id'}
    report = await api.bridge(lambda: ob.Identity('s', 'worker', '/synthetic')).run([entry])
    assert report.done == ['update_checklist (retired no-op)']
    assert not report.dropped and not report.rejected
    assert api.calls == []
    assert api.previous is None, 'retired no-op changed checklist state'
