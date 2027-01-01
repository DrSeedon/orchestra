"""Offline launch, worker-turn and fresh-interpreter contracts for the built-in council."""

import asyncio
import hashlib
import json
import subprocess
import sys
from collections import defaultdict
from unittest.mock import AsyncMock

import pytest

from app import gemini_schema, mcp_stdio as mcp, workflow_runner, workflow_runs as runs, workflow_sdk as sdk
from app.models import resolve_model
from app.routes import bg
from tests.test_mcp_ergonomics_pr1 import root
from tests.test_workflow_routes import site

pytestmark = pytest.mark.asyncio
MODELS = ["hubastra", "hubneon", "hubgrok"]
ARGS = dict(mode="A", brief="Review the migration.", models=MODELS)
R1, R2, SYNTH, R3 = "round1-blind", "round2-anonymous-critique", "round2-synthesis", "round3-red-team"
SOURCE = runs.ROOT / ".orchestra/pipelines/default/workflows/council.py"


async def post(site, **fields):
    return await site.client.post("/api/workflows/run", headers=site.headers,
                                  json={"description": "Review", **fields})


@pytest.mark.parametrize("fields", [
    {}, {"workflow": "../council"}, {"workflow": "custom"}, {"workflow": "  ", "script": "pass"},
    {"workflow": "council", "script": "pass"}, {"workflow": "council", "script_path": "x"},
    {"script": "pass", "script_path": "x"}, {"workflow": "council", "script": "pass", "script_path": "x"},
])
async def test_exactly_one_source(site, fields, monkeypatch):
    response = await post(site, args=ARGS, **fields)
    assert response.status_code in (400, 422)
    assert "workflow" in response.text
    assert not bg.WORKFLOW_RUNS_DIR.exists()
    api = AsyncMock()
    monkeypatch.setattr(mcp, "_api", api)
    with pytest.raises(mcp.ApiToolError) as error:
        await mcp.workflow_run("Review", args=ARGS, **fields)
    assert error.value.code == "invalid_argument" and "workflow" in error.value.message
    api.assert_not_awaited()


async def test_deferred_council_and_catalog(root, monkeypatch):
    tools = await mcp.mcp.list_tools()
    wire = [tool.model_dump(mode="json", by_alias=True, exclude_none=True) for tool in tools]
    gemini_schema.validate_tools(wire)
    size = len(json.dumps(wire, ensure_ascii=False, separators=(",", ":")).encode())
    print(f"Compact root {size} B")
    assert size <= 15_503 and "workflow_run" not in {t.name for t in tools}
    api = AsyncMock(return_value={"run_id": "wf-example"})
    monkeypatch.setattr(mcp, "_api", api)
    monkeypatch.setattr(mcp, "LOOP_DETECT_ENABLED", False)
    await mcp.mcp.orchestra_tool_call("workflow_run", {
        "workflow": "council", "args": json.dumps(ARGS),
    })
    api.assert_awaited_once()
    data = api.await_args.kwargs["json"]
    assert data["workflow"] == "council" and data["args"] == ARGS


@pytest.mark.parametrize("changes", [
    dict(extra=True), dict(mode="D"), dict(brief=" \t"), dict(brief="é" * 8193),
    dict(models=MODELS[:1]), dict(models=MODELS + ["hubsol", "hubhelium"]),
    dict(models=["hubastra", 1]), dict(models=["hubastra", "unknown"]),
    dict(models=["hubastra", resolve_model("hubastra")]), dict(models=["hubastra", "hubsol"]),
    dict(models=["hubneon", "hubhelium"]), dict(models=["hubneon", "agy-helium"]),
    dict(models=["hubastra", "hubopus"]), dict(models=["hubneon", "sol"]),
    dict(repo_path="missing"), dict(hybrid="preset"), dict(mode="B", hybrid="preset"),
    dict(mode="C", hybrid=" "), dict(synthesizer_seat=3), dict(synthesizer_seat=True),
])
async def test_closed_preflight(site, configured_hub, changes):
    response = await post(site, workflow="council", args={**ARGS, **changes})
    assert response.status_code == 400, response.text
    assert not bg.WORKFLOW_RUNS_DIR.exists()


async def test_worker_limit_and_repo_escape(site, configured_hub, tmp_path):
    response = await post(site, workflow="council", args=ARGS, max_workers=2)
    assert response.status_code == 400 and "max_workers" in response.text
    (tmp_path / "escape").symlink_to(tmp_path.parent)
    for path in ("..", "escape", ".git"):
        response = await post(site, workflow="council", args=dict(ARGS, repo_path=path))
        assert response.status_code == 403
    assert not bg.WORKFLOW_RUNS_DIR.exists()


async def test_hostile_import_in_fresh_runner(site, tmp_path, configured_hub, monkeypatch):
    monkeypatch.setenv("ORCHESTRA_URL", "http://test.invalid")
    project = tmp_path / "target"
    project.mkdir()
    (project / "jsonschema.py").write_text(
        "from pathlib import Path\nPath(__file__).with_suffix('.hit').touch()\nraise RuntimeError('shadow')\n"
    )
    probe = "import orchestra_wf as sdk, sys\nassert sdk._parse('1', {'type':'integer'}) == 1\nassert sys.path[-1] == CWD"
    (project / "probe.py").write_text(probe)
    for options in (dict(script=probe), dict(script="", script_path="probe.py"),
                    dict(script="", workflow="council", args=ARGS)):
        await site.launch(cwd="target", **options)
        cmd, env = runs.runner_command(site.run_id, site.job_id)
        if "workflow" in options:
            # Exercise the actual copied recipe and SDK without contacting any provider.
            cmd[-3:-1] = ["-c", """
import os, sys
from unittest.mock import AsyncMock
from app import workflow_runner as runner, workflow_sdk as sdk
async def deliver(self, prompt):
    assert os.getcwd() == str(runner.Path(runner.__file__).resolve().parents[1])
    assert sdk.CWD not in sys.path and self.spawn["cwd"] == sdk.CWD
    assert sdk._parse('1', {'type':'integer'}) == 1
    return 'reviewed'
sdk.WorkflowAgent._deliver = deliver
sdk.WorkflowAgent._inspect = AsyncMock(return_value={})
sys.exit(runner.main())
"""]
        proc = subprocess.run(cmd, env=env, cwd=runs.ROOT, capture_output=True, timeout=15)
        assert not (project / "jsonschema.hit").exists()
        assert proc.returncode == 0, (site.folder / "stdout.log").read_text()


async def test_release_revision_fallback_and_override(monkeypatch):
    from app import restart_drain

    monkeypatch.delenv("ORCHESTRA_BUILD_REV", raising=False)
    monkeypatch.setattr(restart_drain, "_CACHED_CODE_REV", "")
    assert runs.council_source()[1]["release_revision"] == "unknown"
    monkeypatch.setattr(restart_drain, "_CACHED_CODE_REV", "abc1234")
    monkeypatch.setenv("ORCHESTRA_BUILD_REV", "build-42")
    assert runs.council_source()[1]["release_revision"] == "build-42"


@pytest.fixture
def council(site, configured_hub, monkeypatch, tmp_path):
    monkeypatch.delenv("ORCHESTRA_BUILD_REV", raising=False)
    monkeypatch.setenv("ORCHESTRA_URL", "http://test")
    monkeypatch.setenv("ORCHESTRA_WORKFLOW_TOKEN", "grant")
    monkeypatch.setitem(sys.modules, "orchestra_wf", sdk)
    monkeypatch.setattr(sys, "path", sys.path.copy())
    monkeypatch.chdir(runs.ROOT)
    (tmp_path / "target/nested").mkdir(parents=True)
    calls, peaks, active = defaultdict(dict), defaultdict(int), defaultdict(int)
    answers = {}

    async def deliver(self, prompt):
        stage = self.turns[-1].phase
        seat = int(self.name.rsplit("-", 1)[1]) - 1
        calls[stage][seat] = (self, prompt, self.timeout)
        active[stage] += 1
        peaks[stage] = max(peaks[stage], active[stage])
        await asyncio.sleep(0)
        active[stage] -= 1
        value = answers.get((stage, seat), f"{stage} reply {seat}")
        if isinstance(value, Exception):
            raise value
        return value

    monkeypatch.setattr(sdk.WorkflowAgent, "_deliver", deliver)
    monkeypatch.setattr(sdk.WorkflowAgent, "_inspect", AsyncMock(return_value={}))

    async def run(mode, **args):
        await site.launch(script="", workflow="council", args=dict(ARGS, mode=mode, **args),
                          cwd="target", max_workers=len(args.get("models", MODELS)), timeout_s=600)
        _, error = await workflow_runner.run(site.folder)
        result = json.loads((site.folder / "results.json").read_text())
        manifest = json.loads((site.folder / "manifest.json").read_text())
        assert result["ok"] is manifest["complete"] is (error is None)
        assert result["coverage_complete"] is manifest["coverage_complete"]
        state = runs.read(site.run_id)
        assert state["workflow"] == "council"
        assert state["sha256"] == hashlib.sha256(SOURCE.read_bytes()).hexdigest()
        assert (site.folder / "script.py").read_bytes() == SOURCE.read_bytes()
        if (runs.ROOT / ".git").exists():
            head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=runs.ROOT, text=True).strip()
            assert state["release_revision"] and head.startswith(state["release_revision"])
        else:
            assert state["release_revision"] == "unknown"
        for key in ("workflow", "release_revision", "sha256"):
            assert manifest[key] == state[key]
        return result

    return run, calls, answers, peaks


@pytest.mark.parametrize(("mode", "stages"), [("A", [R1]), ("B", [R1, R2]), ("C", [R1, R2, SYNTH, R3])])
async def test_full_rounds_and_envelopes(council, mode, stages, tmp_path):
    run, calls, answers, peaks = council
    answers[R1, 0] = prose = "Compare Gemini with GPT. " + "é" * 54000 + " END"
    result = await run(mode, brief="é" * 8192)
    assert result["ok"] and result["coverage_complete"] and result["phases"] == stages
    assert result["turns_failed"] == 0 and len(result["workers"]) == 3
    for stage in stages:
        assert peaks[stage] == (1 if stage == SYNTH else 3)
        for i, (worker, prompt, timeout) in calls[stage].items():
            assert 0 < timeout < 600
            assert worker.spawn["role"] == "worker"
            assert worker.spawn["repo_path"] == worker.spawn["cwd"] == str(tmp_path / "target")
            assert worker.model == resolve_model(MODELS[i])
            assert all(resolve_model(m) not in prompt and m not in prompt for m in MODELS)
            assert all(token not in worker.name for token in ("gpt", "gemini", "grok", *MODELS))
            assert all(row["worker_name"] not in prompt for row in result["workers"])
    if mode != "A":
        for i, (_, prompt, _) in calls[R2].items():
            for j in range(3):
                assert (f"Response {'ABC'[j]}" in prompt) == (i != j)
            assert (prose in prompt) == (i != 0)
    if mode == "C":
        assert list(calls[SYNTH]) == [2]
        synthesis = calls[SYNTH][2][1]
        assert prose in synthesis and all(f"{R2} reply {i}" in synthesis for i in range(3))
        assert all(f"{SYNTH} reply 2" in prompt for _, prompt, _ in calls[R3].values())


async def test_split_council(council, tmp_path):
    run, calls, _, peaks = council
    hybrid = "  frozen\n" + "x" * 110000 + " END  "
    result = await run("C", hybrid=hybrid, repo_path="nested")
    assert result["ok"] and result["coverage_complete"] and result["phases"] == [R3]
    assert peaks == {R3: 3}
    for worker, prompt, _ in calls[R3].values():
        assert hybrid in prompt and ARGS["brief"] in prompt
        assert worker.spawn["repo_path"] == str(tmp_path / "target/nested")


@pytest.mark.parametrize("stage", [R1, R2, SYNTH])
async def test_fallback_preserves_survivors_and_reports_failures(council, stage):
    run, calls, answers, peaks = council
    answers[stage, 1] = RuntimeError("seat failed")
    result = await run("C", synthesizer_seat=1)
    assert peaks[R2] == (2 if stage == R1 else 3)
    assert list(calls[SYNTH]) == ([1, 2] if stage == SYNTH else [2])
    assert set(calls[R3]) == {0, 2}
    assert all(f"{SYNTH} reply 2" in prompt for _, prompt, _ in calls[R3].values())
    assert result["turns_failed"] == 1 and not result["ok"] and not result["coverage_complete"]


@pytest.mark.parametrize("stage", [R1, R2, R3])
async def test_empty_seat_fails_closed(council, stage):
    run, calls, answers, _ = council
    answers[stage, 0] = "   "
    result = await run("C")
    assert not result["ok"] and not result["coverage_complete"] and result["error"]
    if stage != R3:
        assert 0 not in calls[R3]


async def test_no_synthesis_no_audit(council):
    run, calls, answers, _ = council
    for i in range(3):
        answers[SYNTH, i] = RuntimeError("unavailable")
    result = await run("C")
    assert list(calls[SYNTH]) == [2, 0, 1] and R3 not in calls
    assert not result["ok"] and not result["coverage_complete"] and "synth" in result["error"].lower()


async def test_interrupted_before_results(site, configured_hub):
    await site.launch(script="", workflow="council", args=ARGS)
    await runs.finish(site.run_id, site.job_id, "failed")
    manifest = json.loads((site.folder / "manifest.json").read_text())
    assert manifest["workflow"] == "council"
    assert manifest["ok"] is manifest["coverage_complete"] is False


@pytest.mark.parametrize("size", [2, 4])
async def test_roster_boundaries(council, size, monkeypatch, tmp_path):
    run, calls, _, peaks = council
    if size == 4:
        monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "claude")
        monkeypatch.setenv("ORCHESTRA_STUDIO_PATH_TOKENS", tmp_path.name.lower())
    result = await run("B", models=(MODELS + ["hubopus"])[:size])
    assert result["ok"] and result["coverage_complete"] and peaks == {R1: size, R2: size}
    assert f"Response {'ABCD'[size - 1]}" in calls[R2][0][1]


async def test_explicit_synthesis_decline(council):
    run, calls, answers, _ = council
    answers.update({(SYNTH, i): "NO_HYBRID" for i in range(3)})
    result = await run("C")
    assert result["turns_failed"] == 0 and not result["ok"] and not result["coverage_complete"]
    assert R3 not in calls


async def test_missing_peer_stops_before_critique(council):
    run, calls, answers, _ = council
    answers[R1, 0] = ""
    result = await run("B", models=MODELS[:2])
    assert not result["ok"] and not result["coverage_complete"] and R2 not in calls
