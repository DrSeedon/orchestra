"""Legacy Hub compact turns against synthetic project, thread and workspace copies."""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app import backend_hub as hub, hub_pool, hub_workspace as hw
from tests.test_hub_workspace import FakeSsh, _git, _offline_hub_pool, _turn, repo  # noqa: F401


class CompactHub:
    def __init__(self):
        self.projects = {}
        self.threads = {}
        self.calls = []
        self.status = "completed"
        self.edit = lambda _: None
        self.launch_error = None

    async def tool_call(self, name, args):
        self.calls.append((name, args))
        if name == "t3_project_create":
            project = f"project-{len(self.calls)}"
            self.projects[project] = {"id": project, **args}
            return {"id": project}
        if name == "t3_project_read":
            return self.projects[args["projectId"]]
        if name == "t3_project_delete":
            del self.projects[args["projectId"]]
            return {}
        if name in {"t3_thread_launch", "t3_thread_send"}:
            if name == "t3_thread_launch":
                if self.launch_error is not None:
                    raise self.launch_error
                thread = f"thread-{len(self.calls)}"
                self.threads[thread] = args["projectId"]
            else:
                thread = args["threadId"]
            self.edit(Path(self.projects[self.threads[thread]]["workspaceRoot"]))
            return {"threadId": thread, "runId": f"run-{len(self.calls)}"}
        if name == "t3_thread_wait":
            return {"status": self.status, "timedOut": False}
        if name == "t3_thread_read":
            return {"items": []}
        if name in {"t3_thread_interrupt", "t3_thread_organize"}:
            return {}
        raise AssertionError(name)

    def submissions(self):
        return [args for name, args in self.calls if name in {"t3_thread_launch", "t3_thread_send"}]


@pytest.fixture
def legacy(repo, tmp_path, monkeypatch):
    ssh = FakeSsh(tmp_path / "hub")
    client = CompactHub()
    bridge = SimpleNamespace(
        identity=lambda: SimpleNamespace(role="worker", base_branch="", parent_name="parent"),
        run=AsyncMock(),
    )
    attachments = Mock()
    monkeypatch.setattr(hw.HubSsh, "from_env", classmethod(lambda _: ssh))
    monkeypatch.setattr(hub, "hub_configured", lambda: None)
    monkeypatch.setenv("ORCHESTRA_HUB_PROJECTS_FILE", str(tmp_path / "hub-projects.json"))

    def backend(phase="", resume=None, paths=None):
        instance = hub.HubBackend("hub-gpt-6.2-sol", str(repo), resume_session_id=resume,
                                  paths=["calc.py"] if paths is None else paths, scope=str(repo), bridge=bridge)
        instance.compact_recovery_phase = phase
        instance._client = AsyncMock(return_value=client)
        instance.set_attachment_hook(attachments)
        return instance

    return SimpleNamespace(backend=backend, client=client, ssh=ssh, bridge=bridge, attachments=attachments)


def queue_report(root):
    (root / hub.OUTBOX_NAME).write_text(json.dumps({
        "tool": "send_message", "args": {"message": "synthetic report"},
    }) + "\n")


@pytest.mark.asyncio
async def test_scratch_is_empty_and_ack_defers_archive_through_regular_failure(legacy, repo, monkeypatch):
    initial = legacy.backend()
    assert (await _turn(initial, "work"))[-1].metadata["ok"]
    old = initial._state
    before = old.path().read_bytes()
    head = _git(repo, "rev-parse", "HEAD")
    original = (repo / "calc.py").read_bytes()
    legacy.attachments.reset_mock()
    base = Path(await legacy.ssh.base_dir_for(str(repo)))
    base.mkdir()
    (base / "base-only.txt").write_text("warm marker")
    monkeypatch.setattr(hw, "project_options", lambda _: hw.ProjectOptions(persistent=True))

    def scratch_edit(root):
        assert not list(root.iterdir())
        (root / "calc.py").write_text("scratch edit")
        queue_report(root)

    legacy.client.edit = scratch_edit
    scratch = legacy.backend("scratch")
    assert (await _turn(scratch, "summarize the supplied journal"))[-1].metadata["ok"]
    assert legacy.client.submissions()[-1]["message"] == "summarize the supplied journal"
    assert scratch._state.worktree == str(repo)
    assert not scratch._state.pending_sync
    assert old.path().read_bytes() == before
    assert (repo / "calc.py").read_bytes() == original
    assert (base / "base-only.txt").read_text() == "warm marker"

    def ack_edit(root):
        assert (root / "calc.py").read_bytes() == original
        assert not (root / "src").exists()
        queue_report(root)

    legacy.client.edit = ack_edit
    ack = legacy.backend("ack")
    assert (await _turn(ack, "acknowledge the recovered summary"))[-1].metadata["ok"]
    assert ack.session_id not in {old.ws_id, scratch.session_id}
    assert not (Path(ack._state.remote_dir) / hub.OUTBOX_NAME).exists()
    assert old.path().read_bytes() == before
    assert (repo / "calc.py").read_bytes() == original
    legacy.bridge.run.assert_not_awaited()
    legacy.attachments.assert_not_called()
    assert not legacy.ssh.removed

    ack.compact_recovery_phase = ""
    await ack.reconnect()
    assert ack.session_id == ack._resume
    legacy.client.edit = lambda _: None
    legacy.client.status = "rolled_back"
    assert not (await _turn(ack, "regular request that rolls back"))[-1].metadata["ok"]
    assert legacy.client.submissions()[-1]["threadId"] == ack._state.thread_id
    assert old.path().read_bytes() == before
    assert not legacy.ssh.removed

    resumed = legacy.backend(resume=ack.session_id)
    legacy.client.status = "completed"

    def regular_edit(root):
        assert old.path().read_bytes() == before
        assert not legacy.ssh.removed
        assert not (root / hub.OUTBOX_NAME).exists()
        (root / "calc.py").write_text("regular edit\n")

    legacy.client.edit = regular_edit
    assert (await _turn(resumed, "regular successful request"))[-1].metadata["ok"]
    assert resumed.session_id == ack.session_id
    assert hw.WorkspaceState.load(old.ws_id).remote_released
    assert hw.WorkspaceState.load(scratch.session_id).remote_released
    assert not hw.WorkspaceState.load(ack.session_id).archived
    assert _git(repo, "rev-parse", "HEAD") != head
    assert (repo / "calc.py").read_text() == "regular edit\n"
    legacy.bridge.run.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("phase, failure", [
    ("scratch", "failed"), ("ack", "failed"), ("ack", "launch"), ("ack", "write"),
])
async def test_failed_recovery_does_not_retry_and_original_can_resume(legacy, repo, phase, failure):
    initial = legacy.backend()
    assert (await _turn(initial, "work"))[-1].metadata["ok"]
    old = initial._state
    before = old.path().read_bytes()
    original = (repo / "calc.py").read_bytes()
    count = len(legacy.client.submissions())
    if failure == "failed":
        legacy.client.status = "failed"
    elif failure == "launch":
        legacy.client.launch_error = hub.HubError('project not found')
    else:
        legacy.client.edit = lambda root: (root / "calc.py").write_text("unsafe edit\n")

    attempt = legacy.backend(phase)
    assert not (await _turn(attempt, "recovery request"))[-1].metadata["ok"]
    assert len(legacy.client.submissions()) == count + 1
    assert old.path().read_bytes() == before
    assert not legacy.ssh.removed
    assert (repo / "calc.py").read_bytes() == original
    legacy.bridge.run.assert_not_awaited()
    blocked = legacy.backend(resume=attempt.session_id)
    with pytest.raises(hw.HubWorkspaceError, match="cannot be resumed"):
        await blocked.connect()
    assert blocked.can_reattach() is None

    legacy.client.status = "completed"
    legacy.client.launch_error = None
    legacy.client.edit = lambda _: None
    resumed = legacy.backend(resume=old.ws_id)
    assert (await _turn(resumed, "resume original after recovery failure"))[-1].metadata["ok"]
    assert legacy.client.submissions()[-1]["threadId"] == old.thread_id
    assert not hw.WorkspaceState.load(old.ws_id).archived


@pytest.mark.asyncio
async def test_recovery_keeps_scope_quota_and_secret_checks(legacy, monkeypatch):
    denied = legacy.backend("scratch", paths=[])
    result = await _turn(denied, "text")
    assert not result[-1].metadata["ok"] and "owned_dirs" in result[-1].content
    assert not legacy.client.calls

    async def exhausted(**_):
        return {"available": True, "providers": {
            "codex": {"accounts": 1, "usable": 0, "threshold_pct": 100},
        }}

    with monkeypatch.context() as patch:
        patch.setattr(hub_pool, "get_hub_pool", exhausted)
        result = await _turn(legacy.backend("ack"), "text")
        assert not result[-1].metadata["ok"]
        assert not legacy.client.calls

    monkeypatch.setenv("SYNTHETIC_RECOVERY_TOKEN", "synthetic-compact-value-1234")
    result = await _turn(legacy.backend("scratch"), "synthetic-compact-value-1234")
    assert not result[-1].metadata["ok"] and "refusing to send" in result[-1].content
    assert not legacy.client.submissions()
