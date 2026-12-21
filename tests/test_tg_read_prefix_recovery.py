"""Offline primary read prefixes across completed turns and process epochs."""

import uuid
from types import SimpleNamespace

import pytest
import pytest_asyncio

from app import db, tg_bridge as bridge, tg_read_poll as poll, tg_read_registry as reads
from tests.test_tg_read_registry import DEST, deliver, ledger, log, safe  # noqa: F401

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture(autouse=True)
async def primary(ledger, monkeypatch, request):
    from app.deps import manager

    monkeypatch.setattr(manager, "sessions", {})
    monkeypatch.setenv("ORCHESTRA_TG_READ_POLL_CMD", "unused")
    monkeypatch.setattr(reads, "_startup_streams", set())
    monkeypatch.setattr(reads, "_started", set())
    if getattr(request, "param", True):
        await reads.checkpoint(DEST, 0, recover=True)


async def restart(monkeypatch, tail):
    monkeypatch.setattr(reads, "_EPOCH", uuid.uuid4().hex)
    await reads.startup()
    await reads.checkpoint(DEST, tail, recover=True)


def inbox(latest, watermark):
    target = poll.Target("agent", "/scope", DEST, latest)
    with db._conn() as c:
        if not poll._registered(c, target, poll._cursor(c, target)):
            return poll._cursor(c, target)
    poll._apply([target], {"9": dict(read_inbox_max_id=watermark, top_message=300)})
    with db._conn() as c:
        return poll._cursor(c, target)


async def turn(mid):
    answer = log("text", "answer")
    await deliver(answer, mid)
    end = log("status", "turn ended")
    anchor = reads.Delivery(DEST, end, ack_id=answer)
    await anchor.begin()
    await anchor.part(SimpleNamespace(message_id=mid + 1), "anchor")
    await anchor.finish()
    await reads.checkpoint(DEST, end)
    return answer, end


@pytest.mark.parametrize("kind", ["anchor", "notify", "error"])
@pytest.mark.parametrize("known", [True, False])
async def test_interrupted_non_answer_keeps_part_floor_across_turns(monkeypatch, kind, known):
    prior, _ = await turn(100)
    assert inbox(prior, 101) == prior
    reads.save_state(*DEST[1:], marked_id=101)
    attention = 0
    if kind == "notify":
        attention = log("tool", "{}", tool_name=bridge.TG_NOTIFY_TOOL)
    elif kind == "anchor":
        log("tool", "action")
    end = log("error", "error") if kind == "error" else log("status", "turn ended")
    pending = reads.Delivery(DEST, end, ack_id=attention or end, attention_id=attention)
    await pending.begin()
    if known:
        await pending.part(SimpleNamespace(message_id=130), "text" if kind == "error" else kind)
    first, tail = await turn(110)
    assert safe(first) == 0 and inbox(first, 111) == prior
    await restart(monkeypatch, tail)
    assert safe(first) == (130 if known else 111)
    assert inbox(first, 111) == (prior if known else first)
    assert inbox(first, 130) == first
    with db._conn() as c:
        row = c.execute("SELECT attempt_state,complete FROM tg_read_deliveries WHERE log_id=?", (end,))
        assert tuple(row.fetchone()) == ("interrupted", 0)
    await restart(monkeypatch, tail)
    later, _ = await turn(140)
    assert safe(later) == 141 and inbox(later, 141) == later


@pytest.mark.parametrize("case", ["wrong-part", "wrong-ack", "wrong-tool", "failed", "current",
                                  "wrong-session", "prior-turn", "malformed-range"])
async def test_unproven_non_answer_remains_a_barrier(monkeypatch, case):
    call = log("tool", "{}", tool_name="another" if case == "wrong-tool" else bridge.TG_NOTIFY_TOOL)
    if case == "prior-turn":
        log("status", "turn ended")
    end = log("status", "turn ended")
    attempt = reads.Delivery(DEST, end, ack_id=call, attention_id=0 if case == "wrong-ack" else call)
    await attempt.begin()
    await attempt.part(SimpleNamespace(message_id=101), "text" if case == "wrong-part" else "anchor")
    if case == "failed":
        await attempt.part(None, "notify")
    with db._conn() as c:
        if case == "wrong-session":
            c.execute("UPDATE tg_read_deliveries SET session_id='other'")
        if case == "malformed-range":
            c.execute("UPDATE tg_read_deliveries SET first_msg_id=99")
    _, tail = await turn(110)
    if case == "current":
        await reads.startup()
    else:
        await restart(monkeypatch, tail)
    later, _ = await turn(120)
    assert safe(later) == 0
    assert inbox(later, 121) == (later if case == "wrong-session" else 0)


@pytest.mark.parametrize("recover", [False, True])
async def test_chatter_never_proves_a_read_or_hides_a_later_answer(monkeypatch, recover):
    prior, _ = await turn(100)
    assert inbox(prior, 101) == prior
    internal = log("text", "progress", provenance=bridge.MessageProvenance("agent", ("other",), "bridge"))
    if recover:
        await restart(monkeypatch, internal)
    else:
        await reads.checkpoint(DEST, internal)
    first, tail = await turn(110)
    assert safe(first) == 111
    assert inbox(first, 110) == prior
    assert inbox(first, 111) == first
    await restart(monkeypatch, tail)
    later, _ = await turn(120)
    assert inbox(later, 121) == later


@pytest.mark.parametrize("case", ["missing", "no-subtype", "invalid", "failed", "gap"])
async def test_unproven_text_stops_inbox(monkeypatch, case):
    detail = bridge.MessageProvenance("agent", ("other",), "" if case == "no-subtype" else "bridge")
    missing = log("text", "example", provenance=None if case in {"missing", "gap"} else detail)
    if case == "invalid":
        with db._conn() as c:
            c.execute("UPDATE logs SET origin_detail='invalid' WHERE id=?", (missing,))
    elif case == "failed":
        await deliver(missing, None)
    if case == "gap":
        await reads.checkpoint(DEST, missing, recover=True)
    else:
        await reads.checkpoint(DEST, missing)
    answer, tail = await turn(110)
    await restart(monkeypatch, tail)
    assert inbox(answer, 111) == 0
    if case in {"failed", "gap"}:
        assert safe(answer) == 0


@pytest.mark.parametrize("case", ["call", "update", "unmatched", "closed", "result", "forged", "other-session"])
async def test_attention_only_needs_confirmed_origin(monkeypatch, case):
    from app.attention import create_attention

    if case == "call":
        attention = log("tool", bridge.TG_NOTIFY_TOOL + ": {}")
    elif case in {"update", "unmatched", "closed"}:
        log("tool", "{}", tool_use_id="call")
        if case == "closed":
            log("tool_result", "done", tool_use_id="call")
        attention = log("tool_update", "{}", tool_name=bridge.TG_NOTIFY_TOOL,
                        tool_use_id="other" if case == "unmatched" else "call")
    else:
        event = create_attention(DEST[0], "check")
        event_id = "missing" if case == "forged" else event["event_id"]
        if case == "other-session":
            with db._conn() as c:
                c.execute("""INSERT INTO sessions(id,name,scope,cwd,model,created_at)
                             VALUES ('other','other','/scope','','synthetic','')""")
                c.execute("UPDATE attention_events SET source_session_id='other'")
        attention = log("tool_result", f"ATTENTION_DURABLE:{event_id}", tool_name=bridge.TG_NOTIFY_TOOL)
    end = log("status", "turn ended (done)")
    attempt = reads.Delivery(DEST, end, ack_id=attention, attention_id=attention)
    await attempt.begin()
    await attempt.part(SimpleNamespace(message_id=101), "notify")
    await restart(monkeypatch, end)
    later, _ = await turn(110)
    proved = case in {"call", "update", "result"}
    assert safe(later) == (111 if proved else 0)
    assert inbox(later, 111) == (later if proved else 0)


@pytest.mark.parametrize("primary", [False], indirect=True)
async def test_released_acp_cursor_before_inbox_is_still_excluded(monkeypatch, primary):
    from app import acp_tg_delivery as acp

    # Start with a new topic whose old ACP cursor predates the primary attachment.
    old = log("text", "history")
    dest, lease = acp.start(*DEST)
    acp.release(dest, lease)
    tail = log("status", "turn ended")
    await reads.checkpoint(DEST, tail, recover=True)
    with db._conn() as c:
        assert c.execute("SELECT last_id FROM acp_tg_cursor").fetchone()[0] == old
        assert c.execute("SELECT checked_id FROM tg_read_inbox").fetchone()[0] == tail
    log("tool", "action")
    end = log("status", "turn ended")
    attempt = reads.Delivery(DEST, end)
    await attempt.begin()
    await restart(monkeypatch, end)
    later, _ = await turn(110)
    assert safe(later) == 0 and inbox(later, 111) == 0


async def test_chatter_waits_for_primary_checkpoint_and_never_credits_itself():
    internal = log("text", "progress", provenance=bridge.MessageProvenance("agent", ("other",), "bridge"))
    later = log("text", "answer")
    await deliver(later, 111)
    assert inbox(later, 110) == 0
    await reads.checkpoint(DEST, later)
    assert inbox(later, 110) == 0
    with db._conn() as c:
        assert c.execute("SELECT checked_id FROM tg_read_inbox").fetchone()[0] == internal
    assert inbox(later, 111) == later


@pytest.mark.parametrize("case", ["answer", "legacy", "bad-epoch", "bad-status", "chatter"])
async def test_self_bound_anchor_needs_an_unambiguous_turn(monkeypatch, case):
    prior = 0
    if case == "answer":
        prior = log("text", "answer")
        await deliver(prior, 100)
    elif case == "chatter":
        log("text", "progress", provenance=bridge.MessageProvenance("agent", ("other",), "bridge"))
    log("tool", "action")
    end = log("status", "noise turn ended" if case == "bad-status" else "turn ended")
    attempt = reads.Delivery(DEST, end)
    await attempt.begin()
    await attempt.part(SimpleNamespace(message_id=101), "anchor")
    with db._conn() as c:
        if case == "legacy":
            c.execute("UPDATE tg_read_deliveries SET attempt_state='legacy',owner_epoch=''")
        if case == "bad-epoch":
            c.execute("UPDATE tg_read_deliveries SET owner_epoch='invalid'")
    await restart(monkeypatch, end)
    later, _ = await turn(110)
    if case == "chatter":
        assert safe(later) == 111 and inbox(later, 111) == later
    else:
        assert safe(later) == (100 if prior else 0)
        assert inbox(later, 111) == prior


async def test_chatter_has_no_independent_credit_or_content_read():
    import sqlite3

    internal = log("text", "progress", provenance=bridge.MessageProvenance("agent", ("other",), "bridge"))
    await deliver(internal, 100)
    later, _ = await turn(110)
    target = poll.Target("agent", "/scope", DEST, later)
    with db._conn() as c:
        def deny_content(action, table, column, *_):
            if action == sqlite3.SQLITE_READ and table == "logs" and column == "content":
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        c.set_authorizer(deny_content)
        assert poll._prefix(c, target, 0, 100) == (internal, 0)
        assert poll._prefix(c, target, 0, 111) == (later, later)
