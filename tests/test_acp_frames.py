"""Offline shared ACP framing contracts over real asyncio streams."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio

from app import antigravity_acp as acp
from app.acp_tools import ToolReducer


def frame(**fields):
    return json.dumps({"jsonrpc": "2.0", **fields}).encode() + b"\n"


@pytest_asyncio.fixture
async def two_prompts(tmp_path, monkeypatch, request):
    relay = getattr(request, "param", False)
    owner = acp.AcpProfile(tmp_path, relay_spec={} if relay else None)
    owner.prompt_max_timeout = 3
    stream = asyncio.StreamReader(limit=1024 * 1024)
    writes = asyncio.Queue()
    stdin = SimpleNamespace(write=lambda data: writes.put_nowait(json.loads(data)), drain=AsyncMock())
    owner.process = SimpleNamespace(stdout=stream, stdin=stdin, returncode=None, pid=123, wait=AsyncMock())
    monkeypatch.setattr(acp.os, "killpg", lambda *_: None)
    owner._reader = asyncio.create_task(owner._read())
    seen = {"left": [], "right": []}
    owner.sessions.update(seen)
    owner.listeners.update({sid: updates.append for sid, updates in seen.items()})
    tasks = [
        asyncio.create_task(acp.request_prompt(owner, {"sessionId": sid, "prompt": []}, relay=relay))
        for sid in seen
    ]
    try:
        async with asyncio.timeout(3):
            for sid in seen:
                sent = await writes.get()
                assert sent["method"] == "session/prompt" and sent["params"]["sessionId"] == sid
        yield owner, stream, writes, tasks, seen
    finally:
        await owner.close("test cleanup")
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("two_prompts", [False, True], indirect=True)
async def test_fragmented_diff_and_large_response_preserve_both_prompts(two_prompts):
    owner, stream, writes, tasks, seen = two_prompts
    generation = owner.transport_generation
    diff = {"type": "diff", "path": "sample.txt", "oldText": "a" * 530_000, "newText": "b" * 530_000}
    patch = {"sessionUpdate": "tool_call_update", "toolCallId": "edit", "name": "edit_file",
             "status": "completed", "content": [diff]}
    line = frame(method="session/update", params={"sessionId": "left", "update": patch})
    assert len(line) > 1024 * 1024
    stream.feed_data(line[:-1])
    await asyncio.sleep(0)
    assert not seen["left"] and not owner.failure
    result = {"stopReason": "end_turn", "detail": "z" * 1_100_000}
    stream.feed_data(b"\n" + frame(id=2, result=result) + frame(id=1, result={"stopReason": "end_turn"}))
    assert await asyncio.gather(*tasks) == [{"stopReason": "end_turn"}, result]
    assert seen == {"left": [patch], "right": []}
    event, _, meta = ToolReducer().apply(seen["left"][0])[-1]
    assert event == "tool_result" and meta["guard_output_truncated"]
    assert meta["raw_diffs"] == [{"path": "sample.txt", "old_text": "a" * 32000, "new_text": "b" * 32000}]
    assert owner.transport_generation == generation and not owner.failure
    assert writes.empty() and not owner.uncertain_sessions


@pytest.mark.asyncio
async def test_stdout_diagnostics_do_not_consume_rpc_or_approval(two_prompts, caplog):
    owner, stream, writes, tasks, seen = two_prompts
    stream.feed_data(b"\r\nINFO startup marker-only\n[WARN] marker-only\r\n")
    stream.feed_data(frame(id="approval", method="session/request_permission", params={"sessionId": "left"}))
    answer = await asyncio.wait_for(writes.get(), 1)
    assert answer == {"jsonrpc": "2.0", "id": "approval", "result": {"outcome": {"outcome": "cancelled"}}}
    stream.feed_data(frame(id=1, result={"stopReason": "end_turn"}) + frame(id=2, result={"stopReason": "cancelled"}))
    assert [r["stopReason"] for r in await asyncio.gather(*tasks)] == ["end_turn", "cancelled"]
    assert not owner.failure and not any(seen.values()) and writes.empty()
    assert "reason=stdout_noise" in caplog.text and "marker-only" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("line", [
    b"not-json\n", b'{"jsonrpc":"2.0",bad marker-only\n', b"[]\n", b"\xff\n",
    b'INFO {"jsonrpc":"2.0","id":1,"result":{}}\n',
    b'{"jsonrpc":"2.0","id":2,"id":1,"result":{}}\n',
    frame(id=True, result={}), frame(id=1, result={}, error={"code": 123}),
    frame(id=1, method="session/request_permission", result={}, params={"sessionId": "left"}),
    frame(method="session/update", params={"sessionId": "left", "update": []}),
    b'{"jsonrpc":"2.0","id":1,"result":{"value":NaN}}\n',
    b"INFO marker-only\n" * 100,
])
async def test_corruption_fails_closed_before_any_rpc(two_prompts, line, caplog):
    owner, stream, writes, tasks, seen = two_prompts
    stream.feed_data(line + frame(id=1, result={}) + frame(id=2, result={}))
    outcomes = await asyncio.gather(*tasks, return_exceptions=True)
    assert all(isinstance(exc, acp.AcpError) for exc in outcomes)
    assert owner.failure and writes.empty() and not any(seen.values())
    assert owner.uncertain_sessions == {"left", "right"}
    assert "reason=stream_invalid" in caplog.text and "reason=transport_eof" not in caplog.text
    assert "uncertain_count=2" in caplog.text and "marker-only" not in caplog.text
    assert "phase=" in caplog.text and "bytes=" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("suffix", [b"", frame(id=2, result={})[:-1], b'{"marker-only":'])
async def test_eof_never_accepts_partial_or_quarantines_completed_request(two_prompts, suffix, caplog):
    owner, stream, writes, tasks, _ = two_prompts
    stream.feed_data(frame(id=1, result={"stopReason": "end_turn"}) + suffix)
    stream.feed_eof()
    first, second = await asyncio.gather(*tasks, return_exceptions=True)
    assert first == {"stopReason": "end_turn"} and isinstance(second, acp.AcpError)
    assert owner.uncertain_sessions == {"right"} and writes.empty()
    assert "uncertain_count=1" in caplog.text and "marker-only" not in caplog.text
    assert ("reason=stream_invalid" if suffix else "reason=transport_eof") in caplog.text
    assert f"bytes={len(suffix)}" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", [b"", b"\n"])
async def test_hard_limit_without_resynchronization(two_prompts, ending, caplog):
    owner, stream, writes, tasks, _ = two_prompts
    for offset in range(0, acp.MAX_STDOUT_FRAME, 32749):
        stream.feed_data(b"x" * min(32749, acp.MAX_STDOUT_FRAME - offset))
        await asyncio.sleep(0)
    assert not owner.failure
    stream.feed_data(b"x" + ending)
    async with asyncio.timeout(1):
        outcomes = await asyncio.gather(*tasks, return_exceptions=True)
    assert all(isinstance(exc, acp.AcpError) for exc in outcomes)
    assert writes.empty() and owner.uncertain_sessions == {"left", "right"}
    assert "phase=bounds" in caplog.text and "err=LimitOverrunError" in caplog.text
    assert f"bytes_at_least={acp.MAX_STDOUT_FRAME + 1}" in caplog.text


@pytest.mark.asyncio
async def test_exact_limit_keeps_next_line():
    stream = asyncio.StreamReader(limit=4096)
    frames = acp._stdout_frames(stream)
    stream.feed_data(b"x" * acp.MAX_STDOUT_FRAME + b"\nnext\n")
    assert len(await anext(frames)) == acp.MAX_STDOUT_FRAME
    assert await anext(frames) == b"next"
    await frames.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["permission", "text"])
async def test_large_frame_allowance_excludes_permissions_and_text(two_prompts, kind, caplog):
    owner, stream, writes, tasks, seen = two_prompts
    value = "x" * (1024 * 1024)
    if kind == "permission":
        line = frame(id=1, method="session/request_permission", params={"sessionId": "left", "body": value})
    else:
        line = frame(method="session/update", params={"sessionId": "left", "update": {
            "sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": value},
        }})
    stream.feed_data(line)
    async with asyncio.timeout(1):
        outcomes = await asyncio.gather(*tasks, return_exceptions=True)
    assert all(isinstance(exc, acp.AcpError) for exc in outcomes)
    assert not owner._client_request_ids and not any(seen.values()) and writes.empty()
    assert "phase=bounds" in caplog.text and f"bytes={len(line) - 1}" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("code, expected", [(-32602, -32602), ("marker-only", None)])
async def test_definitive_error_is_local_even_after_diagnostic(two_prompts, caplog, code, expected):
    owner, stream, writes, tasks, _ = two_prompts
    stream.feed_data(b"DEBUG marker-only\n" + frame(id=1, error={"code": code, "message": "marker-only"})
                     + frame(id=2, result={"stopReason": "end_turn"}))
    first, second = await asyncio.gather(*tasks, return_exceptions=True)
    assert isinstance(first, acp.AcpRPCRejected) and first.code == expected
    assert second == {"stopReason": "end_turn"} and not owner.failure
    assert not owner.uncertain_sessions and writes.empty() and "marker-only" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("complete", [False, True])
async def test_mux_eof_requires_lf_for_permission_and_terminal(tmp_path, complete):
    from app import acp_mux
    from app.acp_mux_client import AcpMuxClient

    def stream():
        reader = asyncio.StreamReader()
        reader.feed_data(b'{"id":1,"result":{"optionId":"allow"}}' + (b"\n" if complete else b""))
        reader.feed_eof()
        return reader

    client = AcpMuxClient(tmp_path)
    terminal = client._pending[1] = asyncio.get_running_loop().create_future()
    await client._read(stream())
    assert (terminal.result() is not None) == complete

    writer = SimpleNamespace(close=Mock(), wait_closed=AsyncMock())
    mux = SimpleNamespace(peer_auth=lambda *_: "orchestra", standalone=False, policy=acp_mux.oauth_policy())
    connection = acp_mux.Connection(tmp_path, writer, mux=mux)
    connection.version = 2
    decision = asyncio.get_running_loop().create_future()
    connection.pending[1] = ("session/request_permission", decision)
    await connection.serve(stream())
    assert decision.done()
    assert (decision.result() == {"optionId": "allow"}) == complete


@pytest.mark.asyncio
async def test_eof_excludes_setup_and_unsent_prompt(two_prompts, caplog):
    owner, stream, writes, tasks, _ = two_prompts
    setup = asyncio.create_task(owner.request("session/resume", {"sessionId": "setup"}))
    assert (await asyncio.wait_for(writes.get(), 1))["method"] == "session/resume"
    async with owner._write_lock:
        queued = asyncio.create_task(owner.request("session/prompt", {"sessionId": "queued"}))
        await asyncio.sleep(0)
        assert len(owner._pending) == 4
        stream.feed_eof()
        await asyncio.wait_for(asyncio.gather(*tasks, setup, return_exceptions=True), 1)
    with pytest.raises(acp.AcpError):
        await queued
    assert owner.uncertain_sessions == {"left", "right"}
    assert "uncertain_count=2" in caplog.text and writes.empty()


@pytest.mark.asyncio
async def test_late_large_result_settles_only_its_original_request(two_prompts):
    owner, stream, writes, tasks, _ = two_prompts
    tasks[0].cancel()
    with pytest.raises(asyncio.CancelledError):
        await tasks[0]
    assert owner.uncertain_sessions == {"left"} and owner._late_prompts == {1: "left"}
    stream.feed_data(frame(id=1, result={"stopReason": "end_turn", "detail": "a" * 1_100_000})
                     + frame(id=2, result={"stopReason": "cancelled"}))
    assert await asyncio.wait_for(tasks[1], 1) == {"stopReason": "cancelled"}
    assert not owner._late_prompts and not owner.uncertain_sessions and writes.empty()
