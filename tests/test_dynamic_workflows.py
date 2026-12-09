"""Prevent lost workflow routing, wrong-project edits and obsolete MCP dispatch."""
import asyncio
import json
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from app import mcp_stdio, pipeline
from scripts import wf_run
from tests.test_wf_run import _git_repo, _result


async def _grant_workflow_slot(path, _payload):
    if path.endswith("/release"):
        return {"released": True, "active": 0, "queued": 0, "limit": 1, "reason": "test"}
    return {"granted": True, "active": 1, "queued": 0, "limit": 1, "reason": "test"}


@pytest.mark.asyncio
async def test_removed_tool_is_absent_and_cannot_dispatch():
    retired = 'run' + '_fan'
    assert retired not in {tool.name for tool in await mcp_stdio.mcp.list_tools()}
    result = await mcp_stdio.mcp.call_tool(retired, {})
    assert result.isError


@pytest.mark.parametrize('role', ['orchestrator', 'sub-orchestrator', 'full-cycle'])
def test_workflow_module_reaches_launching_roles(role):
    name = 'worker-lifecycle'
    spec = pipeline.get_role('default', role)
    assert spec.can_spawn
    assert name in spec.modules
    body = pipeline.prompt_path('default', f'modules/{name}.md').read_text().strip()
    assert body in pipeline.build_system_prompt('default', role)


@pytest.mark.parametrize('purpose,escalate', [('work', False), ('verify', False), ('work', True)])
def test_default_dispatch_uses_default_subscription_model(purpose, escalate):
    from app.models import resolve_model
    assert wf_run.WorkflowEngine._candidates(None, purpose, escalate, False) == [resolve_model('luna')]


@pytest.mark.asyncio
async def test_cli_parallel_uses_target_repository_and_resume_preserves_it(tmp_path, monkeypatch):
    repo = _git_repo(tmp_path / 'target')
    runner = tmp_path / 'runner'
    runner.mkdir()
    workflow = tmp_path / 'task.py'
    workflow.write_text('result = await parallel([lambda: agent("one"), lambda: agent("two")])')
    monkeypatch.setattr(wf_run, 'ROOT', runner)
    monkeypatch.setattr(sys, 'argv', ['wf_run.py', str(workflow), '--repo', str(repo),
                                    '--run-id', 'target-check', '--budget-usd', '1', '--max-calls', '2'])
    arrived = []
    both = asyncio.Event()

    async def adapter(prompt, *, cwd, **kwargs):
        assert (Path(cwd) / 'seed.txt').read_text() == 'seed\n'
        arrived.append(Path(cwd))
        if len(arrived) == 2:
            both.set()
        await asyncio.wait_for(both.wait(), 5)
        (Path(cwd) / 'output.txt').write_text(prompt)
        return _result(prompt)

    async def readiness(model):
        return {'state': 'available'}

    monkeypatch.setattr(wf_run, 'run_adapter', adapter)
    monkeypatch.setattr(wf_run, '_readiness', readiness)
    monkeypatch.setattr(wf_run, 'persist_turn_usage', lambda **kwargs: True)
    monkeypatch.setattr(wf_run, '_workflow_slot_request', _grant_workflow_slot)
    assert await wf_run._main() == 0
    manifest = json.loads((runner / 'data/workflow-runs/target-check/manifest.json').read_text())
    assert manifest['complete'] and len(manifest['steps']) == 2
    assert len(set(arrived)) == 2
    assert all(Path(step['workspace_path'], 'output.txt').is_file() for step in manifest['steps'])
    assert not (repo / 'output.txt').exists()
    resume = shlex.split(manifest['resume_command'])
    assert resume[resume.index('--repo') + 1] == str(repo)


@pytest.mark.asyncio
async def test_inline_workflow_run_writes_manifest_and_completion_summary(tmp_path, monkeypatch, capsys):
    from scripts.wf_adapters import AdapterResult, Usage

    repo = _git_repo(tmp_path / 'target')
    runner = tmp_path / 'runner'
    runner.mkdir()
    spec_path = runner / 'data/workflow-runs/inline-test/request.json'
    spec_path.parent.mkdir(parents=True)
    spec_path.write_text(json.dumps({
        'tasks': [{'prompt': 'one'}, {'prompt': 'two'}], 'mode': 'parallel',
    }))
    monkeypatch.setattr(wf_run, 'ROOT', runner)
    monkeypatch.setattr(sys, 'argv', [
        'wf_run.py', '--spec', str(spec_path), '--repo', str(repo), '--run-id', 'inline-test',
        '--budget-usd', '1', '--max-calls', '2', '--max-concurrency', '2',
    ])
    arrived = []
    both = asyncio.Event()

    async def adapter(prompt, **_kwargs):
        arrived.append(prompt)
        if len(arrived) == 2:
            both.set()
        await asyncio.wait_for(both.wait(), 5)
        return AdapterResult(
            text=f'answer {prompt}', runtime='codex', model='gpt-6-luna', ok=True,
            stop_reason='end_turn', cost_usd=0.01, usage=Usage(input_tokens=1, output_tokens=1),
        )

    async def readiness(_model):
        return {'state': 'available'}

    monkeypatch.setattr(wf_run, 'run_adapter', adapter)
    monkeypatch.setattr(wf_run, '_readiness', readiness)
    monkeypatch.setattr(wf_run, 'persist_turn_usage', lambda **_kwargs: True)
    monkeypatch.setattr(wf_run, '_workflow_slot_request', _grant_workflow_slot)
    assert await wf_run._main() == 0
    output = capsys.readouterr().out
    manifest = json.loads((runner / 'data/workflow-runs/inline-test/manifest.json').read_text())
    assert manifest['complete'] and len(manifest['steps']) == 2
    assert 'WORKFLOW_SUMMARY run=inline-test successful=2/2 complete=true' in output
    assert 'answer one' in output and 'answer two' in output
    resume = shlex.split(manifest['resume_command'])
    assert resume[resume.index('--spec') + 1] == str(spec_path)
    assert '--resume' in resume


@pytest.mark.asyncio
async def test_inline_chain_passes_each_result_as_structured_input(tmp_path):
    prompts = []

    async def adapter(prompt, **_kwargs):
        prompts.append(prompt)
        return _result(f"result-{len(prompts)}")

    async def readiness(_model):
        return {'state': 'available'}

    engine = wf_run.WorkflowEngine(
        'chain-check', tmp_path, budget_usd=1, max_calls=2,
        adapter=adapter, usage_writer=None, readiness_checker=readiness,
        default_modules=(),
    )
    result = await engine.execute_tasks({
        'mode': 'chain',
        'tasks': [{'prompt': 'first'}, {'prompt': 'second'}],
    })
    assert [item['result'].data for item in result] == ['result-1', 'result-2']
    assert [item['task_id'] for item in result] == ['task-1', 'task-2']
    assert prompts[0] == 'first'
    assert prompts[1].startswith('second\n\nStructured inputs:\n["result-1"]')


@pytest.mark.asyncio
async def test_stages_give_every_next_stage_task_all_previous_results(tmp_path):
    prompts = []

    async def adapter(prompt, **_kwargs):
        prompts.append(prompt)
        return _result(f"result-{len(prompts)}")

    async def readiness(_model):
        return {'state': 'available'}

    engine = wf_run.WorkflowEngine(
        'all-inputs-check', tmp_path, budget_usd=1, max_calls=4,
        adapter=adapter, usage_writer=None, readiness_checker=readiness,
        default_modules=(),
    )
    result = await engine.execute_stages([
        {'tasks': [
            {'prompt': 'first', 'label': 'Stage 1 · Task 1'},
            {'prompt': 'second', 'label': 'Stage 1 · Task 2'},
        ]},
        {'tasks': [
            {'prompt': 'third', 'label': 'Stage 2 · Task 1'},
            {'prompt': 'fourth', 'label': 'Stage 2 · Task 2'},
        ]},
    ])
    assert len(result) == 2 and len(result[0]) == len(result[1]) == 2
    assert [item['task_id'] for item in result[0]] == [
        'stage-1-task-1', 'stage-1-task-2',
    ]
    summary = wf_run._notification_summary(engine.write_manifest())
    assert 'stage-1-task-1: result-1' in summary
    assert 'stage-1-task-2: result-2' in summary
    assert [step['label'] for step in engine.write_manifest()['steps']] == [
        'Stage 1 · Task 1', 'Stage 1 · Task 2', 'Stage 2 · Task 1', 'Stage 2 · Task 2',
    ]
    assert prompts[2].startswith('third\n\nStructured inputs:\n["result-1", "result-2"]')
    assert prompts[3].startswith('fourth\n\nStructured inputs:\n["result-1", "result-2"]')


@pytest.mark.asyncio
async def test_stage_budget_is_global_and_resume_replays_prior_stage(tmp_path):
    prompts = []

    async def adapter(prompt, **_kwargs):
        prompts.append(prompt)
        return _result(f"result-{len(prompts)}", cost=1.1 if len(prompts) == 1 else 0.01)

    async def readiness(_model):
        return {'state': 'available'}

    stages = [
        {'tasks': [{'prompt': 'first'}]},
        {'tasks': [{'prompt': 'second'}]},
    ]
    first = wf_run.WorkflowEngine(
        'stage-budget', tmp_path, budget_usd=1, max_calls=2,
        adapter=adapter, usage_writer=None, readiness_checker=readiness,
        default_modules=(),
    )
    partial = await first.execute_stages(stages)
    assert partial[0][0]['result'].data == 'result-1'
    assert partial[1][0]['result'] is None
    assert first.write_manifest()['partial_reason'] == 'budget'
    assert prompts == ['first']

    resumed = wf_run.WorkflowEngine(
        'stage-budget', tmp_path, budget_usd=2, max_calls=2,
        adapter=adapter, usage_writer=None, readiness_checker=readiness,
        default_modules=(),
    )
    complete = await resumed.execute_stages(stages)
    assert [item[0]['result'].data for item in complete] == ['result-1', 'result-2']
    assert prompts[0] == 'first'
    assert prompts[1].startswith('second\n\nStructured inputs:\n["result-1"]')
