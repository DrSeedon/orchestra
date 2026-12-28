"""Verification admission across a lost response and worktree races."""

from contextlib import contextmanager
import json
import subprocess
from unittest.mock import AsyncMock

import httpx
import pytest

from app import db, mcp_stdio as mcp, task_verification as verify
from tests.test_task_verification import case, git, reserve
from tests.test_verification_retry import transient


@pytest.fixture
def transport(monkeypatch):
    def install(handler):
        mock = httpx.MockTransport(handler)
        monkeypatch.setattr(mcp, "_transport_options", lambda _: {"transport": mock})

    monkeypatch.setattr(mcp, "ORCHESTRA_URL", "http://test.invalid")
    monkeypatch.setattr(mcp, "_RETRY_BASE_DELAY_S", 0.001)
    return install


@pytest.mark.asyncio
@pytest.mark.parametrize("submit,retry", [(False, False), (True, False), (False, True), (True, True)])
@pytest.mark.parametrize("failure", [httpx.ReadTimeout, httpx.RemoteProtocolError])
async def test_lost_admission_replays_one_real_receipt(case, transport, submit, retry, failure):
    source = transient(case, submit=submit) if retry else ""
    worker = "worker" if submit else ""
    expected = {"worker": worker, "submit": submit}
    if source:
        expected["retry_of"] = source
    attempts = []

    def admit(request):
        assert request.method == "POST" and request.url.path == "/api/task-verifications"
        body = json.loads(request.content)
        assert body == expected
        result, created = verify._admit("parent" if submit else "worker", **body)
        attempts.append((result["operation_id"], created, request.extensions["timeout"]["read"]))
        if len(attempts) == 1:
            raise failure("response lost", request=request)
        return httpx.Response(200, json=result)

    transport(admit)
    reply = json.loads(await mcp.verify_task(worker, f"retry:{source}" if source else "", submit))
    key = reply["operation_id"]
    assert reply["cached"] and reply["state"] == "requested" and key != source
    assert attempts == [(key, True, 60), (key, False, 60)]


@pytest.mark.asyncio
async def test_second_timeout_preserves_unknown_outcome_and_recovery_steps(transport):
    calls = []

    def lose(request):
        calls.append(request.content)
        raise httpx.ReadTimeout("response lost", request=request)

    transport(lose)
    with pytest.raises(mcp.ApiToolError) as caught:
        await mcp.verify_task()
    error = caught.value
    assert len(calls) == 2 and calls[0] == calls[1]
    assert error.code == "transport_timeout" and error.outcome_unknown
    assert error.details["exception_type"] == "ReadTimeout"
    for phrase in ("verify_task", "same clean commit", "idempotent", "operation_id", "duplicate"):
        assert phrase in error.message


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [403, 404, 409, 422, 429])
async def test_refusals_do_not_replay(transport, status):
    calls = []

    def refuse(request):
        calls.append(request.method)
        return httpx.Response(status, json={"detail": "refused"})

    transport(refuse)
    with pytest.raises(mcp.ApiToolError) as caught:
        await mcp.verify_task()
    assert calls == ["POST"]
    assert caught.value.status == status and caught.value.message == "refused"


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [httpx.ReadTimeout("lost"),
                                    mcp.ApiToolError(code="transport_timeout", message="lost")])
async def test_replay_can_admit_when_first_request_was_lost(monkeypatch, failure):
    admitted = {"operation_id": "a" * 32, "cached": False}
    api = AsyncMock(side_effect=[failure, admitted])
    monkeypatch.setattr(mcp, "_api", api)
    monkeypatch.setattr(mcp, "_RETRY_BASE_DELAY_S", 0.001)
    assert json.loads(await mcp.verify_task()) == admitted
    first, replay = api.await_args_list
    assert first == replay


@pytest.mark.parametrize("change", ["clean", "untracked", "tracked", "staged", "head", "branch", "assignment"])
def test_probe_precedes_task_lock_and_rejects_drift(case, monkeypatch, change):
    locked = False
    probes = []
    run = subprocess.run

    def observe(command, *args, **kwargs):
        if "status" in command and "--ignore-submodules=none" in command:
            probes.append(locked)
        return run(command, *args, **kwargs)

    @contextmanager
    def operation():
        nonlocal locked
        if change == "untracked":
            (case.repo / "new").touch()
        elif change in ("tracked", "staged"):
            (case.repo / "feature.py").write_text("value = 3\n")
            if change == "staged":
                git(case.repo, "add", "feature.py")
        elif change == "head":
            git(case.repo, "commit", "--allow-empty", "-m", "same tree")
        elif change == "branch":
            git(case.repo, "switch", "-c", "different")
        elif change == "assignment":
            with db._conn() as conn:
                conn.execute("UPDATE sessions SET branch='changed' WHERE id='worker'")
        locked = True
        try:
            yield
        finally:
            locked = False

    monkeypatch.setattr(subprocess, "run", observe)
    monkeypatch.setattr(verify.active_runtime(), "operation", operation)
    if change == "clean":
        assert reserve()
    else:
        code = {"assignment": "assignment_changed", "head": "verification_stale"}.get(
            change, "clean_committed_candidate_required")
        with pytest.raises(verify.Refused, match=code):
            reserve()
        with db._conn() as conn:
            assert conn.execute("SELECT COUNT(*) FROM task_verifications").fetchone()[0] == 0
    assert probes and not probes[0]


def test_read_probes_outside_lock_and_suppresses_stale_result(case, monkeypatch):
    key = reserve()
    verify._execute(key)
    locked = False
    candidate = verify._candidate

    @contextmanager
    def operation():
        nonlocal locked
        locked = True
        try:
            yield
        finally:
            locked = False

    def probe(worker):
        assert not locked
        return candidate(worker)

    monkeypatch.setattr(verify.active_runtime(), "operation", operation)
    monkeypatch.setattr(verify, "_candidate", probe)
    assert verify.read("worker", key)["result"]["status"] == "passed"
    (case.repo / "new").touch()
    row = verify.read("worker", key)
    assert row["stale"] and "result" not in row
