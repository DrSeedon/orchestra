import asyncio
import json
import re
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio

from app import workflow_runner, workflow_sdk as sdk


def request_data(folder):
    return dict(run_id="wf-9876543210", description="test", parent_name="parent", scope=str(folder),
                cwd=str(folder), args={"key": 5})


class WorkerAPI:
    def __init__(self):
        self.calls = []
        self.spawns = []
        self.answers = ["hello"]
        self.states = ["SUBMITTED"]
        self.user_log_id = None
        self.wip = dict(status="idle", readiness={"worker_dirty": False}, unmerged_commits=[], worker_head="abc")
        self.streams = []
        self.restart = False
        self.delivery_ids = []
        self.stream_requests = []

    async def __call__(self, request):
        path = request.url.path
        assert "authorization" not in request.headers
        assert request.headers["X-Orchestra-Workflow-Token"] == "grant"
        self.calls.append((request.method, path.split("/")[-1]))
        if request.method == "DELETE":
            return httpx.Response(200, json={"ok": True})
        if path == "/api/sessions":
            payload = json.loads(request.content)
            assert payload["planned_initial_turn"] and payload["use_worktree"] and payload["initial_delivery_id"]
            self.spawn = payload
            self.spawns.append(payload)
            data = dict(id="child", branch="task-V-1")
        elif path.endswith(("/initial-deliveries", "/send")):
            payload = json.loads(request.content)
            self.delivery_ids.append(payload["delivery_id"])
            if self.restart and len(self.delivery_ids) == 1:
                return httpx.Response(503)
            if path.endswith("/initial-deliveries"):
                assert self.spawn["initial_delivery_id"] == payload["delivery_id"]
                assert self.spawn["initial_task_title"] == payload["message"]
            data = {"delivery_state": "QUEUED"}
        elif "/message-deliveries/" in path:
            data = {"delivery_state": self.states.pop(0) if len(self.states) > 1 else self.states[0],
                    "user_log_id": self.user_log_id}
        elif path.endswith("/stream"):
            self.stream_requests.append(request.url.params)
            if self.streams:
                events = self.streams.pop(0)
                if isinstance(events, Exception):
                    raise events
            else:
                cursor = int(request.url.params["after_id"])
                events = [dict(id=cursor + 1, type="text", content=self.answers.pop(0), agent_status="running"),
                          dict(id=cursor + 2, type="status", content="turn ended (ok)", agent_status="idle")]
            return httpx.Response(200, text="".join(f"data: {json.dumps(event)}\n\n" for event in events))
        elif path.endswith("/logs"):
            data = [{"type": "text", "content": "fallback"}]
        elif path.endswith("/wip"):
            data = self.wip
        elif path.endswith("/stop"):
            self.wip["status"] = "idle"
            data = {"ok": True}
        else:
            raise AssertionError(path)
        return httpx.Response(200, json=data)


@pytest_asyncio.fixture
async def api(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCHESTRA_URL", "http://test")
    monkeypatch.setenv("ORCHESTRA_WORKFLOW_TOKEN", "grant")
    api = WorkerAPI()
    workflow = sdk.Workflow(tmp_path, request_data(tmp_path))
    headers = workflow.client.headers
    await workflow.client.aclose()
    workflow.client = httpx.AsyncClient(base_url="http://test", headers=headers, transport=httpx.MockTransport(api))
    sdk.configure(workflow)
    api.workflow = workflow
    yield api
    await workflow.close()


@pytest.mark.asyncio
async def test_parallel_partial_order_concurrency_and_pipeline():
    active = set()
    seen = []

    async def work(item):
        active.add(item)
        seen.append(len(active))
        await asyncio.sleep(0)
        active.remove(item)
        if item == 3:
            raise RuntimeError("rejected")
        return item

    results = await sdk.parallel(range(5), work, max_concurrency=2)
    assert results[:3] == [0, 1, 2] and results[4] == 4
    assert not results[3].ok and results[3].error == "rejected" and max(seen) == 2
    seen.clear()
    assert await sdk.pipeline([1, 2], work) == [1, 2]
    assert seen == [1, 1]


@pytest.mark.asyncio
async def test_parallel_fail_fast_cancels_and_cleans_sibling(api, monkeypatch):
    started = asyncio.Event()
    api.wip["status"] = "running"

    async def wait(*unused):
        started.set()
        await asyncio.Future()

    async def work(item):
        if item:
            await started.wait()
            raise ValueError("bad")
        await sdk.agent("work", model="hubastra")

    monkeypatch.setattr(sdk.WorkflowAgent, "_wait", wait)
    with pytest.raises(ValueError, match="bad"):
        await sdk.parallel([0, 1], work, fail_fast=True)
    assert ("POST", "stop") in api.calls and api.calls[-1][0] == "DELETE"


@pytest.mark.asyncio
async def test_lazy_serial_turns_one_worker_and_schema_repair(api):
    api.answers = ["not JSON", '```json\n{"count": 2}\n```', "second"]
    worker = sdk.agent(model="corp-agy/neon")
    assert not api.calls
    schema = {"type": "object", "required": ["count"], "properties": {"count": {"type": "integer"}}}
    first, second = await asyncio.gather(worker("first", schema=schema), worker("next"))
    assert first.data == {"count": 2} and str(second) == "second" and second.kept
    assert api.calls.count(("POST", "sessions")) == 1 and api.calls.count(("POST", "send")) == 2
    assert [query["after_id"] for query in api.stream_requests] == ["0", "2", "4"]
    await worker.close()
    assert not first.kept and not second.kept and api.calls[-1][0] == "DELETE"


@pytest.mark.asyncio
async def test_schema_failure_after_only_one_repair(api):
    api.answers = ['{"bad":true}', "[]"]
    with pytest.raises(sdk.SchemaValidationError):
        await sdk.agent("first", model="hubsol", schema={"type": "object", "required": ["count"]})
    assert api.calls.count(("POST", "send")) == 1 and api.calls[-1][0] == "DELETE"


@pytest.mark.asyncio
async def test_quota_idle_restart_replay_and_sse_cursor(api, monkeypatch):
    delays = []

    async def delay(seconds):
        delays.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", delay)
    api.states = ["WAITING_QUOTA", "QUEUED", "SUBMITTED"]
    api.restart = True
    api.streams = [
        [dict(type="__session", agent_status="idle"), dict(type="status", id=5, agent_status="idle")],
        httpx.RemoteProtocolError("server restart"),
        [dict(type="text", id=6, content="finished", agent_status="running"),
         dict(type="status", id=7, content="turn ended (ok)")],
    ]
    result = await sdk.agent("wait for quota", model="hubneon")
    assert result.ok and result.text == "finished"
    assert len(api.delivery_ids) == 2 and len(set(api.delivery_ids)) == 1
    assert [query["after_id"] for query in api.stream_requests] == ["0", "5", "5"]
    assert delays == [0.25, 0.25, 0.5]


@pytest.mark.asyncio
async def test_history_replay_uses_current_delivery_and_last_assistant_message(api):
    api.user_log_id = 9
    api.streams = [[dict(type="__session", agent_status="running"),
                    dict(type="text", id=2, content="old"),
                    dict(type="status", id=3, content="turn ended (ok)"),
                    dict(type="text", id=10, content="draft", agent_status="idle"),
                    dict(type="text", id=11, content="final", agent_status="idle"),
                    dict(type="status", id=12, content="turn ended (ok)")]]
    result = await sdk.agent("work", model="hubsol")
    assert result.ok and result.text == "final"


@pytest.mark.asyncio
async def test_turn_ending_in_provider_error_is_not_success(api):
    api.streams = [[dict(type="status", id=2, content="turn ended (hub_error, 1 turns)")]]
    with pytest.raises(sdk.WorkflowError, match="hub_error"):
        await sdk.agent("work", model="hubsol")


@pytest.mark.asyncio
async def test_wait_for_submission_and_logs_fallback(api):
    api.states = ["WAITING_QUOTA", "SUBMITTED"]
    api.streams = [[dict(type="__session", agent_status="idle"),
                    dict(type="status", content="turn ended (ok)", id=2)]]
    result = await sdk.agent("work", model="hubsol")
    assert result.text == "fallback" and ("GET", "logs") in api.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["CANCELLED", "FAILED_BEFORE_SUBMIT", "DELIVERY_UNKNOWN"])
async def test_terminal_failure_returned_in_slot(api, state):
    api.states = [state]
    result, = await sdk.parallel(["hubgrok"], lambda model: sdk.agent("work", model=model))
    assert not result.ok and state in result.error and result.worker_name and result.model == "hubgrok"
    assert not api.stream_requests


@pytest.mark.asyncio
@pytest.mark.parametrize("keep,dirty,commits,kept", [
    (True, False, [], True), (False, True, [], True), (False, False, ["commit"], True),
    (False, None, [], True), (False, False, [], False),
])
async def test_wip_and_bounded_summary_preserve_full_results(api, keep, dirty, commits, kept):
    api.wip.update(readiness={"worker_dirty": dirty}, unmerged_commits=commits, uncommitted=[])
    api.answers = ["X" * 50000]
    sdk.phase("review")
    sdk.log("test", "x" * 30000)
    result = await sdk.agent("review", model="hubopus", keep_branch=keep)
    assert result.kept == kept and result.dirty == dirty and result.unmerged_commits == len(commits)
    assert result.head == "abc" and result.branch == "task-V-1"
    assert any(method == "DELETE" for method, _ in api.calls) == (not kept)
    summary = workflow_runner.persist(api.workflow, None, 1.5)
    assert len(summary) <= 8000 and summary.endswith(f"Full structured results saved to: {sdk.RESULTS_PATH}\n")
    output = json.loads(Path(sdk.RESULTS_PATH).read_text())
    assert output["phases"] == ["review"] and output["output_truncated"]
    assert output["results"][0]["text"] == result.text == "X" * 50000
    assert output["workers"][0]["worker_name"] == result.worker_name
    assert output["workers"][0]["kept"] == kept


@pytest.mark.parametrize("body,expected", [
    ("await asyncio.sleep(0); print('x' * 50000)", None),
    ("raise ValueError('bad')", "ValueError: bad"),
    ("os.kill(os.getpid(), signal.SIGTERM); await asyncio.Future()", "cancelled"),
])
def test_real_python_runner(tmp_path, body, expected):
    (tmp_path / "request.json").write_text(json.dumps(request_data(tmp_path)))
    (tmp_path / "script.py").write_text(
        "import asyncio, os, signal, orchestra_wf\nassert orchestra_wf.args == args == {'key': 5}\n"
        "assert os.getcwd() == CWD\nphase('discover'); log('ready')\n" + body)
    result = subprocess.run([sys.executable, "-m", "app.workflow_runner", str(tmp_path)],
                            capture_output=True, text=True, timeout=12, env={
                                "ORCHESTRA_URL": "http://test", "ORCHESTRA_WORKFLOW_TOKEN": "grant"})
    assert result.returncode == int(expected == "ValueError: bad"), result.stderr
    assert len(result.stdout) <= 8000 and str(tmp_path / "results.json") in result.stdout
    output = json.loads((tmp_path / "results.json").read_text())
    assert output["ok"] == (not expected) and output["error"] == expected
    assert output["phases"] == ["discover"] and "ready" in output["logs"][0]
    assert json.loads((tmp_path / "manifest.json").read_text())["finished"]


@pytest.mark.asyncio
async def test_restart_idle_progress_waits_for_resumed_turn(api, monkeypatch):
    monkeypatch.setattr(sdk, "_backoff", AsyncMock())
    api.streams = [
        [dict(type="text", id=2, content="in progress", agent_status="running")],
        [dict(type="__delivery", delivery_state="SUBMITTED", agent_status="idle", restart_pending=True),
         dict(type="status", id=3, content="reconnecting", agent_status="idle"),
         dict(type="user_message", id=4, origin_detail={"subtype": "restart"}),
         dict(type="text", id=5, content="finished", agent_status="running"),
         dict(type="status", id=6, content="turn ended (end_turn, 1 turns)", agent_status="idle")],
    ]
    result = await sdk.agent("work", model="worker")
    assert result.ok and result.text == "finished" and not result.kept


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["idle", "running", "interrupted"])
async def test_restart_failure_keeps_worker_and_records_failed_step(api, status):
    api.wip.update(status=status, restart_pending=True)
    api.streams = [[dict(type="text", id=1, content="working", agent_status="running"),
                    dict(type="__delivery", delivery_state="SUBMITTED", agent_status=status,
                         restart_pending=True),
                    dict(type="status", id=2, content="turn ended (interrupted_by_restart)")]]
    result, = await sdk.parallel(["work"], lambda prompt: sdk.agent(prompt, model="worker"))
    assert not result.ok and result.kept and "interrupted_by_restart" in result.error
    assert ("POST", "stop") not in api.calls and all(method != "DELETE" for method, _ in api.calls)
    workflow_runner.persist(api.workflow, None, 1)
    output = json.loads(Path(sdk.RESULTS_PATH).read_text())
    assert not output["workers"][0]["ok"] and not output["results"][0]["ok"]


@pytest.mark.asyncio
async def test_idle_without_turn_end_times_out_and_keeps_recovering_worker(api, monkeypatch):
    api.wip.update(status="running", restart_pending=True)
    api.streams = [[dict(type="text", id=1, content="working", agent_status="running"),
                    dict(type="__delivery", delivery_state="SUBMITTED", agent_status="idle")]]
    async def blocked(*args):
        await asyncio.Future()
    monkeypatch.setattr(sdk, "_backoff", blocked)
    with pytest.raises(sdk.WorkflowError, match="TimeoutError") as error:
        await sdk.agent("work", model="worker", timeout=0.2)
    assert not error.value.result.ok and error.value.result.kept
    assert ("POST", "stop") not in api.calls and all(method != "DELETE" for method, _ in api.calls)


@pytest.mark.asyncio
async def test_old_success_marker_cannot_win_against_pending_recovery(api, monkeypatch):
    api.wip["restart_pending"] = True
    api.streams = [[dict(type="text", id=2, content="working"),
                    dict(type="status", id=3, content="turn ended (ok)", agent_status="idle")]]
    request = sdk._api

    async def with_recovery(method, path, **kwargs):
        response = await request(method, path, **kwargs)
        if path.startswith("/api/message-deliveries/"):
            response["restart_pending"] = True
        return response

    monkeypatch.setattr(sdk, "_api", with_recovery)
    with pytest.raises(sdk.WorkflowError, match="interrupted_by_restart") as error:
        await sdk.agent("work", model="worker")
    assert not error.value.result.ok and error.value.result.kept
    assert all(method != "DELETE" for method, _ in api.calls)


@pytest.fixture
def run_research_template(api, monkeypatch):
    from app import mcp_stdio, pipeline
    from app.routes.workflows import WorkflowRequest

    path = pipeline.prompt_path("default", "skills/deep-research-swarm.md")
    launch, evidence, grade = re.findall(r"```python\n(.*?)```", path.read_text(encoding="utf-8"), re.S)
    folder = api.workflow.folder
    receipt = {"run_id": sdk.RUN_ID, "bg_job_id": "job", "results_path": sdk.RESULTS_PATH}
    post = AsyncMock(return_value=receipt)
    monkeypatch.setattr(mcp_stdio, "_api", post)
    monkeypatch.setattr(mcp_stdio, "ROLE", "orchestrator")
    monkeypatch.setattr(mcp_stdio, "ACCESS_MODE", "full")
    monkeypatch.setattr(mcp_stdio, "DISABLED_TOOLS", [])
    monkeypatch.setattr(mcp_stdio, "LOOP_DETECT_ENABLED", False)
    monkeypatch.setattr(sdk, "Workflow", lambda folder, request: api.workflow)
    monkeypatch.setitem(sys.modules, "orchestra_wf", sdk)
    monkeypatch.setattr(sys, "path", sys.path.copy())
    monkeypatch.chdir(folder)

    async def run(template, inputs, answers):
        source, worker_limit = {"evidence": (evidence, 3), "grade": (grade, 1)}[template]
        call = {}
        exec(compile(launch, str(path), "exec"), dict(
            source=source, inputs=inputs, worker_limit=worker_limit,
            orchestra_tool_call=lambda **kwargs: call.update(kwargs),
        ))
        await mcp_stdio.mcp.orchestra_tool_call(**call)
        post.assert_awaited_once()
        assert post.await_args.args == ("POST", "/api/workflows/run")
        request = WorkflowRequest.model_validate(post.await_args.kwargs["json"])
        assert request.max_workers == worker_limit and request.args == inputs
        api.workflow.request.update(request.model_dump(exclude={"cwd"}))
        api.answers = answers.copy()
        (folder / "script.py").write_text(request.script, encoding="utf-8")
        (folder / "request.json").write_text(json.dumps(api.workflow.request), encoding="utf-8")
        await workflow_runner.run(folder)
        return json.loads((folder / "manifest.json").read_text(encoding="utf-8"))

    return run


@pytest.mark.asyncio
@pytest.mark.parametrize(("decision", "options", "models", "complete"), [
    ("continue", {}, ["hubhelium", "hubgrok", "hubastra"], True),
    ("continue", {"grave_model": "hubneon", "measurement": ""}, ["hubhelium", "hubneon"], True),
    ("covered", {}, ["hubhelium"], True),
    ("blocked", {}, ["hubhelium"], False),
    ("continue", {"grave_model": "hubopus"}, [], False),
    ("continue", {"grave_model": "hub-grok-4.7"}, [], False),
])
async def test_deep_research_evidence_template(run_research_template, api, decision, options, models, complete):
    brief = "Recompute the median from records.csv using the fixed cohort."
    prior = "Earlier rejection and exact source"
    manifest = await run_research_template("evidence", {
        "question": "Did the latency improve?", "measurement": brief, "owned_dirs": ["evidence"], **options,
    }, [json.dumps({"decision": decision, "evidence": prior}), "GRAVEYARD_CLEAN", "Median 5 from 11 rows"])
    assert manifest["finished"] and manifest["complete"] is complete
    assert [worker["model"] for worker in manifest["workers"]] == models
    assert [worker["model"] for worker in api.spawns] == models
    assert manifest["phases"] == (["step-zero-librarian"] if models else []) + (
        ["independent-evidence"] if len(models) > 1 else [])
    assert all(worker["owned_dirs"] == ["evidence"] for worker in api.spawns)
    if not models:
        assert "Supply hubgrok or hubneon as the grave_model alias" in manifest["error"]
    if len(models) > 1:
        assert prior in api.spawns[1]["initial_task_title"]
        assert manifest["results"][1]["text"] == "GRAVEYARD_CLEAN"
    if "hubastra" in models:
        prompt = api.spawns[2]["initial_task_title"]
        assert brief in prompt and prior not in prompt


@pytest.mark.asyncio
@pytest.mark.parametrize(("overrides", "rejection"), [
    ({}, None),
    ({"author_models": ["hubsol", "hubhelium"]}, "different family"),
    ({"author_models": ["hubastra62"], "grader_model": "hubastra"}, "different family"),
    ({"author_models": ["hub-gemini-4-helium"]}, "Supply a known author_models alias"),
    ({"author_models": ["unknown"]}, "Supply a known author_models alias"),
    ({"author_models": []}, "Supply a known author_models alias"),
    ({"grader_model": "hub-gemini-4-neon"}, "Supply a supported grader_model alias"),
    ({"grader_model": "unknown"}, "Supply a supported grader_model alias"),
    ({"blind_packet_reviewed": False}, "blind packet"),
    ({"packet": {"task": "Task", "evidence": "Data", "submission": "Work", "answer_key": "KEY"}}, "blind packet"),
])
async def test_deep_research_mock_grading_template(run_research_template, api, overrides, rejection):
    packet = {"task": "Estimate the median", "evidence": "3, 5, 9", "submission": "The median is 5."}
    marks = {"correctness": 35, "evidence": 30, "limitations": 15, "reproducibility": 10, "rationale": "Limited detail"}
    manifest = await run_research_template("grade", {
        "grader_model": "hubneon", "author_models": ["hubsol", "hubgrok"],
        "packet": packet, "blind_packet_reviewed": True, **overrides,
    }, [json.dumps(dict(marks, correctness=36)), json.dumps(marks)])
    if rejection:
        assert not manifest["complete"] and rejection in manifest["error"]
        assert not api.calls
        return
    assert manifest["complete"] and manifest["phases"] == ["blind-mock-grading"]
    grader, = api.spawns
    assert grader["model"] == "hubneon"
    prompt = grader["initial_task_title"]
    assert json.dumps(packet) in prompt
    assert all(value not in prompt for value in ("hubsol", "hubgrok", "hubneon", "author_models", "answer_key"))
    assert api.calls.count(("POST", "send")) == 1
    assert manifest["results"][0]["data"] == marks
    assert manifest["logs"][-1].endswith("Mock score (0–100) 90")


@pytest.mark.parametrize("outcomes,expected_total,expected_failed", [
    ([True, False, True], 3, 1),
    ([False, False], 2, 2),
    ([True, True], 2, 0),
    ([], 0, 0),
])
def test_persist_records_turn_counts_and_footer_survives_3000_char_tail(
    api, outcomes, expected_total, expected_failed,
):
    workflow = api.workflow
    workflow.results = [sdk.WorkflowResult(ok=ok, worker_name=f"w{i}") for i, ok in enumerate(outcomes)]
    workflow.logs = [f"line-{i}: " + ("x" * 120) for i in range(90)]
    assert len("\n".join(workflow.logs)) > 8000

    summary = workflow_runner.persist(workflow, None, 1.25)
    assert len(summary) <= 8000
    tail = summary[-3000:]
    expected_line = f"SDK turns failed: {expected_failed}/{expected_total}"
    location_line = f"Full structured results saved to: {workflow.folder / 'results.json'}"
    assert expected_line in tail
    assert location_line in tail
    assert tail.index(expected_line) < tail.index(location_line)
    assert summary.endswith(location_line + "\n")

    for name in ("results.json", "manifest.json"):
        payload = json.loads((workflow.folder / name).read_text(encoding="utf-8"))
        assert payload["ok"] is True
        assert payload["turns_total"] == expected_total
        assert payload["turns_failed"] == expected_failed
    manifest = json.loads((workflow.folder / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["finished"] is True and manifest["complete"] is True


@pytest.mark.asyncio
async def test_persist_counts_failed_turn_even_after_successful_retry(api):
    api.states = ["FAILED_BEFORE_SUBMIT", "SUBMITTED"]
    with pytest.raises(sdk.WorkflowError):
        await sdk.agent("attempt 1", model="hubneon")
    retry = await sdk.agent("attempt 2", model="hubneon")
    assert retry.ok is True
    summary = workflow_runner.persist(api.workflow, None, 0.5)
    assert "SDK turns failed: 1/2" in summary[-3000:]
    for name in ("results.json", "manifest.json"):
        payload = json.loads((api.workflow.folder / name).read_text(encoding="utf-8"))
        assert payload["ok"] is True
        assert payload["turns_total"] == 2
        assert payload["turns_failed"] == 1


@pytest.mark.asyncio
async def test_finish_recovery_missing_results_writes_unknown_turn_counts(tmp_path, monkeypatch):
    from app import workflow_runs as runs
    from app.routes import bg

    monkeypatch.setattr(bg, "WORKFLOW_RUNS_DIR", tmp_path)
    run_id = "wf-1234567890"
    folder = tmp_path / run_id
    folder.mkdir()
    runs.save(run_id, "state.json", {"run_id": run_id, "bg_job_id": "job-1", "status": "active"})
    runs.save(run_id, "workers.json", {"workers": {}})

    await runs.finish(run_id, "job-1", "failed")
    for name in ("results.json", "manifest.json"):
        payload = json.loads((folder / name).read_text(encoding="utf-8"))
        assert payload["ok"] is False
        assert payload["turns_total"] is None
        assert payload["turns_failed"] is None
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["finished"] is True and manifest["complete"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("existing,expected_complete,expected_total,expected_failed", [
    (
        {"ok": True, "results": [{"ok": True}, {"ok": False}, {"ok": True}]},
        True, 3, 1,
    ),
    (
        {"ok": True, "results": [{"ok": True}, {"ok": False}], "turns_total": 5, "turns_failed": 2},
        True, 5, 2,
    ),
    (
        {"ok": False, "results": [], "turns_total": None, "turns_failed": None},
        False, None, None,
    ),
])
async def test_finish_recovery_torn_pair_synthesizes_manifest(
    tmp_path, monkeypatch, existing, expected_complete, expected_total, expected_failed,
):
    from app import workflow_runs as runs
    from app.routes import bg

    monkeypatch.setattr(bg, "WORKFLOW_RUNS_DIR", tmp_path)
    run_id = "wf-abcdef0123"
    folder = tmp_path / run_id
    folder.mkdir()
    runs.save(run_id, "state.json", {"run_id": run_id, "bg_job_id": "job-2", "status": "active"})
    runs.save(run_id, "workers.json", {"workers": {}})
    (folder / "results.json").write_text(json.dumps(existing), encoding="utf-8")
    assert not (folder / "manifest.json").exists()

    await runs.finish(run_id, "job-2", "completed")
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["finished"] is True
    assert manifest["complete"] is expected_complete
    assert manifest["turns_total"] == expected_total
    assert manifest["turns_failed"] == expected_failed
