"""PR-2B tests: agy-acp-mux v2.1 StepRun, detach grace, session/attach, run-level grant, and DB hygiene."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import sqlite3
import sys
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from app import acp_mux, antigravity_acp, db, native_requests
from app.acp_mux_client import AcpMuxClient, MuxRefused, MuxTurnEnd, MuxUpdate
from tests.test_acp_mux_v2_daemon_v1349 import (
    MODEL,
    UPDATES,
    connect,
    listener,
    vendor,  # noqa: F401
)

BLOCKS = [{"type": "text", "text": "hello"}]


def _orch_mcp_server(app_sid: str) -> list[dict]:
    return [{
        "name": "orchestra",
        "command": sys.executable,
        "args": ["-m", "app.mcp_stdio"],
        "env": {"ORCHESTRA_SESSION_ID": app_sid},
    }]


@asynccontextmanager
async def mux_client(home: Path, *, detach_grace_s: float = 0.0, client_generation: str | None = None):
    client = AcpMuxClient(home)
    await client.connect(detach_grace_s=detach_grace_s, client_generation=client_generation)
    try:
        yield client
    finally:
        await client.disconnect()


@pytest.mark.asyncio
async def test_v21_hello_negotiation_and_grace_clamping(vendor):
    _, home = vendor
    async with listener(home, "orchestra") as mux:
        # Default v2.0 client: omits minor/features/detachGraceS -> exact v2.0 response.
        async with mux_client(home) as v20:
            assert v20.minor == 0
            assert v20.detach_grace_s == 0.0
            assert v20.features == acp_mux.V2_FEATURES
            assert "detach" not in v20.features

        # v2.1 client with detach_grace_s=120.
        async with mux_client(home, detach_grace_s=120.0, client_generation="gen-a") as v21:
            assert v21.minor == 1
            assert v21.detach_grace_s == 120.0
            for feat in ("detach", "attach", "listActive", "stepAck"):
                assert feat in v21.features
            assert v21.detach_config["graceS"] == 120.0
            assert v21.detach_config["terminalRetainS"] == 86400
            assert v21.detach_config["logRetainS"] == 600
            assert v21.detach_config["runSoftBytes"] == 4 * 1024 * 1024
            assert v21.detach_config["runHardBytes"] == 16 * 1024 * 1024
            assert v21.detach_config["globalBytes"] == 128 * 1024 * 1024

        # Server clamps requested detachGraceS to [0.0, 300.0].
        async with mux_client(home, detach_grace_s=999.0) as clamped_hi:
            assert clamped_hi.detach_grace_s == 300.0

        async with connect(mux) as raw:
            reply = await raw.call(
                "mux/hello",
                versions=[2],
                minor=1,
                features=["detach"],
                detachGraceS=-10,
            )
            assert reply["result"]["detach"]["graceS"] == 0.0


@pytest.mark.asyncio
async def test_chaos2_detach_at_seq20_parked_permission_attach_replay_and_ack(vendor, monkeypatch):
    """Chaos 2: detach at seq=20, zero cancel during grace, grant stays active, attach(afterSeq=20) replays 21..N + perm."""
    fake, home = vendor
    option = {"optionId": "once", "kind": "allow_once", "name": "Allow once"}
    monkeypatch.setattr(
        native_requests,
        "validate_payload",
        lambda payload: {"kind": "permission", "options": payload["options"]},
    )

    async with listener(home, "orchestra"), mux_client(home) as checker:
        client1 = AcpMuxClient(home)
        await client1.connect(detach_grace_s=120.0, client_generation="web-1")
        try:
            lease = await client1.prepare_session(
                app_session_id="chaos2",
                cwd=home,
                model=MODEL,
                mcp_servers=_orch_mcp_server("chaos2"),
            )
            assert lease["detachEligible"] is True
            assert lease["allowLegacyProof"] is False
            sid, token = lease["sessionId"], lease["mcpGrantToken"]
            owner = acp_mux.cached_profile(home)

            submitted = asyncio.Event()
            seen_before_detach: list[MuxUpdate] = []
            reached_20 = asyncio.Event()

            async def consume_client1():
                async for ev in client1.prompt_turn(
                    session_id=sid,
                    logical_turn_id="logical-c2",
                    step_id="step-c2",
                    blocks=BLOCKS,
                    model=MODEL,
                    on_submitted=submitted.set,
                    include_seq=True,
                ):
                    if isinstance(ev, MuxUpdate):
                        seen_before_detach.append(ev)
                        if ev.seq >= 20:
                            reached_20.set()

            c1_task = asyncio.create_task(consume_client1())
            await asyncio.wait_for(submitted.wait(), 3)

            # Vendor fixture already emitted 4 initial UPDATES (seq 1..4). Emit seq 5..20.
            for idx in range(5, 21):
                owner.listeners[sid]({
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": f"chunk-{idx}"},
                })
            await asyncio.wait_for(reached_20.wait(), 3)
            assert client1.last_seq == 20
            assert [u.seq for u in seen_before_detach] == list(range(1, 21))

            # Simulate hard client death (SIGKILL/EOF) mid-turn at seq=20.
            await client1.disconnect()
            await asyncio.gather(c1_task, return_exceptions=True)

            # Wait briefly to let mux process EOF into detach state.
            for _ in range(50):
                active = await checker.list_active()
                if active["runs"] and active["runs"][0]["state"] == "detached":
                    break
                await asyncio.sleep(0.02)
            assert active["instanceId"] == acp_mux._INSTANCE_ID
            assert len(active["runs"]) == 1
            run_info = active["runs"][0]
            assert run_info["appSessionId"] == "chaos2"
            assert run_info["sessionId"] == sid
            assert run_info["stepId"] == "step-c2"
            assert run_info["state"] == "detached"
            assert run_info["lastSeq"] == 20
            assert run_info["hasGap"] is False
            assert run_info["graceRemainingS"] > 0

            # NO session/cancel during grace, and run-level MCP grant stays True!
            assert fake.cancelled.empty()
            assert await checker.check_mcp_grant("chaos2", token) is True
            assert await checker.check_mcp_grant("chaos2", "wrong") is False
            assert await checker.check_mcp_grant("chaos2", "", proof_verified=True) is False

            # Emit events 21..30 AND trigger native permission while detached.
            for idx in range(21, 31):
                owner.listeners[sid]({
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": f"chunk-{idx}"},
                })
            perm_task = asyncio.create_task(
                owner._permission(42, {"sessionId": sid, "options": [option]})
            )
            await asyncio.sleep(0.05)
            assert not perm_task.done()

            active2 = await checker.list_active()
            assert active2["runs"][0]["lastSeq"] == 30
            assert len(active2["runs"][0]["pendingPermissions"]) == 1
            parked_perm = active2["runs"][0]["pendingPermissions"][0]
            assert parked_perm["requestKey"] == "step-c2:42"
            orig_deadline = parked_perm["deadline"]

            # Reconnect with client2 and attach(afterSeq=20).
            async with mux_client(home, detach_grace_s=120.0, client_generation="web-2") as client2:
                attached_meta = {}
                attached_ev = asyncio.Event()
                perm_seen = {}

                def on_attached(params):
                    attached_meta.update(params)
                    attached_ev.set()

                async def on_permission(params):
                    perm_seen.update(params)
                    return "once"

                replayed_and_live: list[MuxUpdate | MuxTurnEnd] = []

                async def consume_client2():
                    async for ev in client2.attach_session(
                        app_session_id="chaos2",
                        session_id=sid,
                        step_id="step-c2",
                        after_seq=20,
                        on_attached=on_attached,
                        on_permission=on_permission,
                    ):
                        replayed_and_live.append(ev)

                c2_task = asyncio.create_task(consume_client2())
                await asyncio.wait_for(attached_ev.wait(), 3)
                assert attached_meta["gap"] is False
                assert attached_meta["state"] == "attached"
                assert attached_meta["mcpGrantToken"] == token  # Never rotated!

                # Parked permission re-issued with same requestKey & original deadline, then resolved!
                await asyncio.wait_for(perm_task, 3)
                assert perm_seen["requestKey"] == "step-c2:42"
                assert perm_seen["deadline"] == pytest.approx(orig_deadline, abs=0.001)
                reply = await asyncio.wait_for(fake.replies.get(), 3)
                assert reply["result"]["outcome"] == {"outcome": "selected", "optionId": "once"}

                # Emit live events 31..35 and complete the turn.
                for idx in range(31, 36):
                    owner.listeners[sid]({
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": f"chunk-{idx}"},
                    })
                fake.finish(sid)
                await asyncio.wait_for(c2_task, 3)

                updates_c2 = [e for e in replayed_and_live if isinstance(e, MuxUpdate)]
                end_ev = replayed_and_live[-1]
                assert isinstance(end_ev, MuxTurnEnd)
                assert [u.seq for u in updates_c2] == list(range(21, 36))
                assert all(u.replayed for u in updates_c2[:10])
                assert all(not u.replayed for u in updates_c2[10:])
                assert end_ev.result["stopReason"] == "end_turn"
                assert end_ev.result["lastSeq"] == 35
                assert end_ev.result["gap"] is False
                assert end_ev.result["usage"]["output_tokens"] == 2
                assert await checker.check_mcp_grant("chaos2", token) is False
                assert fake.cancelled.empty()

                # Ack releases run from _runs.
                ack_res = await client2.ack_step("chaos2", "step-c2", through_seq=35)
                assert ack_res == {"acked": True, "released": True}
                assert (await checker.list_active())["runs"] == []
                assert acp_mux._runs == {}
        finally:
            await client1.disconnect()


@pytest.mark.asyncio
async def test_turn_completes_during_detach_window_then_attach_and_ack(vendor, monkeypatch):
    fake, home = vendor
    async with listener(home, "orchestra"), mux_client(home) as checker:
        client1 = AcpMuxClient(home)
        await client1.connect(detach_grace_s=120.0)
        lease = await client1.prepare_session(
            app_session_id="term-detach",
            cwd=home,
            model=MODEL,
            mcp_servers=_orch_mcp_server("term-detach"),
        )
        sid, token = lease["sessionId"], lease["mcpGrantToken"]
        owner = acp_mux.cached_profile(home)
        submitted = asyncio.Event()

        async def consume1():
            async for _ in client1.prompt_turn(
                session_id=sid,
                logical_turn_id="logical-td",
                step_id="step-td",
                blocks=BLOCKS,
                model=MODEL,
                on_submitted=submitted.set,
                include_seq=True,
            ):
                pass

        c1_task = asyncio.create_task(consume1())
        await asyncio.wait_for(submitted.wait(), 3)
        await asyncio.sleep(0.05)
        assert client1.last_seq == 4

        await client1.disconnect()
        await asyncio.gather(c1_task, return_exceptions=True)

        # Wait for detach, emit 2 more updates, then finish turn while detached!
        for _ in range(50):
            runs = (await checker.list_active())["runs"]
            if runs and runs[0]["state"] == "detached":
                break
            await asyncio.sleep(0.02)

        owner.listeners[sid]({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "tail-5"}})
        owner.listeners[sid]({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "tail-6"}})
        fake.finish(sid)

        for _ in range(50):
            runs = (await checker.list_active())["runs"]
            if runs and runs[0]["state"] == "terminal":
                break
            await asyncio.sleep(0.02)
        assert runs[0]["state"] == "terminal"
        assert runs[0]["lastSeq"] == 6
        assert runs[0]["graceRemainingS"] == 0.0
        assert await checker.check_mcp_grant("term-detach", token) is False

        # Attach replays tail 5..6 + delivers terminal immediately.
        async with mux_client(home, detach_grace_s=120.0) as client2:
            events = [
                ev async for ev in client2.attach_session(
                    app_session_id="term-detach",
                    session_id=sid,
                    step_id="step-td",
                    after_seq=4,
                )
            ]
            assert [e.seq for e in events[:-1]] == [5, 6]
            assert isinstance(events[-1], MuxTurnEnd)
            assert events[-1].result["state"] == "terminal"
            assert events[-1].result["gap"] is False
            assert events[-1].result["stopReason"] == "end_turn"
            assert events[-1].result["usage"]["output_tokens"] == 2

            assert await client2.ack_step("term-detach", "step-td", through_seq=6) == {
                "acked": True,
                "released": True,
            }
            assert (await checker.list_active())["runs"] == []

        # Also verify post-log-GC terminal attach sets gap=True while preserving terminal usage.
        monkeypatch.setattr(acp_mux, "LOG_RETAIN_S", 0.05)
        client3 = AcpMuxClient(home)
        await client3.connect(detach_grace_s=120.0)
        lease2 = await client3.prepare_session(
            app_session_id="term-gc",
            cwd=home,
            model=MODEL,
            mcp_servers=_orch_mcp_server("term-gc"),
        )
        sid2 = lease2["sessionId"]
        submitted2 = asyncio.Event()
        c3_task = asyncio.create_task(
            _drain_prompt(client3, sid2, "logical-gc", "step-gc", submitted2.set)
        )
        await asyncio.wait_for(submitted2.wait(), 3)
        await client3.disconnect()
        await asyncio.gather(c3_task, return_exceptions=True)
        for _ in range(50):
            if any(r["appSessionId"] == "term-gc" and r["state"] == "detached" for r in (await checker.list_active())["runs"]):
                break
            await asyncio.sleep(0.02)
        fake.finish(sid2)
        for _ in range(50):
            gc_runs = [r for r in (await checker.list_active())["runs"] if r["appSessionId"] == "term-gc"]
            if gc_runs and gc_runs[0]["state"] == "terminal" and gc_runs[0]["hasGap"] is True:
                break
            await asyncio.sleep(0.02)
        assert gc_runs and gc_runs[0]["state"] == "terminal" and gc_runs[0]["hasGap"] is True
        async with mux_client(home, detach_grace_s=120.0) as client4:
            events_gc = [
                ev async for ev in client4.attach_session(
                    app_session_id="term-gc",
                    session_id=sid2,
                    step_id="step-gc",
                    after_seq=0,
                )
            ]
            assert len(events_gc) == 1 and isinstance(events_gc[0], MuxTurnEnd)
            assert events_gc[0].result["state"] == "terminal"
            assert events_gc[0].result["gap"] is True
            assert events_gc[0].result["stopReason"] == "end_turn"
            assert events_gc[0].result["usage"]["output_tokens"] == 2
            assert await client4.ack_step("term-gc", "step-gc") == {"acked": True, "released": True}


async def _drain_prompt(client: AcpMuxClient, sid: str, logical: str, step: str, on_sub):
    async for _ in client.prompt_turn(
        session_id=sid,
        logical_turn_id=logical,
        step_id=step,
        blocks=BLOCKS,
        model=MODEL,
        on_submitted=on_sub,
        include_seq=True,
    ):
        pass


@pytest.mark.asyncio
async def test_grace_expiry_cancels_once_revokes_grant_and_permission_timeout_cancels(vendor, monkeypatch):
    fake, home = vendor
    option = {"optionId": "once", "kind": "allow_once", "name": "Allow once"}
    monkeypatch.setattr(
        native_requests,
        "validate_payload",
        lambda payload: {"kind": "permission", "options": payload["options"]},
    )

    async with listener(home, "orchestra"), mux_client(home) as checker:
        # Part A: Grace expiry triggers exactly one session/cancel and revokes grant before native terminal.
        c1 = AcpMuxClient(home)
        await c1.connect(detach_grace_s=0.15)
        lease = await c1.prepare_session(
            app_session_id="expire-me",
            cwd=home,
            model=MODEL,
            mcp_servers=_orch_mcp_server("expire-me"),
        )
        sid, token = lease["sessionId"], lease["mcpGrantToken"]
        submitted = asyncio.Event()
        t1 = asyncio.create_task(_drain_prompt(c1, sid, "log-exp", "step-exp", submitted.set))
        await asyncio.wait_for(submitted.wait(), 3)
        await c1.disconnect()
        await asyncio.gather(t1, return_exceptions=True)

        # Immediately after disconnect: still inside 0.15s grace -> grant True, no cancel yet.
        assert await checker.check_mcp_grant("expire-me", token) is True
        assert fake.cancelled.empty()

        # After grace expiry: exactly ONE session/cancel and grant revoked BEFORE fake.finish!
        assert await asyncio.wait_for(fake.cancelled.get(), 2) == ("session/cancel", sid)
        assert sid in fake.pending
        assert await checker.check_mcp_grant("expire-me", token) is False
        fake.finish(sid, "cancelled")
        await asyncio.sleep(0.05)
        assert fake.cancelled.empty()
        assert (await checker.list_active())["runs"] == []

        # Part B: Parked permission expires with 'cancelled' (NEVER auto-approved) while run stays in grace.
        monkeypatch.setattr(acp_mux, "PERMISSION_TIMEOUT_S", 0.1)
        c2 = AcpMuxClient(home)
        await c2.connect(detach_grace_s=5.0)
        lease2 = await c2.prepare_session(
            app_session_id="perm-timeout",
            cwd=home,
            model=MODEL,
            mcp_servers=_orch_mcp_server("perm-timeout"),
        )
        sid2, token2 = lease2["sessionId"], lease2["mcpGrantToken"]
        owner = acp_mux.cached_profile(home)
        sub2 = asyncio.Event()
        t2 = asyncio.create_task(_drain_prompt(c2, sid2, "log-pt", "step-pt", sub2.set))
        await asyncio.wait_for(sub2.wait(), 3)
        await c2.disconnect()
        await asyncio.gather(t2, return_exceptions=True)
        for _ in range(50):
            if any(r["appSessionId"] == "perm-timeout" and r["state"] == "detached" for r in (await checker.list_active())["runs"]):
                break
            await asyncio.sleep(0.02)

        perm_task = asyncio.create_task(owner._permission(77, {"sessionId": sid2, "options": [option]}))
        await asyncio.wait_for(perm_task, 2)
        reply = await asyncio.wait_for(fake.replies.get(), 2)
        assert reply["result"]["outcome"] == {"outcome": "cancelled"}
        # Turn itself is still alive in grace!
        assert await checker.check_mcp_grant("perm-timeout", token2) is True
        fake.finish(sid2)
        await asyncio.sleep(0.05)
        await checker.ack_step("perm-timeout", "step-pt")


@pytest.mark.asyncio
async def test_allow_legacy_proof_refuses_detach_and_cancels_immediately(vendor):
    fake, home = vendor
    async with listener(home, "orchestra"), mux_client(home) as checker:
        c1 = AcpMuxClient(home)
        await c1.connect(detach_grace_s=120.0)
        # Omitting built-in orchestra MCP server produces allow_legacy_proof=True.
        lease = await c1.prepare_session(app_session_id="legacy-sess", cwd=home, model=MODEL)
        assert lease["allowLegacyProof"] is True
        assert lease["detachEligible"] is False
        sid, token = lease["sessionId"], lease["mcpGrantToken"]
        submitted = asyncio.Event()
        t1 = asyncio.create_task(_drain_prompt(c1, sid, "log-leg", "step-leg", submitted.set))
        await asyncio.wait_for(submitted.wait(), 3)
        assert await checker.check_mcp_grant("legacy-sess", token) is True

        # EOF must NOT detach: immediate cancel and grant revocation!
        await c1.disconnect()
        await asyncio.gather(t1, return_exceptions=True)
        assert await asyncio.wait_for(fake.cancelled.get(), 1.5) == ("session/cancel", sid)
        assert await checker.check_mcp_grant("legacy-sess", token) is False
        assert await checker.check_mcp_grant("legacy-sess", "", proof_verified=True) is False
        fake.finish(sid, "cancelled")


@pytest.mark.asyncio
async def test_attach_preemption_blocks_live_peer_and_preempts_dead_or_untrusted_peer(vendor):
    fake, home = vendor
    async with listener(home, "orchestra"), mux_client(home) as checker:
        # Unknown step returns MuxRefused(code="unknown_step").
        with pytest.raises(MuxRefused) as err:
            async for _ in checker.attach_session(
                app_session_id="nope", session_id="sid-nope", step_id="step-nope"
            ):
                pass
        assert err.value.code == "unknown_step"

        # Start live v2.1 turn on c1.
        c1 = AcpMuxClient(home)
        await c1.connect(detach_grace_s=120.0)
        lease = await c1.prepare_session(
            app_session_id="preempt",
            cwd=home,
            model=MODEL,
            mcp_servers=_orch_mcp_server("preempt"),
        )
        sid, token = lease["sessionId"], lease["mcpGrantToken"]
        owner = acp_mux.cached_profile(home)
        submitted = asyncio.Event()
        t1 = asyncio.create_task(_drain_prompt(c1, sid, "log-p", "step-p", submitted.set))
        await asyncio.wait_for(submitted.wait(), 3)

        # While c1 is live and trusted, c2 attach MUST fail with code="busy".
        async with mux_client(home, detach_grace_s=120.0) as c2:
            with pytest.raises(MuxRefused) as busy_err:
                async for _ in c2.attach_session(
                    app_session_id="preempt", session_id=sid, step_id="step-p", after_seq=4
                ):
                    pass
            assert busy_err.value.code == "busy"

        # Now simulate old peer PID died (e.g. dead MainPID before old socket EOF arrives).
        run = acp_mux._runs[(acp_mux._home_key(home), "preempt")]
        assert run.sink is not None
        run.sink.peer_pid = 999999999  # non-existent PID

        async with mux_client(home, detach_grace_s=120.0) as c3:
            attached = asyncio.Event()
            collected = []

            async def consume_c3():
                async for ev in c3.attach_session(
                    app_session_id="preempt",
                    session_id=sid,
                    step_id="step-p",
                    after_seq=4,
                    on_attached=lambda _: attached.set(),
                ):
                    collected.append(ev)

            t3 = asyncio.create_task(consume_c3())
            await asyncio.wait_for(attached.wait(), 3)
            # Old sink closing must NOT cancel or revoke c3's preempted run!
            await c1.disconnect()
            await asyncio.gather(t1, return_exceptions=True)
            assert fake.cancelled.empty()
            assert await checker.check_mcp_grant("preempt", token) is True

            owner.listeners[sid]({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "post-preempt"}})
            fake.finish(sid)
            await asyncio.wait_for(t3, 3)
            assert isinstance(collected[-1], MuxTurnEnd)
            assert collected[-1].result["stopReason"] == "end_turn"
            assert any(isinstance(e, MuxUpdate) and e.update["content"]["text"] == "post-preempt" for e in collected)
            assert await c3.ack_step("preempt", "step-p", through_seq=5) == {"acked": True, "released": True}


@pytest.mark.asyncio
async def test_seq_log_soft_merge_hard_cap_and_global_detached_cap(vendor, monkeypatch):
    fake, home = vendor
    # Small caps to exercise soft merge, hard cap, and global detached cap deterministically.
    monkeypatch.setattr(acp_mux, "RUN_SOFT_BYTES", 350)
    monkeypatch.setattr(acp_mux, "RUN_HARD_BYTES", 900)
    monkeypatch.setattr(acp_mux, "GLOBAL_DETACHED_BYTES", 1100)

    async with listener(home, "orchestra"), mux_client(home) as checker:
        # 1. Soft merge adjacent agent_message_chunk entries without setting has_gap.
        c1 = AcpMuxClient(home)
        await c1.connect(detach_grace_s=120.0)
        lease1 = await c1.prepare_session(
            app_session_id="cap-1",
            cwd=home,
            model=MODEL,
            mcp_servers=_orch_mcp_server("cap-1"),
        )
        sid1 = lease1["sessionId"]
        owner = acp_mux.cached_profile(home)
        sub1 = asyncio.Event()
        t1 = asyncio.create_task(_drain_prompt(c1, sid1, "log-cap1", "step-cap1", sub1.set))
        await asyncio.wait_for(sub1.wait(), 3)
        await c1.disconnect()
        await asyncio.gather(t1, return_exceptions=True)
        for _ in range(50):
            if any(r["appSessionId"] == "cap-1" and r["state"] == "detached" for r in (await checker.list_active())["runs"]):
                break
            await asyncio.sleep(0.02)

        for i in range(6):
            owner.listeners[sid1]({
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": f"part{i}-"},
            })
        run1 = acp_mux._runs[(acp_mux._home_key(home), "cap-1")]
        assert run1.has_gap is False
        # Adjacent message chunks (starting from UPDATES[3] seq=4 through seq=10) were merged!
        merged_entries = [e for e in run1.log if e.seq_end > e.seq]
        assert merged_entries, "expected soft merge to combine adjacent text chunks"
        assert merged_entries[-1].seq_end == 10
        assert "part0-part1-part2-part3-part4-part5-" in merged_entries[-1].update["content"]["text"]

        # 2. Exceed hard cap on cap-1 -> evicts oldest and sets has_gap=True.
        for i in range(6):
            owner.listeners[sid1]({
                "sessionUpdate": "tool_call",
                "toolCallId": f"big-{i}",
                "title": "X" * 200,
            })
        assert run1.has_gap is True
        assert run1.log_bytes <= 900

        # 3. Start second detached run (cap-2) and push combined detached bytes past GLOBAL_DETACHED_BYTES.
        c2 = AcpMuxClient(home)
        await c2.connect(detach_grace_s=120.0)
        lease2 = await c2.prepare_session(
            app_session_id="cap-2",
            cwd=home,
            model=MODEL,
            mcp_servers=_orch_mcp_server("cap-2"),
        )
        sid2 = lease2["sessionId"]
        sub2 = asyncio.Event()
        t2 = asyncio.create_task(_drain_prompt(c2, sid2, "log-cap2", "step-cap2", sub2.set))
        await asyncio.wait_for(sub2.wait(), 3)
        await c2.disconnect()
        await asyncio.gather(t2, return_exceptions=True)
        for _ in range(50):
            if any(r["appSessionId"] == "cap-2" and r["state"] == "detached" for r in (await checker.list_active())["runs"]):
                break
            await asyncio.sleep(0.02)

        for i in range(3):
            owner.listeners[sid2]({
                "sessionUpdate": "tool_call",
                "toolCallId": f"c2-{i}",
                "title": "Y" * 100,
            })
        run2 = acp_mux._runs[(acp_mux._home_key(home), "cap-2")]
        assert run1.log_bytes + run2.log_bytes <= 1100
        # Oldest detached run (cap-1) was evicted first so cap-2 kept its entries without gap!
        assert run2.has_gap is False

        fake.finish(sid1)
        fake.finish(sid2)
        await asyncio.sleep(0.05)
        await checker.ack_step("cap-1", "step-cap1")
        await checker.ack_step("cap-2", "step-cap2")


CHILD_DETACHED_ORCHESTRA = """
import asyncio
import json
import sys
from pathlib import Path
from app.acp_mux_client import AcpMuxClient

async def main():
    home = Path(sys.argv[1])
    model = sys.argv[2]
    grace = float(sys.argv[3])
    client = AcpMuxClient(home)
    await client.connect(detach_grace_s=grace)
    lease = await client.prepare_session(
        app_session_id="child-detached",
        cwd=home,
        model=model,
        mcp_servers=[{
            "name": "orchestra",
            "command": sys.executable,
            "args": ["-m", "app.mcp_stdio"],
            "env": {"ORCHESTRA_SESSION_ID": "child-detached"},
        }],
    )
    async for _ in client.prompt_turn(
        session_id=lease["sessionId"],
        logical_turn_id="killed-v21",
        step_id="first-v21",
        model=model,
        blocks=[{"type": "text", "text": "child-v21"}],
        on_submitted=lambda: print(json.dumps(lease), flush=True),
        include_seq=True,
    ):
        pass

asyncio.run(main())
"""


@pytest.mark.asyncio
async def test_kesha_survives_detached_orchestra_sigkill(vendor):
    """Sibling of test_kesha_survives_orchestra_sigkill: detached Orchestra stays alive through grace, Kesha untouched."""
    fake, home = vendor
    roles = iter(("kesha", "orchestra", "orchestra"))
    mux = acp_mux.AcpMux(home, peer_auth=lambda *_: next(roles))
    await mux.start()
    process = None
    try:
        async with connect(mux) as kesha:
            await kesha.call("session/open", token="a" * 64, origin="telegram", cwd=str(home))
            turn = await kesha.send(
                "session/prompt",
                sessionId=None,
                origin="telegram",
                model=MODEL,
                turnId="d" * 32,
                blocks=BLOCKS,
            )
            attached = await kesha.read()
            sid = attached["params"]["sessionId"]
            assert attached == {"method": "session/attached", "params": {"sessionId": sid}}
            assert await kesha.read() == {"method": "session/submitted", "params": {"sessionId": sid}}
            for update in UPDATES[1:]:
                assert await kesha.read() == {
                    "method": "session/update",
                    "params": {"sessionId": sid, "update": update},
                }
            owner = acp_mux.cached_profile(home)

            child_home = Path(str(home).replace("/proc/self/", f"/proc/{os.getpid()}/", 1))
            process = await asyncio.create_subprocess_exec(
                sys.executable,
                "-c",
                CHILD_DETACHED_ORCHESTRA,
                str(child_home),
                MODEL,
                "0.35",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            line = await asyncio.wait_for(process.stdout.readline(), 5)
            if not line:
                _, stderr = await asyncio.wait_for(process.communicate(), 3)
                pytest.fail(stderr.decode())
            lease = json.loads(line)
            killed_sid, token = lease["sessionId"], lease["mcpGrantToken"]

            async with mux_client(home) as checker:
                assert await checker.check_mcp_grant("child-detached", token) is True
                process.kill()
                assert await asyncio.wait_for(process.wait(), 3) == -signal.SIGKILL

                # Wait for detach transition; must NOT cancel during 0.35s grace!
                for _ in range(50):
                    runs = (await checker.list_active())["runs"]
                    if runs and runs[0]["state"] == "detached":
                        break
                    await asyncio.sleep(0.01)
                assert runs and runs[0]["state"] == "detached"
                assert fake.cancelled.empty()
                assert await checker.check_mcp_grant("child-detached", token) is True

                # Kesha frames remain byte-identical during detached Orchestra grace!
                for text in ("kesha-1", "kesha-2"):
                    upd = {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}}
                    owner.listeners[sid](upd)
                    assert await kesha.read() == {
                        "method": "session/update",
                        "params": {"sessionId": sid, "update": upd},
                    }

                # After grace expiry: exactly ONE session/cancel and revocation before native terminal.
                assert await asyncio.wait_for(fake.cancelled.get(), 2) == ("session/cancel", killed_sid)
                assert killed_sid in fake.pending
                assert await checker.check_mcp_grant("child-detached", token) is False
                fake.finish(killed_sid, "cancelled")
                await asyncio.sleep(0.05)
                assert fake.cancelled.empty()

                fake.finish(sid)
                final = await kesha.read()
                assert final["id"] == turn and final["result"]["stopReason"] == "end_turn"
                assert fake.starts == 1
    finally:
        if process is not None and process.returncode is None:
            process.kill()
            await process.wait()
        await mux.close()


@pytest.mark.asyncio
async def test_kesha_v1_golden_frames_and_v21_refusals(vendor):
    """Golden wire-frame contract for Kesha v1: zero v2.1 fields leaked, v2.1 RPCs refused."""
    fake, home = vendor
    async with listener(home, "kesha") as mux, connect(mux) as kesha:
        # New v2.1 methods MUST be refused on a Kesha v1 connection.
        for method in ("mux/listActive", "session/attach", "step/ack"):
            reply = await kesha.call(method, appSessionId="x", stepId="s")
            assert reply["error"] == "ACP request refused; check provider and session state"

        assert (await kesha.call("session/open", token="f" * 64, origin="telegram", cwd=str(home)))["result"] == {
            "sessionId": None,
            "audio": False,
        }
        rpc = await kesha.send(
            "session/prompt",
            sessionId=None,
            origin="telegram",
            model=MODEL,
            turnId="e" * 32,
            blocks=BLOCKS,
        )
        attached = await kesha.read()
        sid = attached["params"]["sessionId"]
        assert attached == {"method": "session/attached", "params": {"sessionId": sid}}
        assert await kesha.read() == {"method": "session/submitted", "params": {"sessionId": sid}}
        for update in UPDATES[1:]:
            frame = await kesha.read()
            assert frame == {"method": "session/update", "params": {"sessionId": sid, "update": update}}
            assert "seq" not in frame["params"]
            assert "stepId" not in frame["params"]
        fake.finish(sid)
        final = await kesha.read()
        assert final["id"] == rpc
        assert set(final["result"]) == {"stopReason", "accounting"}


@pytest.mark.asyncio
async def test_v1_slot_reserved_when_max_concurrent_turns_set(vendor, monkeypatch):
    """When ANTIGRAVITY_MAX_CONCURRENT_TURNS=2, at least 1 slot is reserved for Kesha v1."""
    fake, home = vendor
    monkeypatch.setenv("ANTIGRAVITY_MAX_CONCURRENT_TURNS", "2")
    roles = iter(("orchestra", "orchestra", "kesha", "orchestra"))
    mux = acp_mux.AcpMux(home, peer_auth=lambda *_: next(roles))
    await mux.start()
    try:
        # Orchestra run 1 takes v2's sole slot (1 of 2; slot 2 reserved for Kesha v1).
        c1 = AcpMuxClient(home)
        await c1.connect(detach_grace_s=120.0)
        lease1 = await c1.prepare_session(
            app_session_id="v2-one",
            cwd=home,
            model=MODEL,
            mcp_servers=_orch_mcp_server("v2-one"),
        )
        sid1 = lease1["sessionId"]
        sub1 = asyncio.Event()
        t1 = asyncio.create_task(_drain_prompt(c1, sid1, "log-1", "step-1", sub1.set))
        await asyncio.wait_for(sub1.wait(), 3)

        # Orchestra run 2 tries to start concurrently -> MUST wait for v2 semaphore (cannot take Kesha's slot!).
        c2 = AcpMuxClient(home)
        await c2.connect(detach_grace_s=120.0)
        lease2 = await c2.prepare_session(
            app_session_id="v2-two",
            cwd=home,
            model=MODEL,
            mcp_servers=_orch_mcp_server("v2-two"),
        )
        sid2 = lease2["sessionId"]
        sub2 = asyncio.Event()
        t2 = asyncio.create_task(_drain_prompt(c2, sid2, "log-2", "step-2", sub2.set))
        await asyncio.sleep(0.08)
        assert not sub2.is_set(), "second v2 turn must not consume the slot reserved for Kesha v1"

        # Meanwhile Kesha v1 immediately acquires its reserved slot and completes!
        async with connect(mux) as kesha:
            await kesha.call("session/open", token="a" * 64, origin="telegram", cwd=str(home))
            krpc = await kesha.send(
                "session/prompt",
                sessionId=None,
                origin="telegram",
                model=MODEL,
                turnId="1" * 32,
                blocks=BLOCKS,
            )
            ksid = (await kesha.read())["params"]["sessionId"]
            assert (await kesha.read())["method"] == "session/submitted"
            for _ in UPDATES[1:]:
                await kesha.read()
            fake.finish(ksid)
            assert (await kesha.read())["id"] == krpc

        # Finish v2-one -> v2-two now proceeds!
        fake.finish(sid1)
        await asyncio.wait_for(t1, 3)
        await asyncio.wait_for(sub2.wait(), 3)
        fake.finish(sid2)
        await asyncio.wait_for(t2, 3)
        await c1.disconnect()
        await c2.disconnect()
    finally:
        await mux.close()


@pytest.mark.asyncio
async def test_profile_epoch_and_check_grant_no_stall_under_exclusive_db_lock(vendor, monkeypatch, tmp_path):
    """Falsifier: exclusive SQLite write lock held for 2.5s -> profile_epoch() and mcp/checkGrant p99 < 50ms."""
    fake, home = vendor
    lock_db = tmp_path / "lock-stall.db"
    monkeypatch.setattr(db, "DB_PATH", lock_db)
    # Restore real profile_epoch (vendor fixture stubs it!).
    monkeypatch.setattr(native_requests, "profile_epoch", _REAL_PROFILE_EPOCH)
    monkeypatch.setattr(acp_mux, "profile_epoch", _REAL_PROFILE_EPOCH)
    acp_mux._epoch_cache.clear()
    native_requests._schema_initialized.clear()

    # Initialize WAL DB and profile epoch row.
    db.init_db()
    expected_epoch = native_requests.profile_epoch(home)
    assert isinstance(expected_epoch, str) and len(expected_epoch) == 32

    async with listener(home, "orchestra"), mux_client(home, detach_grace_s=120.0) as client, mux_client(home) as checker:
        lease = await client.prepare_session(
            app_session_id="lock-test",
            cwd=home,
            model=MODEL,
            mcp_servers=_orch_mcp_server("lock-test"),
        )
        sid, token = lease["sessionId"], lease["mcpGrantToken"]
        submitted = asyncio.Event()
        turn_task = asyncio.create_task(_drain_prompt(client, sid, "log-lock", "step-lock", submitted.set))
        await asyncio.wait_for(submitted.wait(), 3)

        # Hold an exclusive write lock in a background thread for 2.5 seconds!
        lock_acquired = threading.Event()
        release_lock = threading.Event()

        def hold_exclusive_lock():
            conn = sqlite3.connect(str(lock_db), timeout=5.0, isolation_level=None)
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("BEGIN EXCLUSIVE")
                conn.execute("INSERT OR REPLACE INTO kv(key, value) VALUES ('stall_test', '1')")
                lock_acquired.set()
                release_lock.wait(timeout=4.0)
                conn.execute("ROLLBACK")
            finally:
                conn.close()

        locker = threading.Thread(target=hold_exclusive_lock, daemon=True)
        locker.start()
        assert lock_acquired.wait(timeout=3.0)
        try:
            # 1) Measure direct uncached profile_epoch() calls under active exclusive lock.
            epoch_latencies_ms = []
            for _ in range(100):
                t0 = time.perf_counter()
                got = native_requests.profile_epoch(home)
                epoch_latencies_ms.append((time.perf_counter() - t0) * 1000.0)
                assert got == expected_epoch

            # 2) Measure mcp/checkGrant with _EPOCH_CACHE_TTL=0 (forces DB read on every check) AND default 5s TTL.
            grant_latencies_ms = []
            with monkeypatch.context() as mp:
                mp.setattr(acp_mux, "_EPOCH_CACHE_TTL", 0.0)
                for _ in range(50):
                    t0 = time.perf_counter()
                    assert await checker.check_mcp_grant("lock-test", token) is True
                    grant_latencies_ms.append((time.perf_counter() - t0) * 1000.0)
            for _ in range(50):
                t0 = time.perf_counter()
                assert await checker.check_mcp_grant("lock-test", token) is True
                grant_latencies_ms.append((time.perf_counter() - t0) * 1000.0)

            epoch_latencies_ms.sort()
            grant_latencies_ms.sort()
            epoch_p99 = epoch_latencies_ms[int(len(epoch_latencies_ms) * 0.99) - 1]
            grant_p99 = grant_latencies_ms[int(len(grant_latencies_ms) * 0.99) - 1]
            assert epoch_p99 < 50.0, f"profile_epoch p99={epoch_p99:.2f}ms >= 50ms under write lock"
            assert grant_p99 < 50.0, f"mcp/checkGrant p99={grant_p99:.2f}ms >= 50ms under write lock"
        finally:
            release_lock.set()
            locker.join(timeout=3.0)
            fake.finish(sid)
            await asyncio.wait_for(turn_task, 3)


@pytest.mark.asyncio
async def test_standalone_mux_zero_db_writes_on_readonly_db_dir(vendor, monkeypatch, tmp_path):
    """Standalone mux quota/activity paths perform 0 writes to orchestra.db when ORCHESTRA_DB_PATH dir is read-only."""
    from app import backend_antigravity

    fake, home = vendor
    ro_dir = tmp_path / "ro-db-dir"
    ro_dir.mkdir(mode=0o755)
    ro_db = ro_dir / "orchestra.db"
    monkeypatch.setattr(db, "DB_PATH", ro_db)
    monkeypatch.setattr(native_requests, "profile_epoch", _REAL_PROFILE_EPOCH)
    monkeypatch.setattr(acp_mux, "profile_epoch", _REAL_PROFILE_EPOCH)
    monkeypatch.setattr(acp_mux, "_quota_snapshot", _REAL_QUOTA_SNAPSHOT)
    monkeypatch.setattr(backend_antigravity, "canonical_profile", lambda *_: home)
    acp_mux._epoch_cache.clear()
    native_requests._schema_initialized.clear()

    # Pre-initialize DB tables, profile epoch, and an existing bound session + credential.
    db.init_db()
    native_requests.schema()
    epoch = native_requests.profile_epoch(home)
    # Seed WAL/SHM cleanly then checkpoint so RO directory works cleanly.
    with sqlite3.connect(str(ro_db)) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    # Fail loudly if anything tries to invoke DB-writing quota/activity helpers.
    def _forbid_db_write(*args, **kwargs):
        raise AssertionError("Standalone mux must NOT write quota/activity to orchestra.db")

    monkeypatch.setattr(backend_antigravity, "publish_standalone_quota", _forbid_db_write)
    monkeypatch.setattr(acp_mux, "record_provider_activity", _forbid_db_write)

    async def fake_probe(*, allow_external=False):
        assert allow_external is True
        return (
            {"gemini-weekly": {"remaining_fraction": 0.85, "reset_time": "2026-12-16T00:00:00Z"}},
            {"gemini-5h": {"remaining_fraction": 0.90, "reset_time": "2026-12-09T18:00:00Z"}},
        )

    monkeypatch.setattr(backend_antigravity, "probe_antigravity_quota", fake_probe)
    monkeypatch.setitem(backend_antigravity.standalone_quota_cache, "ts", 0.0)
    monkeypatch.setitem(backend_antigravity.standalone_quota_cache, "attempted_at", 0.0)
    monkeypatch.setitem(backend_antigravity.standalone_quota_cache, "failed_at", 0.0)

    # Prepare one session BEFORE making DB directory read-only (session identity binding is written at prepare).
    mux = acp_mux.AcpMux(home, peer_auth=lambda *_: "orchestra", standalone=True)
    await mux.start()
    try:
        async with mux_client(home, detach_grace_s=120.0) as client, mux_client(home) as checker:
            lease = await client.prepare_session(
                app_session_id="ro-test",
                cwd=home,
                model=MODEL,
                mcp_servers=_orch_mcp_server("ro-test"),
            )
            sid, token = lease["sessionId"], lease["mcpGrantToken"]
            owner = acp_mux.cached_profile(home)

            # Checkpoint and lock DB file + directory as strictly READ-ONLY (kernel-enforced!).
            with sqlite3.connect(str(ro_db)) as conn:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            for child in ro_dir.iterdir():
                os.chmod(child, 0o444)
            os.chmod(ro_dir, 0o555)
            try:
                # 1. profile/quotaSnapshot(refresh=True) updates in-memory cache with 0 DB writes.
                snap = await client.quota_snapshot(refresh=True)
                assert snap["data"]["gemini-weekly"]["remaining_fraction"] == 0.85
                assert snap["five_hour"]["gemini-5h"]["remaining_fraction"] == 0.90

                # 2. profile_epoch() succeeds read-only with cache bypassed.
                acp_mux._epoch_cache.clear()
                assert native_requests.profile_epoch(home) == epoch
                assert acp_mux._cached_profile_epoch(home, force=True) == epoch

                # 3. Full turn with usage_update containing quota + activity tracking + check_mcp_grant -> 0 DB writes!
                submitted = asyncio.Event()
                t = asyncio.create_task(_drain_prompt(client, sid, "log-ro", "step-ro", submitted.set))
                await asyncio.wait_for(submitted.wait(), 3)
                assert await checker.check_mcp_grant("ro-test", token) is True
                owner.listeners[sid]({
                    "sessionUpdate": "usage_update",
                    "used": 10,
                    "quota": {"gemini-weekly": 0.80, "gemini-5h": 0.88},
                })
                fake.finish(sid)
                await asyncio.wait_for(t, 3)
                assert await client.ack_step("ro-test", "step-ro") == {"acked": True, "released": True}
            finally:
                os.chmod(ro_dir, 0o755)
                for child in ro_dir.iterdir():
                    os.chmod(child, 0o644)
    finally:
        await mux.close()


_REAL_PROFILE_EPOCH = native_requests.profile_epoch
_REAL_QUOTA_SNAPSHOT = acp_mux._quota_snapshot
