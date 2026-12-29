"""Steer and Stop races, per-project ACP homes, and mux v1 error certainty.

A scripted peer stands in for the CLI behind the real ACP reader and writer (and the
real mux socket), so a test decides exactly when the agent starts, answers or settles.
"""
import asyncio
from contextlib import asynccontextmanager
import json
from pathlib import Path
import sqlite3
import sys
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from app import acp_mux, acp_mux_policy, antigravity_acp as acp, backend_antigravity as agy, db, native_requests
from app.events import InjectedMessage, MessageProvenance
from tests.test_acp_mux_v2_daemon_v1349 import connect, short_path

MODEL = "gemini-4-neon-medium"
HUB_MODEL = "hub-gemini-4-neon"
USER = MessageProvenance("user", ("owner",))
WAIT = 20  # Upper bound for something that must happen; never a measured latency.
THOUGHT = {"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": "working"}}
# Everything here can arrive before the agent has dispatched the prompt.
NOT_EXECUTION = (
    {"sessionUpdate": "user_message_chunk", "content": {"type": "text", "text": "echo"}},
    {"sessionUpdate": "available_commands_update", "availableCommands": []},
    {"sessionUpdate": "session_info_update", "title": "Title"},
    {"sessionUpdate": "usage_update", "used": 1, "size": 1000},
)


class Peer:
    """In-memory ACP child. Setup calls are answered; prompts are driven by the test."""

    pid = -987654321

    def __init__(self):
        self.returncode = None
        self.stdout = asyncio.StreamReader(limit=1024 * 1024)
        self.stderr = asyncio.StreamReader()
        self.stdin = self
        self.wire = []
        self.sessions = 0

    def feed(self, **frame):
        self.stdout.feed_data((json.dumps({"jsonrpc": "2.0", **frame}) + "\n").encode())

    def write(self, payload):
        frame = json.loads(payload)
        self.wire.append(frame)
        method, params = frame.get("method"), frame.get("params", {})
        if method in ("session/new", "session/resume"):
            self.sessions += 1
            self.feed(id=frame["id"], result={
                "sessionId": params.get("sessionId", f"native-{self.sessions}"),
                "models": {"currentModelId": MODEL, "availableModels": [{"modelId": MODEL}]},
            })
        elif "id" in frame and method not in (None, "session/prompt"):
            self.feed(id=frame["id"], result={})

    async def drain(self):
        pass

    async def wait(self):
        self.returncode = -15
        return self.returncode

    def sent(self, method):
        return [frame for frame in self.wire if frame.get("method") == method]

    def replies(self, rpc_id):
        return [frame["result"] for frame in self.wire if frame.get("id") == rpc_id and "result" in frame]

    async def expect(self, method, number):
        async with asyncio.timeout(WAIT):
            while len(self.sent(method)) < number:
                await asyncio.sleep(.005)
        return self.sent(method)[number - 1]

    def update(self, sid, update):
        self.feed(method="session/update", params={"sessionId": sid, "update": update})

    def settle(self, prompt, reason="end_turn"):
        self.feed(id=prompt["id"], result={"stopReason": reason})

    def ask(self, rpc_id, sid, *, question=False):
        self.feed(id=rpc_id, method="session/request_permission", params={
            "sessionId": sid,
            "toolCall": {"toolCallId": ("interaction_" if question else "tool-") + rpc_id, "title": "Allow?"},
            "options": [{"optionId": "yes", "kind": "allow_once", "name": "Yes"}],
        })


def adopt(home, peer, *, relay_spec=None):
    """Give the profile for `home` an already initialized transport."""
    owner = acp.get_profile(home, relay_spec=relay_spec)
    owner.process = peer
    owner.capabilities = {"sessionCapabilities": {"resume": {}}}
    owner._native_mcp_catalog = False
    owner._reader = asyncio.create_task(owner._read())
    return owner


@pytest_asyncio.fixture
async def offline(tmp_path, monkeypatch):
    from app import models, provider_safety

    monkeypatch.setattr(db, "DB_PATH", tmp_path / "orchestra.db")
    db.init_db()
    home = tmp_path / "profile"
    home.mkdir(mode=0o700)
    monkeypatch.setattr(agy, "ANTIGRAVITY_AUTH_HOME", home)
    monkeypatch.setattr(provider_safety, "verify_provider_egress", AsyncMock())
    monkeypatch.setattr(provider_safety, "record_provider_activity", lambda _: None)
    monkeypatch.setattr(models, "is_provider_disabled", lambda _: False)
    monkeypatch.setattr(acp.os, "killpg", lambda *_: None)
    monkeypatch.setattr(acp.AcpProfile, "_check_settings", lambda _: None)
    for name, value in (("_native_boundary", lambda: None), ("_egress", AsyncMock()),
                        ("_check_quota", AsyncMock()), ("record_provider_activity", lambda _: None)):
        monkeypatch.setattr(acp_mux, name, value)
    monkeypatch.setenv("ORCHESTRA_ACP_STEER_CANCEL_TIMEOUT_S", "0.05")
    monkeypatch.setenv("ORCHESTRA_ACP_TOOL_BATCH_SETTLE_MS", "10")
    monkeypatch.setenv("ANTIGRAVITY_MAX_CONCURRENT_TURNS", "4")
    yield SimpleNamespace(home=home, tmp=tmp_path)
    await acp.shutdown_profiles()


@asynccontextmanager
async def transport(offline, monkeypatch, kind):
    """One backend and its peer, in process or behind the external mux."""
    peer = Peer()
    monkeypatch.setenv("ORCHESTRA_EXTERNAL_ACP_MUX", "1" if kind == "mux" else "0")
    with short_path(offline.tmp) as root:
        home = root / offline.home.name if kind == "mux" else offline.home
        owner = adopt(home, peer)
        mux = acp_mux.AcpMux(home, peer_auth=lambda *_: "orchestra")
        backends = []

        def backend(app_id="app"):
            item = agy.AntigravityBackend(SimpleNamespace(
                model="antigravity/" + MODEL, cwd=str(offline.tmp), system_prompt="",
                mcp_servers={"orchestra": {"command": sys.executable, "args": ["-m", "app.mcp_stdio"]}}
                if kind == "mux" else {},
                context_limit=1000, resume_session_id=None, profile="",
            ))
            item.home, item.app_session_id = home, app_id
            backends.append(item)
            return item

        if kind == "mux":
            await mux.start()
        try:
            yield SimpleNamespace(peer=peer, owner=owner, backend=backend, mux=mux, home=home)
        finally:
            for item in backends:
                await item.disconnect()
            await mux.close()


async def submit(backend, text):
    await backend.send(InjectedMessage(text, USER, f"event-{text}"))
    return backend._submission


async def started(rig, backend, text="first"):
    """Submit a prompt and let the agent begin it."""
    count = len(rig.peer.sent("session/prompt")) + 1
    await submit(backend, text)
    prompt = await rig.peer.expect("session/prompt", count)
    await backend.wait_for_submission()
    rig.peer.update(prompt["params"]["sessionId"], THOUGHT)
    return prompt, prompt["params"]["sessionId"]


async def finish(backend):
    events = [event async for event in backend.events()]
    await asyncio.gather(backend._task, return_exceptions=True)
    ends = [event for event in events if event.type == "turn_end"]
    assert len(ends) == 1
    return ends[0].metadata, [event for event in events if event.type == "error"]


def prompt_text(prompt):
    return prompt["params"]["prompt"][-1]["text"]


BOTH = pytest.mark.parametrize("kind", ["direct", "mux"])


# ── Soft steer ──────────────────────────────────────────────────────────────


@BOTH
@pytest.mark.asyncio
async def test_steer_before_dispatch_waits_without_cancel_or_crash(offline, monkeypatch, kind):
    async with transport(offline, monkeypatch, kind) as rig:
        backend = rig.backend()
        await submit(backend, "first")
        first = await rig.peer.expect("session/prompt", 1)
        await backend.wait_for_submission()
        steer = await submit(backend, "second")
        for update in NOT_EXECUTION:
            rig.peer.update(first["params"]["sessionId"], update)
        await asyncio.sleep(.3)  # Well past the soft-cancel budget.

        assert not rig.peer.sent("session/cancel")
        assert not backend._task.done() and not steer.done()
        rig.peer.settle(first)
        second = await rig.peer.expect("session/prompt", 2)
        assert prompt_text(second) == "second"
        assert second["params"]["sessionId"] == first["params"]["sessionId"]
        rig.peer.settle(second)
        end, errors = await finish(backend)
        assert end["ok"] and not errors
        assert not rig.owner.uncertain_sessions


@BOTH
@pytest.mark.asyncio
async def test_unanswered_soft_cancel_keeps_the_turn_and_delivers_after_it(offline, monkeypatch, kind):
    async with transport(offline, monkeypatch, kind) as rig:
        backend = rig.backend()
        first, sid = await started(rig, backend)
        steer = await submit(backend, "second")
        await rig.peer.expect("session/cancel", 1)
        await asyncio.sleep(.3)

        assert not backend._task.done() and not steer.done()
        assert sid not in rig.owner.uncertain_sessions
        assert kind == "direct" or backend._mux.connected
        rig.peer.update(sid, {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "done"}})
        rig.peer.settle(first)
        second = await rig.peer.expect("session/prompt", 2)
        assert prompt_text(second) == "second" and second["params"]["sessionId"] == sid
        rig.peer.settle(second)
        end, errors = await finish(backend)
        assert end["ok"] and not errors and end["assistant_text"] == "done"
        # The cancel has no step fence, so repeating it could hit the follow-up.
        assert len(rig.peer.sent("session/cancel")) == 1


@BOTH
@pytest.mark.asyncio
async def test_permissions_keep_working_while_a_soft_cancel_is_pending(offline, monkeypatch, kind):
    monkeypatch.setenv("ORCHESTRA_ACP_STOP_TIMEOUT_S", "0.4")  # The peer never settles here.
    async with transport(offline, monkeypatch, kind) as rig:
        backend = rig.backend()
        first, sid = await started(rig, backend)
        # An open question must not be withdrawn, and a new request must be answered.
        rig.peer.ask("question", sid, question=True)
        async with asyncio.timeout(WAIT):
            while not native_requests.pending_for("app"):
                await asyncio.sleep(.01)
        question, = native_requests.pending_for("app")
        await submit(backend, "second")
        await rig.peer.expect("session/cancel", 1)
        rig.peer.ask("later", sid)
        async with asyncio.timeout(WAIT):
            while not rig.peer.replies("later"):
                await asyncio.sleep(.01)
        assert rig.peer.replies("later") == [{"outcome": {"outcome": "selected", "optionId": "yes"}}]
        await asyncio.sleep(.1)
        assert not rig.peer.replies("question")
        assert native_requests.get(question["id"])["state"] == "pending"
        await backend.interrupt()


@pytest.mark.asyncio
async def test_follow_up_consumed_by_a_late_cancel_is_reported_not_replayed(offline, monkeypatch):
    async with transport(offline, monkeypatch, "direct") as rig:
        backend = rig.backend()
        first, sid = await started(rig, backend)
        await submit(backend, "second")
        await rig.peer.expect("session/cancel", 1)
        rig.peer.settle(first)
        second = await rig.peer.expect("session/prompt", 2)
        rig.peer.settle(second, "cancelled")  # The old cancel reached the new prompt.
        end, errors = await finish(backend)
        assert not end["ok"]
        assert [event.metadata.get("steer_undelivered") for event in errors] == [True]
        assert len(rig.peer.sent("session/prompt")) == 2


# ── Stop ────────────────────────────────────────────────────────────────────


@BOTH
@pytest.mark.asyncio
async def test_stop_before_start_is_repeated_on_first_activity(offline, monkeypatch, kind):
    async with transport(offline, monkeypatch, kind) as rig:
        sibling, backend = rig.backend("sibling"), rig.backend()
        busy, _ = await started(rig, sibling, "busy")
        await submit(backend, "first")
        prompt = await rig.peer.expect("session/prompt", 2)
        sid = prompt["params"]["sessionId"]
        await backend.wait_for_submission()

        stop = asyncio.create_task(backend.interrupt())
        await rig.peer.expect("session/cancel", 1)  # Ignored: the prompt has not begun.
        await asyncio.sleep(.05)
        assert not stop.done()
        rig.peer.update(sid, THOUGHT)
        repeated = await rig.peer.expect("session/cancel", 2)
        assert repeated["params"] == {"sessionId": sid}
        rig.peer.settle(prompt, "cancelled")
        assert await stop
        end, errors = await finish(backend)
        assert end["stop_reason"] == "interrupt" and not errors
        assert sid not in rig.owner.uncertain_sessions
        assert not sibling._task.done()
        rig.peer.settle(busy)
        assert (await finish(sibling))[0]["ok"]


@BOTH
@pytest.mark.asyncio
async def test_stop_after_unanswered_soft_cancel_still_cancels(offline, monkeypatch, kind):
    async with transport(offline, monkeypatch, kind) as rig:
        backend = rig.backend()
        first, _ = await started(rig, backend)
        await submit(backend, "second")
        await rig.peer.expect("session/cancel", 1)
        await asyncio.sleep(.2)
        stop = asyncio.create_task(backend.interrupt())
        await rig.peer.expect("session/cancel", 2)
        rig.peer.settle(first, "cancelled")
        assert await stop
        end, errors = await finish(backend)
        assert end["stop_reason"] == "interrupt" and not errors
        assert len(rig.peer.sent("session/prompt")) == 1


@BOTH
@pytest.mark.asyncio
async def test_unconfirmed_stop_on_a_shared_child_is_reported_and_stays_latched(offline, monkeypatch, kind):
    monkeypatch.setenv("ORCHESTRA_ACP_STOP_TIMEOUT_S", "0.4")
    async with transport(offline, monkeypatch, kind) as rig:
        sibling, backend = rig.backend("sibling"), rig.backend()
        busy, _ = await started(rig, sibling, "busy")
        await submit(backend, "first")
        prompt = await rig.peer.expect("session/prompt", 2)
        sid = prompt["params"]["sessionId"]
        await backend.wait_for_submission()
        assert await asyncio.wait_for(backend.interrupt(), WAIT)
        _, errors = await finish(backend)
        assert [event.metadata.get("stop_unconfirmed") for event in errors] == [True]
        async with asyncio.timeout(WAIT):
            while sid not in rig.owner.uncertain_sessions:
                await asyncio.sleep(.01)
        # The child and the other project's turn survive.
        assert not rig.owner.failure and not sibling._task.done()
        # A stopped prompt that starts late is still told to stop.
        rig.peer.update(sid, THOUGHT)
        await rig.peer.expect("session/cancel", 2)
        rig.peer.settle(busy)
        assert (await finish(sibling))[0]["ok"]


@pytest.mark.asyncio
async def test_unconfirmed_stop_terminates_a_single_project_child(offline, monkeypatch):
    monkeypatch.setenv("ORCHESTRA_ACP_STOP_TIMEOUT_S", "0.4")
    async with transport(offline, monkeypatch, "direct") as rig:
        rig.owner.isolated_project = True
        backend = rig.backend()
        await started(rig, backend)
        assert await asyncio.wait_for(backend.interrupt(), WAIT)
        end, errors = await finish(backend)
        assert end["stop_reason"] == "interrupt" and not errors
        assert rig.peer.returncode is not None and rig.owner.failure


# ── Reattach ────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("open_tool", [False, True])
async def test_steer_after_reattach_uses_activity_seen_before_it(offline, monkeypatch, open_tool):
    async with transport(offline, monkeypatch, "mux") as rig:
        before = rig.backend()
        first, sid = await started(rig, before)
        if open_tool:
            rig.peer.update(sid, {"sessionUpdate": "tool_call", "toolCallId": "t1",
                                  "name": "run_command", "status": "in_progress"})
        run = acp_mux._runs[(acp_mux._home_key(rig.home), "app")]
        async with asyncio.timeout(WAIT):
            while before._last_seen_seq < 1 + open_tool or run.seq < 1 + open_tool:
                await asyncio.sleep(.01)
        attachment = {"session_id": "app", "turn_ref": run.step_id, "payload": {
            "step_id": run.step_id, "app_session_id": "app", "mux_home": str(rig.home), "after_seq": run.seq,
        }}
        assert await before.detach()

        # The new process has the cursor, so no earlier frame is replayed to it.
        after = rig.backend()
        assert (await after.reattach(attachment))["reattached"]
        await submit(after, "second")
        if open_tool:
            assert after.active_tool_summary == "tool"
            await asyncio.sleep(.1)
            assert not rig.peer.sent("session/cancel")
            rig.peer.update(sid, {"sessionUpdate": "tool_call_update", "toolCallId": "t1", "status": "completed"})
        await rig.peer.expect("session/cancel", 1)
        rig.peer.settle(first, "cancelled")
        second = await rig.peer.expect("session/prompt", 2)
        assert prompt_text(second) == "second"
        rig.peer.settle(second)
        end, errors = await finish(after)
        assert end["ok"] and not errors


# ── Pre-write deadline ──────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("stuck", ["checkpoint", "claim"])
async def test_checkpoint_and_claim_share_one_deadline(offline, monkeypatch, stuck):
    monkeypatch.setattr(agy, "ATTACHMENT_SUBMIT_TIMEOUT_S", 1, raising=False)
    async with transport(offline, monkeypatch, "mux") as rig:
        backend, log = rig.backend(), []

        def hook(action, **kwargs):
            log.append(kwargs["phase"])
            receipt = asyncio.get_running_loop().create_future()

            def commit():
                log.append("committed")
                receipt.set_result(None)

            if kwargs["phase"] != "submitting" or stuck != "checkpoint":
                asyncio.get_running_loop().call_soon(commit)
            return receipt

        async def claim():
            log.append("claim")
            await asyncio.Event().wait()

        backend.set_attachment_hook(hook)
        await backend.send(InjectedMessage("first", USER, "event"), before_submit=claim)
        async with asyncio.timeout(WAIT):
            end, errors = await finish(backend)
        assert not end["ok"] and len(errors) == 1
        assert not rig.peer.sent("session/prompt")
        # The claim runs only behind the committed checkpoint. A refused write clears it.
        expected = ["submitting", "cleared"] if stuck == "checkpoint" else [
            "submitting", "committed", "claim", "cleared"]
        assert log[:len(expected)] == expected


# ── Homes ───────────────────────────────────────────────────────────────────


@pytest.fixture
def relay(offline, monkeypatch):
    """A Hub relay layout with one enrolled project and one shared project."""
    root = offline.tmp / "relay"
    base = root / "antigravity-home"
    base.mkdir(parents=True, mode=0o700)
    projects = {name: offline.tmp / name for name in ("enrolled", "shared")}
    for path in projects.values():
        path.mkdir()
    monkeypatch.setenv("T3_VPS_ROOT", str(root))
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "antigravity")
    monkeypatch.delenv("ORCHESTRA_ACP_ISOLATED_PROJECTS", raising=False)
    from app.hub_relay import relay_cli_spec

    return SimpleNamespace(base=base, spec=relay_cli_spec("antigravity"), **projects)


def hub_row(scope, **fields):
    return {"id": "hub-app", "model": HUB_MODEL, "profile": "", "scope": str(scope), "session_id": None, **fields}


@pytest.mark.asyncio
async def test_project_home_is_opt_in_and_follows_the_binding(relay, offline, monkeypatch):
    resolve = acp_mux_policy.mux_home_for_session
    assert resolve(hub_row(relay.enrolled)) == resolve(hub_row(relay.shared)) == relay.base
    # Bound before enrollment, and before homes were recorded.
    native_requests.bind_session(acp.get_profile(relay.base, relay_spec=relay.spec), "old", "hub-app")
    with db._conn() as c:
        c.execute("DELETE FROM acp_profile_homes")

    monkeypatch.setenv("ORCHESTRA_ACP_ISOLATED_PROJECTS", str(relay.enrolled))
    home = resolve(hub_row(relay.enrolled))
    assert home != relay.base and home.parent.parent == relay.base.parent
    assert resolve(hub_row(relay.shared)) == relay.base
    assert resolve(hub_row(relay.shared), project=str(relay.enrolled)) == home
    assert resolve(SimpleNamespace(model=HUB_MODEL, profile="", scope=str(relay.enrolled),
                                   resume_session_id=None)) == home
    personal = {"model": "antigravity/" + MODEL, "profile": "", "scope": str(relay.enrolled)}
    assert resolve(personal) == offline.home.resolve()
    # Changing enrollment never moves an existing conversation to another home.
    assert resolve(hub_row(relay.enrolled, session_id="old")) == relay.base
    owner = acp.get_profile(home, relay_spec=relay.spec)
    assert owner.isolated_project
    assert not acp.get_profile(relay.base, relay_spec=relay.spec).isolated_project
    native_requests.bind_session(owner, "new", "hub-app")
    monkeypatch.delenv("ORCHESTRA_ACP_ISOLATED_PROJECTS")
    assert resolve(hub_row(relay.enrolled, session_id="new")) == home


@pytest.mark.asyncio
async def test_project_home_reaches_archive_and_retention(relay, offline, monkeypatch):
    from app.manager import SessionManager
    from scripts import vps_retention

    monkeypatch.setenv("ORCHESTRA_ACP_ISOLATED_PROJECTS", str(relay.enrolled))
    home = acp_mux_policy.mux_home_for_session(hub_row(relay.enrolled))
    home.mkdir(parents=True, mode=0o700)
    owner = acp.get_profile(home, relay_spec=relay.spec)
    native_requests.bind_session(owner, "native", "hub-app")
    released = AsyncMock()
    monkeypatch.setattr(owner, "release_session", released)
    # Both cleanup paths must also work once the project is no longer enrolled.
    monkeypatch.delenv("ORCHESTRA_ACP_ISOLATED_PROJECTS")

    db.save_session({
        **hub_row(relay.enrolled, session_id="native"), "name": "hub-worker", "cwd": str(relay.enrolled),
        "system_prompt": "", "backend_type": "antigravity", "status": "idle", "cost_usd": 0.0,
        "worktree_path": None, "branch": "", "is_orchestrator": False, "role": "worker", "color": "",
        "created_at": "2026-12-29T00:00:00+00:00", "finished_at": None,
    })
    await SessionManager().remove("hub-app")
    released.assert_awaited_once_with("native")

    homes = vps_retention._discover_acp_homes(db.DB_PATH)
    assert home in homes and relay.base not in homes
    assert vps_retention.PROJECT_HOMES_DIRNAME == acp_mux_policy.PROJECT_HOMES_DIRNAME


@pytest.mark.asyncio
async def test_project_homes_share_provider_capacity_and_pacing(relay, monkeypatch):
    monkeypatch.setenv("ANTIGRAVITY_MAX_CONCURRENT_TURNS", "2")
    monkeypatch.setenv("ANTIGRAVITY_PROMPT_START_INTERVAL", "0.15")
    monkeypatch.setenv("ORCHESTRA_ACP_ISOLATED_PROJECTS", f"{relay.enrolled},{relay.shared}")
    homes = [acp_mux_policy.mux_home_for_session(hub_row(path)) for path in (relay.enrolled, relay.shared)]
    assert len({*homes, relay.base}) == 3
    peers = [Peer(), Peer()]
    owners = [adopt(home, peer, relay_spec=relay.spec) for home, peer in zip(homes, peers)]
    other = acp.get_profile(relay.base.parent / "personal")
    assert owners[0].turn_semaphore is owners[1].turn_semaphore is not other.turn_semaphore

    turns = [SimpleNamespace(app_session_id=f"app-{i}", session_id=f"sid-{i}") for i in range(3)]
    async with owners[0].turn_slot(turns[0]), owners[1].turn_slot(turns[1]):
        waiting = asyncio.create_task(owners[1].turn_slot(turns[2]).__aenter__())
        await asyncio.sleep(.03)
        assert not waiting.done()  # The third turn is over the account's limit.
        waiting.cancel()
        await asyncio.gather(waiting, return_exceptions=True)

    stamps, prompts = [], []
    for index, owner in enumerate(owners):
        owner.listeners[f"sid-{index}"] = lambda _: None
        prompts.append(asyncio.create_task(owner.request(
            "session/prompt", {"sessionId": f"sid-{index}", "prompt": []},
            on_written=lambda: stamps.append(time.monotonic()),
        )))
    for peer in peers:
        peer.settle(await peer.expect("session/prompt", 1))
    await asyncio.gather(*prompts)
    assert abs(stamps[1] - stamps[0]) >= .14


@pytest.mark.asyncio
async def test_isolated_home_refuses_a_binary_without_gemini_dir(relay, monkeypatch):
    monkeypatch.setenv("ORCHESTRA_ACP_ISOLATED_PROJECTS", str(relay.enrolled))
    spawn = AsyncMock(side_effect=AssertionError("must not launch"))
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    owner = acp.get_profile(acp_mux_policy.mux_home_for_session(hub_row(relay.enrolled)), relay_spec=relay.spec)
    with pytest.raises(acp.AcpError, match="--gemini-dir"):
        await owner.start(executable=str(relay.base.parent / "agy_acp_server.par"))
    spawn.assert_not_awaited()


# ── Credentials ─────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_credential_lookup_does_not_wait_for_a_writer(offline):
    owner = acp.get_profile(offline.home)
    native_requests.bind_session(owner, "native", "app")
    token = native_requests.acp_mcp_credential(owner, "native", "app").token
    writer = sqlite3.connect(db.DB_PATH, isolation_level=None)
    try:
        writer.execute("BEGIN IMMEDIATE")
        # Best of several: a preempted process is slow once, a lock wait is slow every time.
        elapsed = []
        for _ in range(10):
            began = time.perf_counter()
            existing = native_requests.acp_mcp_credential(owner, "native", "app")
            replacement = native_requests.acp_mcp_credential(owner, None, "app")
            elapsed.append(time.perf_counter() - began)
        assert min(elapsed) < .1, elapsed
    finally:
        writer.rollback()
        writer.close()
    assert existing.token == token and replacement.replacement
    with pytest.raises(ValueError, match="foreign"):
        native_requests.acp_mcp_credential(owner, "native", "someone-else")


def test_binding_rows_stay_writable_by_a_mux_from_another_release(offline):
    owner = SimpleNamespace(home=offline.home, epoch=native_requests.profile_epoch(offline.home))
    native_requests.bind_session(owner, "native", "app")
    with db._conn() as c:
        # The statement deployed daemons use against this same database.
        c.execute("INSERT OR IGNORE INTO acp_session_bindings VALUES (?,?,?,?)", ("key", "other", "app", "epoch"))
    assert native_requests.bound_session_home("native", "app") == offline.home.resolve()


# ── Mux protocol ────────────────────────────────────────────────────────────

REFUSED = "ACP request refused; check provider and session state"


@pytest.mark.asyncio
async def test_v1_errors_state_whether_anything_was_submitted(offline, monkeypatch):
    with short_path(offline.tmp) as root:
        home = root / offline.home.name
        peer = Peer()
        owner = adopt(home, peer)
        mux = acp_mux.AcpMux(home, peer_auth=lambda *_: "kesha")
        await mux.start()
        opening = {"origin": "telegram", "cwd": str(offline.tmp), "token": "a" * 64}
        prompt = {"sessionId": None, "origin": "telegram", "model": MODEL,
                  "blocks": [{"type": "text", "text": "hello"}]}

        def outcome(reply):
            return reply["code"], reply["submission"]

        try:
            async with connect(mux) as client, connect(mux) as late:
                assert "result" in await client.call("session/open", **opening)
                invalid = await client.call("session/prompt", **{**prompt, "blocks": []}, turnId="1" * 32)
                assert isinstance(invalid["error"], str) and outcome(invalid) == ("invalid_prompt", "none")

                monkeypatch.setattr(owner, "start", AsyncMock(side_effect=acp.AcpError("no child")))
                failed = await client.call("session/prompt", **prompt, turnId="2" * 32)
                assert failed["error"] == "ACP turn refused or interrupted; no prompt replay"
                assert outcome(failed) == ("startup_failed", "none")

                mux.begin_drain()
                for reply in (
                    await client.call("session/prompt", **prompt, turnId="3" * 32),
                    await late.call("session/open", **opening),
                ):
                    assert reply["error"] == REFUSED and outcome(reply) == ("draining", "none")
                assert not peer.sent("session/prompt")
        finally:
            await mux.close()


@pytest.mark.asyncio
async def test_v1_reports_a_written_prompt(offline):
    with short_path(offline.tmp) as root:
        home = root / offline.home.name
        peer = Peer()
        adopt(home, peer)
        mux = acp_mux.AcpMux(home, peer_auth=lambda *_: "kesha")
        await mux.start()
        try:
            async with connect(mux) as client:
                await client.call("session/open", origin="telegram", cwd=str(offline.tmp), token="a" * 64)
                rpc = await client.send("session/prompt", sessionId=None, origin="telegram", model=MODEL,
                                        turnId="1" * 32, blocks=[{"type": "text", "text": "hello"}])
                native = await peer.expect("session/prompt", 1)
                peer.feed(id=native["id"], error={"code": -32603, "message": "failed"})
                while (reply := await client.read()).get("id") != rpc:
                    pass
                assert reply["submission"] == "written" and isinstance(reply["error"], str)
        finally:
            await mux.close()


@pytest.mark.asyncio
async def test_draining_and_lost_connections_are_distinct_and_release_the_lease(offline, monkeypatch):
    from app.acp_mux_client import AcpMuxClient, MuxConnectionLost, MuxRefused

    async with transport(offline, monkeypatch, "mux") as rig:
        backend = rig.backend()
        first, _ = await started(rig, backend)
        rig.peer.settle(first)
        assert (await finish(backend))[0]["ok"]
        assert backend._mux_lease is not None

        # The mux goes away between turns: nothing is written and the lease is dropped.
        lost = MuxConnectionLost("ACP mux connection lost; outcome may be unknown")
        monkeypatch.setattr(backend._mux, "_rpc", AsyncMock(side_effect=lost))
        await submit(backend, "second")
        end, _ = await finish(backend)
        assert not end["ok"] and backend._mux_lease is None
        assert len(rig.peer.sent("session/prompt")) == 1

        rig.mux.begin_drain()
        client = AcpMuxClient(rig.home)
        await client.connect()
        try:
            with pytest.raises(MuxRefused) as refused:
                await client.prepare_session(app_session_id="other", cwd=rig.home, model=MODEL)
            assert (refused.value.code, refused.value.submission) == ("draining", "none")
        finally:
            await client.disconnect()
        with pytest.raises(MuxConnectionLost):
            await client.profile_status()
